from flask import g, has_request_context, Flask, render_template, request, jsonify, send_from_directory
from pathlib import Path
from scripts import web_lfs

# Hosts may invoke Gunicorn directly and override Procfile startup commands.
web_lfs.hydrate(Path(__file__).resolve().parent)

import meta_analysis
from nonmalignant_disease_config import (
    IBD_DISEASES, canonical_disease, flat_ui_scope_records,
    is_nonmalignant_disease, ui_scope_records,
)
from scripts.ui_exposure_catalog import (
    build_ui_exposure_catalog,
    build_ui_synonym_catalog,
)
import os
import pandas as pd
import numpy as np
import json
from scripts import dietary_only_policy as dietary
from scripts.wald_interval import complete_ratio_row
import csv
import hashlib
import re
import smtplib
import time
from email.message import EmailMessage
from functools import partial
from datetime import datetime

print = partial(print, flush=True)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE_DIR, 'metagut_runtime.log')

def log_event(message):
    """Write progress to stdout and the project refresh log."""
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {message}"
    
    # Hide verbose cache lookup prints from console unless DEBUG=true
    debug_enabled = os.environ.get('DEBUG', 'false').lower() == 'true'
    is_verbose = "Checking cache candidate:" in message or "Cache hit found:" in message
    if not is_verbose or debug_enabled:
        print(line)
        
    try:
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + "\n")
    except Exception:
        pass

# Define absolute paths for templates and static files based on current directory
try:
    TEMPLATE_DIR = os.path.join(BASE_DIR, 'templates')
    STATIC_DIR = os.path.join(BASE_DIR, 'static')
    os.makedirs(TEMPLATE_DIR, exist_ok=True)
    os.makedirs(STATIC_DIR, exist_ok=True)
        
    app = Flask(__name__, template_folder=TEMPLATE_DIR, static_folder=STATIC_DIR)
except Exception as e:
    # Fallback if abspath fails (rare)
    app = Flask(__name__)

CACHE_DIR = os.path.join(BASE_DIR, 'Cached_results')
DATA_DIR = os.path.join(BASE_DIR, 'data')
CURRENT_EXPOSURES_FILE = os.path.join(STATIC_DIR, 'exposures.json')
SYNONYMS_FILE = os.path.join(DATA_DIR, 'synonyms_cache.json')
ADDITIONAL_EXPOSURES_FILE = os.path.join(DATA_DIR, 'additionalExposure.json')
ADDITIONAL_EXPOSURES_V2_FILE = os.path.join(DATA_DIR, 'additionalExposureV2.json')
EXPOSURE_HIERARCHY_FILE = os.path.join(DATA_DIR, 'exposure_hierarchy.json')
PLOT_DIR = os.path.join(BASE_DIR, 'Plot')
SUMMARY_MANIFEST_FILE = os.path.join(PLOT_DIR, 'summary_manifest.json')
VERIFICATIONS_FILE = os.path.join(DATA_DIR, 'verifications.json')
USAGE_FILE = os.path.join(DATA_DIR, 'usage_stats.json')
DISEASE_SCOPES_FILE = os.path.join(BASE_DIR, 'digestive_cancer_types.csv')

os.makedirs(CACHE_DIR, exist_ok=True)

DEFAULT_MODEL = 'openai.gpt-4o'
DEFAULT_DISEASE = 'Esophagus cancer'

SUMMARY_PLOT_NAMES = {
    'forest-protective',
    'forest-harmful',
    'forest-protective-dietary',
    'forest-harmful-dietary',
    'effect-heterogeneity',
    'egger-heterogeneity',
}
SUMMARY_PLOT_LANGUAGES = frozenset({'zh-CN', 'es', 'fr'})


def _localized_summary_plot_path(filename, language):
    """Resolve a generated locale variant without accepting path input."""
    if language not in SUMMARY_PLOT_LANGUAGES:
        return filename
    return os.path.join('locales', language, os.path.basename(filename))

DEVELOPER_NOTIFICATION_EMAILS = (
    "yus4011@med.cornell.edu",
    "shiyushu2006@gmail.com",
    "margauxdelporte@gmail.com",
)

CONSENSUS_FIELDS = (
    "Effect Size",
    "Lower CI",
    "Upper CI",
    "Cases",
    "Sample Size",
    "exposure_measurement_type",
)

has_openai = bool(os.environ.get("OPENAI_API_KEY"))
has_gemini = bool(os.environ.get("GOOGLE_API_KEY"))
READ_ONLY_MODE = os.environ.get('READ_ONLY_MODE', 'false').lower() == 'true' or not (has_openai or has_gemini)

def _site_cancer_label(primary_site):
    """Return the user-facing parent label for a digestive primary site."""
    special_labels = {
        "Colorectum": "Colorectal cancer",
        "Rectum": "Rectal cancer",
        "Pancreas": "Pancreatic cancer",
    }
    return special_labels.get(primary_site, f"{primary_site} cancer")

def _lower_initial(text):
    return text[:1].lower() + text[1:] if text else text

def _subtype_label(row):
    """Build an indented child label from the most specific CSV fields."""
    specific_subtype = (row.get("Specific subtype") or "").strip()
    if specific_subtype:
        return specific_subtype

    primary_site = (row.get("Primary site") or "").strip()
    anatomic_subsite = (row.get("Anatomic subsite") or "").strip()
    histology = (row.get("Histology") or "").strip()
    prefix = anatomic_subsite or primary_site
    return f"{prefix} {_lower_initial(histology)}".strip()

def _is_parent_category(row):
    histology = (row.get("Histology") or "").strip().casefold()
    estimate_type = (row.get("Estimate type") or "").strip().casefold()
    return histology == "all histologies" or estimate_type.startswith("parent category")

def _belongs_to_parent(child, parent):
    """Map CSV subtype rows to explicit parent-category rows without deriving rates."""
    child_site = (child.get("Primary site") or "").strip().casefold()
    parent_site = (parent.get("Primary site") or "").strip().casefold()
    if child_site == parent_site:
        return True
    if parent_site == "colorectum" and child_site in {"colon", "rectum"}:
        return True
    if parent_site == "liver and intrahepatic bile duct":
        child_subsite = (child.get("Anatomic subsite") or "").strip().casefold()
        return child_site == "liver" or (
            child_site == "bile duct" and child_subsite == "intrahepatic bile duct"
        )
    return False

def _scope_from_row(row, incidence_percent, *, is_parent=False):
    primary_site = (row.get("Primary site") or "").strip()
    label = _site_cancer_label(primary_site) if is_parent else _subtype_label(row)
    return {
        "label": label,
        "value": label,
        "primary_site": primary_site,
        "anatomic_subsite": (row.get("Anatomic subsite") or "").strip(),
        "histology": (row.get("Histology") or "").strip(),
        "specific_subtype": (row.get("Specific subtype") or "").strip(),
        "incidence_percent": incidence_percent,
        "incidence_basis": (
            "General-category value from CSV 50:50 lifetime risk (%)"
            if is_parent else
            "Disease/subtype value from CSV 50:50 lifetime risk (%)"
        ),
        "estimate_type": (row.get("Estimate type") or "").strip(),
        "method_and_caveat": (row.get("Method and caveat") or "").strip(),
        "source_url": (row.get("Lifetime-risk source URL") or "").strip(),
        "children": [],
    }

def load_disease_scopes():
    """Load the CSV as ordered parent scopes with indented subtype children."""
    normalized_rows = []
    with open(DISEASE_SCOPES_FILE, newline='', encoding='utf-8-sig') as handle:
        reader = csv.DictReader(handle)
        required_columns = {
            "Primary site",
            "Histology",
            "50:50 lifetime risk (%)",
        }
        missing_columns = required_columns.difference(reader.fieldnames or [])
        if missing_columns:
            raise ValueError(
                "digestive_cancer_types.csv is missing required columns: "
                + ", ".join(sorted(missing_columns))
            )

        for row_number, row in enumerate(reader, start=2):
            primary_site = (row.get("Primary site") or "").strip()
            histology = (row.get("Histology") or "").strip()
            raw_rate = (row.get("50:50 lifetime risk (%)") or "").strip()
            if not primary_site or not histology or not raw_rate:
                raise ValueError(f"Incomplete disease scope data on CSV row {row_number}")

            try:
                incidence_percent = float(raw_rate)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid 50:50 lifetime risk on CSV row {row_number}: {raw_rate}"
                ) from exc
            if not 0 < incidence_percent < 100:
                raise ValueError(
                    f"50:50 lifetime risk must be between 0 and 100 on CSV row {row_number}"
                )
            normalized_rows.append({
                "row": row,
                "incidence_percent": incidence_percent,
                "is_parent": _is_parent_category(row),
            })

    parent_entries = [entry for entry in normalized_rows if entry["is_parent"]]
    parent_scopes = {
        id(entry): _scope_from_row(
            entry["row"], entry["incidence_percent"], is_parent=True
        )
        for entry in parent_entries
    }

    scopes = []
    for entry in normalized_rows:
        if entry["is_parent"]:
            scopes.append(parent_scopes[id(entry)])
            continue

        matching_parent = next(
            (
                parent_entry for parent_entry in parent_entries
                if _belongs_to_parent(entry["row"], parent_entry["row"])
            ),
            None,
        )
        child_scope = _scope_from_row(entry["row"], entry["incidence_percent"])
        if matching_parent is not None:
            parent_scopes[id(matching_parent)]["children"].append(child_scope)
        else:
            scopes.append(child_scope)
    return scopes + ui_scope_records()

def _safe_email_value(value, fallback="Not available"):
    """Return a one-line value that is safe to place in an email body."""
    text = re.sub(r"[\r\n]+", " ", str(value or "")).strip()
    return text or fallback

def first_author_last_name(study_data):
    """Extract the first author's last name from a saved study record."""
    study_data = study_data or {}
    authors = _safe_email_value(study_data.get("Authors"), fallback="")
    if authors:
        first_author = authors.split(",", 1)[0].strip()
        last_name = re.sub(r"(?:\s+[A-Z][A-Z.'-]*)+$", "", first_author).strip()
        if last_name:
            return last_name

    study_label = _safe_email_value(study_data.get("Study"), fallback="")
    if study_label:
        author_part = re.split(r"\s+et\s+al\.?|\s+\(\d{4}\)", study_label, maxsplit=1, flags=re.IGNORECASE)[0]
        last_name = re.sub(r"(?:\s+[A-Z][A-Z.'-]*)+$", "", author_part).strip()
        if last_name:
            return last_name
    return "Not available"

def _normalise_consensus_value(value):
    if value is None:
        return "none"
    text = str(value).strip().lower()
    return "none" if text in {"", "null", "none", "nan"} else text

def matching_submission_signature(submissions):
    """Return a stable signature when any two crowdsourced submissions match."""
    seen = set()
    for submission in reversed(submissions or []):
        values = tuple(
            _normalise_consensus_value((submission.get("data") or {}).get(field))
            for field in CONSENSUS_FIELDS
        )
        if values in seen:
            payload = json.dumps(dict(zip(CONSENSUS_FIELDS, values)), sort_keys=True)
            return hashlib.sha256(payload.encode("utf-8")).hexdigest()
        seen.add(values)
    return None

def find_saved_study(pmid, exposure=None):
    """Find local author metadata when the browser did not send a study record."""
    safe_exposure = safe_path_component(meta_analysis.get_canonical_name(exposure)) if exposure else None
    search_root = os.path.join(CACHE_DIR, safe_exposure) if safe_exposure else CACHE_DIR
    if not os.path.isdir(search_root):
        return {}
    for root, _, files in os.walk(search_root):
        for filename in files:
            if not filename.endswith(".json"):
                continue
            cached = load_json(os.path.join(root, filename), {})
            for study in cached.get("studies", []) if isinstance(cached, dict) else []:
                if str(study.get("PMID")) == str(pmid):
                    return study
    return {}

def send_developer_notification(event_type, exposure, disease, outcome, pmid, study_data=None):
    """Email developers about a crowdsourced review trigger without changing results."""
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_username = os.environ.get("SMTP_USERNAME")
    smtp_password = os.environ.get("SMTP_PASSWORD")
    smtp_from = os.environ.get("SMTP_FROM") or smtp_username
    use_ssl = os.environ.get("SMTP_USE_SSL", "false").lower() == "true"
    use_tls = os.environ.get("SMTP_USE_TLS", "true").lower() == "true"
    safe_pmid = _safe_email_value(pmid)

    if not smtp_host or not smtp_from:
        message = "SMTP_HOST and SMTP_FROM (or SMTP_USERNAME) must be configured"
        log_event(f"[MetaGut] Developer notification not sent for PMID {safe_pmid}: {message}")
        return False, message
    try:
        smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    except ValueError:
        message = "SMTP_PORT must be an integer"
        log_event(f"[MetaGut] Developer notification not sent for PMID {safe_pmid}: {message}")
        return False, message

    event_label = {
        "matching_submissions": "Two matching crowdsourced submissions",
        "exclusion_flags": "Two or more crowdsourced exclusion flags",
    }.get(event_type, "Crowdsourced review trigger")
    author_last_name = first_author_last_name(study_data)

    email = EmailMessage()
    email["Subject"] = f"MetaGut review requested: PMID {safe_pmid}"
    email["From"] = smtp_from
    email["To"] = ", ".join(DEVELOPER_NOTIFICATION_EMAILS)
    email.set_content(
        "A crowdsourced report requires developer review. Results were not changed.\n\n"
        f"Trigger: {event_label}\n"
        f"Exposure: {_safe_email_value(exposure)}\n"
        f"Disease: {_safe_email_value(disease)}\n"
        f"Outcome: {_safe_email_value(outcome)}\n"
        f"PMID: {safe_pmid}\n"
        f"First author last name: {_safe_email_value(author_last_name)}\n"
        f"PubMed: https://pubmed.ncbi.nlm.nih.gov/{safe_pmid}/\n"
    )

    try:
        smtp_class = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
        with smtp_class(smtp_host, smtp_port, timeout=15) as server:
            if use_tls and not use_ssl:
                server.starttls()
            if smtp_username and smtp_password:
                server.login(smtp_username, smtp_password)
            server.send_message(email)
        log_event(f"[MetaGut] Developer notification sent for PMID {safe_pmid}: {event_type}")
        return True, None
    except Exception as exc:
        log_event(f"[MetaGut] Developer notification failed for PMID {safe_pmid}: {exc}")
        return False, str(exc)

def safe_path_component(value):
    """Return a stable filesystem-safe path component for cache names."""
    chars = []
    for c in str(value).lower():
        if c.isalnum() or c in "._-":
            chars.append(c)
        elif c.isspace():
            chars.append("_")
        else:
            chars.append("_")
    return "".join(chars).strip("_")

def model_cache_priority(requested_model):
    """Prefer the requested model, then fall back to known higher-quality caches."""
    priority = [
        requested_model or DEFAULT_MODEL,
        'anthropic.claude-4.5-sonnet',
        'openai.gpt-5.4-pro',
        'openai.gpt-4o',
        DEFAULT_MODEL,
        'google.gemini-2.5-pro',
        'google.gemini-2.5-flash',
        'google.gemini-2.0-flash',
    ]
    return list(dict.fromkeys(priority))


# Main and summary pages share one saved combined review view.
from scripts import provisional_ui_runtime
from scripts.subexposure_policy import analysis_candidates
PROVISIONAL_UI_DIR = os.path.join(BASE_DIR, 'combined', 'provisional_ui')
NONMALIGNANT_RESULTS_DIR = os.path.join(BASE_DIR, 'combined', 'nonmalignant_extension_2026-09-10')
IBD_RESULTS_DIR = os.path.join(BASE_DIR, 'combined', 'ibd_extension_2026-10-24')
CACHE_DIR = PROVISIONAL_UI_DIR
PLOT_DIR = os.path.join(PROVISIONAL_UI_DIR, 'subexposure_views', 'yes', 'Plot')
SUBEXPOSURE_ROOT = os.path.join(PROVISIONAL_UI_DIR, 'subexposure_views')
_BASE_CANONICAL_CACHE = CACHE_DIR
_BASE_CANONICAL_PLOT = PLOT_DIR

from scripts.fair_quality_selection import adapt_trusted_source_rows, annotate_rows, is_fair_opt_in, prepare_quality_opt_in_rows


class InvalidInterimView(ValueError):
    pass


def nonmalignant_campaign(disease=None):
    if canonical_disease(disease) in IBD_DISEASES:
        return 'ibd_extension_2026-10-24', IBD_RESULTS_DIR
    return 'nonmalignant_extension_2026-09-10', NONMALIGNANT_RESULTS_DIR


def _policy_view(campaign, campaign_root, pointer_path):
    """Verify a completed additive policy generation without reading screening packets."""
    if os.path.islink(pointer_path):
        raise ValueError('Policy pointer must be a regular release file')
    with open(pointer_path, encoding='utf-8') as handle:
        pointer = json.load(handle)
    if not isinstance(pointer, dict):
        raise ValueError('Invalid policy pointer shape')
    relative = pointer['view_path']
    if (campaign != 'ibd_extension_2026-10-24' or pointer.get('schema_version') != 1
            or pointer.get('campaign') != campaign or not isinstance(relative, str)
            or not re.fullmatch(r'policy_views/[A-Za-z0-9][A-Za-z0-9._-]*', relative)):
        raise ValueError('Invalid policy view selection')
    root = os.path.realpath(os.path.join(campaign_root, relative))
    base = os.path.realpath(campaign_root)
    if os.path.commonpath((base, root)) != base or root != os.path.join(base, relative):
        raise ValueError('Policy view escapes its campaign')
    manifest_path = os.path.join(root, 'policy_manifest.json')
    if os.path.islink(manifest_path):
        raise ValueError('Policy manifest must be a regular release file')
    with open(manifest_path, 'rb') as handle:
        manifest_bytes = handle.read()
    if hashlib.sha256(manifest_bytes).hexdigest() != pointer['manifest_sha256']:
        raise ValueError('Policy manifest hash mismatch')
    manifest = json.loads(manifest_bytes)
    r3 = relative == 'policy_views/r3_2026-12-21'
    policy_id = ('full-text-unavailable-skip-2026-12-21-v2' if r3 else
                 'full-text-unavailable-skip-2026-10-25-v1')
    if (not isinstance(manifest, dict) or manifest.get('schema_version') != 1
            or manifest.get('campaign') != campaign or manifest.get('view_path') != relative
            or manifest.get('publication_status') != 'complete'
            or manifest.get('policy_id') != policy_id
            or not re.fullmatch(r'[0-9a-f]{64}', str(manifest.get('source_packet_sha256') or ''))):
        raise ValueError('Invalid completed policy manifest')
    pmids, files = manifest.get('excluded_pmids'), manifest.get('files')
    if (not isinstance(pmids, list)
            or (pmids != ['37160856'] if r3 else len(pmids) != 13 or len(set(pmids)) != 13)
            or any(not isinstance(pmid, str) or not re.fullmatch(r'[1-9][0-9]*', pmid) for pmid in pmids)
            or not isinstance(files, dict)
            or not {'review/discrepancies.csv', 'review/skipped_articles.csv'}.issubset(files)):
        raise ValueError('Invalid policy audit inventory')
    for relative_file, checksum in files.items():
        if (not isinstance(relative_file, str) or not relative_file or '\\' in relative_file
                or os.path.isabs(relative_file) or os.path.normpath(relative_file) != relative_file
                or '..' in Path(relative_file).parts or relative_file == '.'
                or not re.fullmatch(r'[0-9a-f]{64}', str(checksum or ''))):
            raise ValueError('Invalid policy artifact inventory')
    return {'root': root, 'screening_coverage': None, 'kind': 'policy',
            'manifest': manifest, 'manifest_path': manifest_path}


def _verified_policy_artifact(view, relative, *, required=False):
    """Verify just the selected release file against its pinned manifest."""
    path = os.path.join(view['root'], relative)
    if view.get('kind') != 'policy':
        return path
    declared = view['manifest']['files'].get(relative)
    if not declared and not required and not os.path.lexists(path):
        return path  # An omitted scope stays absent in this generation.
    try:
        actual = os.path.realpath(path)
        inside_view = os.path.commonpath((view['root'], actual)) == view['root']
        # Review lists were relocated without changing the sealed logical paths.
        # Permit only their exact corresponding manualReview file, still SHA-bound.
        repo_root = os.path.realpath(BASE_DIR)
        logical_path = os.path.abspath(path)
        relocated_review = (
            relative in {'review/discrepancies.csv', 'review/skipped_articles.csv'}
            and os.path.commonpath((repo_root, logical_path)) == repo_root
            and actual == os.path.join(repo_root, 'manualReview', os.path.relpath(logical_path, repo_root))
        )
        if (not declared or not (inside_view or relocated_review)
                or not os.path.isfile(actual)):
            raise ValueError('Policy artifact is missing or undeclared')
        with open(actual, 'rb') as handle:
            checksum = hashlib.file_digest(handle, 'sha256').hexdigest()
        if checksum != declared:
            raise ValueError('Policy artifact hash mismatch')
    except (OSError, ValueError, TypeError) as error:
        raise InvalidInterimView('The policy results could not be verified.') from error
    return path


def active_nonmalignant_view(disease=None):
    """Pin one verified atomic view selection for the duration of a request."""
    campaign, campaign_root = nonmalignant_campaign(disease)
    if has_request_context() and campaign in getattr(g, 'nonmalignant_views', {}):
        return g.nonmalignant_views[campaign]
    policy_pointer = os.path.join(campaign_root, 'active_policy_view.json')
    pointer_path = os.path.join(campaign_root, 'active_interim_view.json')
    view = None
    if os.path.lexists(policy_pointer):
        try:
            view = _policy_view(campaign, campaign_root, policy_pointer)
            for filename in ('review/discrepancies.csv', 'review/skipped_articles.csv'):
                _verified_policy_artifact(view, filename, required=True)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise InvalidInterimView('The policy results could not be verified.') from error
    elif os.path.lexists(pointer_path):
        try:
            with open(pointer_path, encoding='utf-8') as handle:
                pointer = json.load(handle)
            if not isinstance(pointer, dict):
                raise ValueError('Invalid pointer shape')
            relative = pointer['view_path']
            if (pointer.get('schema_version') != 1 or pointer.get('campaign') != campaign
                    or not isinstance(relative, str)
                    or not re.fullmatch(r'interim_views/[A-Za-z0-9][A-Za-z0-9._-]*', relative)):
                raise ValueError('Invalid view selection')
            root = os.path.realpath(os.path.join(campaign_root, relative))
            base = os.path.realpath(campaign_root)
            if os.path.commonpath((base, root)) != base:
                raise ValueError('View path escapes its campaign')
            with open(os.path.join(root, 'interim_manifest.json'), 'rb') as handle:
                manifest_bytes = handle.read()
            if hashlib.sha256(manifest_bytes).hexdigest() != pointer['manifest_sha256']:
                raise ValueError('Manifest hash mismatch')
            manifest = json.loads(manifest_bytes)
            if not isinstance(manifest, dict):
                raise ValueError('Invalid manifest shape')
            coverage = pointer['screening_coverage']
            if (manifest.get('schema_version') != 1 or manifest.get('campaign') != campaign
                    or manifest.get('view_path') != relative
                    or manifest.get('publication_status') != 'interim_screening_incomplete'
                    or manifest.get('screening_coverage') != coverage
                    or not isinstance(coverage, dict) or coverage.get('incomplete') is not True):
                raise ValueError('Invalid coverage receipt')
            counts = [coverage.get(key) for key in ('original_contexts', 'retained_contexts', 'deferred_contexts')]
            if (any(type(value) is not int or value < 0 for value in counts)
                    or counts[0] != counts[1] + counts[2] or counts[2] == 0):
                raise ValueError('Inconsistent coverage counts')
            view = {'root': root, 'screening_coverage': coverage, 'kind': 'interim',
                    'manifest_path': os.path.join(root, 'interim_manifest.json')}
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise InvalidInterimView('The interim results could not be verified.') from error
    if has_request_context():
        if not hasattr(g, 'nonmalignant_views'):
            g.nonmalignant_views = {}
        g.nonmalignant_views[campaign] = view
    return view


def nonmalignant_result_root(disease=None):
    view = active_nonmalignant_view(disease)
    return view['root'] if view else nonmalignant_campaign(disease)[1]


def nonmalignant_screening_coverage(disease):
    if not is_nonmalignant_disease(disease):
        return None
    view = active_nonmalignant_view(disease)
    return view['screening_coverage'] if view else None


@app.errorhandler(InvalidInterimView)
def unavailable_interim_view(error):
    return jsonify({'error': 'Saved results are temporarily unavailable while their files are verified.'}), 503


@app.before_request
def verify_requested_interim_view():
    if request.path in {'/analyze', '/reanalyze'}:
        data = request.get_json(silent=True) or {}
        if is_nonmalignant_disease(data.get('disease')):
            active_nonmalignant_view(data.get('disease'))


@app.after_request
def annotate_screening_coverage(response):
    if request.path in {'/analyze', '/reanalyze'} and response.is_json and response.status_code == 200:
        data = request.get_json(silent=True) or {}
        payload = response.get_json(silent=True)
        if isinstance(payload, dict):
            coverage = nonmalignant_screening_coverage(data.get('disease'))
            if coverage:
                payload['screening_coverage'] = coverage
            else:
                payload.pop('screening_coverage', None)
            response.set_data(app.json.dumps(payload))
    return response


@app.after_request
def annotate_quality_selection(response):
    """Expose trusted Fair-only permissions without changing saved analyses."""
    if request.path in {'/analyze', '/reanalyze'} and response.is_json and response.status_code == 200:
        payload = response.get_json(silent=True)
        if isinstance(payload, dict) and isinstance(payload.get('studies'), list):
            data = request.get_json(silent=True) or {}
            trusted_rows = adapt_trusted_source_rows(payload['studies'], BASE_DIR, data.get('exposure'))
            payload['studies'] = annotate_rows(trusted_rows, data.get('exposure'))
            payload['quality_filter'] = data.get('quality_filter', 'Moderate+')
            payload['allow_fair_quality'] = is_fair_opt_in(data)
            response.set_data(app.json.dumps(payload))
    return response


def quality_request_rows(studies, data, exposure):
    """Apply the user's inclusion threshold only to trusted request copies."""
    quality = data.get('quality_filter', 'Moderate+')
    trusted_rows = adapt_trusted_source_rows(studies, BASE_DIR, exposure)
    rows = prepare_quality_opt_in_rows(
        trusted_rows, quality, allow_fair_quality=is_fair_opt_in(data), target_exposure=exposure)
    return [row for row in rows if
            (str(row.get('Quality Score') or '').strip().lower() == 'good')
            or (quality != 'Good' and str(row.get('Quality Score') or '').strip().lower() == 'moderate')
            or (is_fair_opt_in(data) and row.get('fair_quality_opted_in') is True)]


@app.before_request
def require_current_saved_view():
    if (CACHE_DIR == _BASE_CANONICAL_CACHE
            and not request.path.startswith(('/static/', '/provisional-assets/', '/subexposure-assets/'))
            and not provisional_ui_runtime.ready(BASE_DIR)):
        return jsonify({'error': 'Saved evidence is being updated. Please try again shortly.'}), 503

@app.route('/provisional-assets/<mode>/<path:filename>')
def provisional_assets(mode, filename):
    if mode not in {'yes', 'no'}:
        return jsonify({'error': 'Plot not found.'}), 404
    return send_from_directory(os.path.join(PROVISIONAL_UI_DIR, 'static', mode), filename)


@app.route('/nonmalignant-assets/<path:filename>')
def nonmalignant_assets(filename):
    return send_from_directory(os.path.join(NONMALIGNANT_RESULTS_DIR, 'static'), filename)


@app.route('/ibd-assets/<path:filename>')
def ibd_assets(filename):
    return send_from_directory(os.path.join(IBD_RESULTS_DIR, 'static'), filename)

def requested_subexposures():
    if not has_request_context():
        return True
    body = request.get_json(silent=True) if request.is_json else {}
    value = request.args.get('include_subexposures')
    if value is None:
        value = (body or {}).get('include_subexposures')
    if value is None:
        value = request.cookies.get('metaGut_subexposures', 'yes')
    return str(value).strip().lower() not in {'no', 'false', '0'}

def subexposure_view_root():
    return os.path.join(SUBEXPOSURE_ROOT, 'yes' if requested_subexposures() else 'no')

def current_ui_cache_root():
    candidate = os.path.join(subexposure_view_root(), 'Cached_results')
    return candidate if CACHE_DIR == _BASE_CANONICAL_CACHE and os.path.isdir(candidate) else CACHE_DIR

def current_ui_plot_root():
    candidate = os.path.join(subexposure_view_root(), 'Plot')
    return candidate if PLOT_DIR == _BASE_CANONICAL_PLOT and os.path.isdir(candidate) else PLOT_DIR

@app.context_processor
def subexposure_template_context():
    return {'subexposure_mode': 'yes' if requested_subexposures() else 'no'}

@app.url_defaults
def subexposure_url_mode(endpoint, values):
    if has_request_context() and (endpoint in {'index', 'summary', 'summary_plot', 'summary_workbook', 'about'} or 'summary' in endpoint):
        values.setdefault('include_subexposures', 'yes' if requested_subexposures() else 'no')

@app.after_request
def remember_subexposure_mode(response):
    if request.method == 'GET' and 'include_subexposures' in request.args:
        response.set_cookie('metaGut_subexposures', 'yes' if requested_subexposures() else 'no', samesite='Lax', max_age=31536000)
    return response

def get_cache_path(disease, exposure, outcome, exclude_meta, use_downstream=False, model=None):
    """Construct a file path for the specific analysis cache and resolve synonyms."""
    # Resolve canonical name first to avoid DHEA vs dehydroepiandrosterone duplicate caches
    canonical_exposure = meta_analysis.get_canonical_name(exposure)
    new_disease = canonical_disease(disease)
    if new_disease is not None:
        # A new-scope cache can never resolve to a historical scientific file.
        slug = lambda value: re.sub(r'[^a-z0-9]+', '_', str(value).lower()).strip('_')
        view = active_nonmalignant_view(new_disease)
        result_root = view['root'] if view else nonmalignant_campaign(new_disease)[1]
        mode_root = os.path.join(result_root, 'subexposure_views',
                                 'yes' if requested_subexposures() else 'no', 'Cached_results')
        cache_root = (mode_root if (view and view.get('kind') == 'policy') or os.path.isdir(mode_root)
                      else os.path.join(result_root, 'Cached_results'))
        suffix = 'all' if use_downstream else 'core'
        filename = f'{slug(new_disease)}_{slug(outcome)}_true_{suffix}.json'
        path = os.path.join(cache_root, slug(canonical_exposure), filename)
        return (_verified_policy_artifact(view, os.path.relpath(path, result_root))
                if view and view.get('kind') == 'policy' else path)
    safe_exposure = safe_path_component(canonical_exposure)
    
    downstream_tag = "all" if use_downstream else "core"
    # Maintain backward compatibility: don't add suffix for the default model or legacy gpt-4o default
    is_default_or_legacy = (model == DEFAULT_MODEL) or (model == 'openai.gpt-4o') or (model == 'anthropic.claude-4.5-sonnet')
    model_tag = "" if not model or is_default_or_legacy else f"_{safe_path_component(model)}"
    safe_analysis = safe_path_component(f"{disease}_{outcome}_{exclude_meta}_{downstream_tag}{model_tag}")
    
    if current_ui_cache_root() != CACHE_DIR:
        safe_exposure = re.sub(r'[^a-z0-9]+', '_', str(canonical_exposure).lower()).strip('_')
        safe_analysis = re.sub(r'[^a-z0-9]+', '_', f"{disease}_{outcome}_{exclude_meta}_{downstream_tag}{model_tag}".lower()).strip('_')
    exposure_dir = os.path.join(current_ui_cache_root(), safe_exposure)
    return os.path.join(exposure_dir, f"{safe_analysis}.json")

def load_json(filepath, default_val):
    if os.path.exists(filepath):
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"Error loading {filepath}: {e}")
            return default_val
    return default_val


def summary_scope_key(disease):
    if is_nonmalignant_disease(disease):
        return re.sub(r'[^a-z0-9]+', '_', str(disease).lower()).strip('_')
    return safe_path_component(disease)


def summary_plot_root(scope_key):
    scopes_by_key = {summary_scope_key(scope['value']): scope['value']
                     for scope in flat_ui_scope_records()}
    if scope_key in scopes_by_key:
        disease = scopes_by_key[scope_key]
        view = active_nonmalignant_view(disease)
        root = view['root'] if view else nonmalignant_campaign(disease)[1]
        relative = os.path.join('subexposure_views', 'yes' if requested_subexposures() else 'no', 'Plot')
        if view and view.get('kind') == 'policy':
            _verified_policy_artifact(view, os.path.join(relative, 'summary_manifest.json'))
        return os.path.join(root, relative)
    return current_ui_plot_root()


def _verify_policy_summary_file(scope_key, path):
    diseases = {summary_scope_key(scope['value']): scope['value'] for scope in flat_ui_scope_records()}
    if scope_key in diseases:
        view = active_nonmalignant_view(diseases[scope_key])
        if view and view.get('kind') == 'policy':
            _verified_policy_artifact(view, os.path.relpath(path, view['root']), required=True)


def load_summary_manifest():
    """Read saved summaries, allowing additive scopes only in their own tree."""
    manifest = load_json(os.path.join(current_ui_plot_root(), 'summary_manifest.json'), {})
    if not isinstance(manifest.get('scopes'), dict):
        manifest = {'scopes': {}}
    campaign_scopes = {}
    for scope in flat_ui_scope_records():
        campaign = nonmalignant_campaign(scope['value'])[0]
        campaign_scopes.setdefault(campaign, []).append(scope['value'])
    for diseases in campaign_scopes.values():
        allowed_keys = {summary_scope_key(disease) for disease in diseases}
        try:
            new_root = summary_plot_root(summary_scope_key(diseases[0]))
            additions = load_json(os.path.join(new_root, 'summary_manifest.json'), {})
        except InvalidInterimView:
            # A damaged additive view must not disable other saved campaigns.
            continue
        new_scopes = additions.get('scopes', {})
        if isinstance(new_scopes, dict):
            manifest['scopes'].update({key: value for key, value in new_scopes.items()
                                      if key in allowed_keys})
    return manifest

def save_json(filepath, data):
    try:
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        with open(filepath, 'w', encoding='utf-8') as f:
            json.dump(sanitize_data(data), f, indent=4)
    except Exception as e:
        print(f"Error saving {filepath}: {e}")

def sanitize_data(data):
    """Recursively replace NaN/Inf values and convert numpy types for JSON compatibility."""
    if isinstance(data, dict):
        return {k: sanitize_data(v) for k, v in data.items()}

    elif isinstance(data, list):
        return [sanitize_data(x) for x in data]
    elif isinstance(data, (np.bool_,)):
        return bool(data)
    elif isinstance(data, (np.integer,)):
        return int(data)
    elif isinstance(data, (np.floating,)):
        val = float(data)
        if np.isnan(val) or np.isinf(val):
            return None
        return val
    elif isinstance(data, float):
        if np.isnan(data) or np.isinf(data):
            return None
    return data

def update_cache_from_verifications(disease, exposure, outcome):
    """
    Retained for compatibility with older callers.

    Crowdsourced submissions are advisory only and must never mutate cached
    studies, exclusions, pooled results, or plots.
    """
    log_event(
        f"[MetaGut] Skipped cache update for {disease}/{exposure}/{outcome}; "
        "crowdsourced reports are advisory only."
    )

@app.route('/')
def index():
    return render_template('index.html')

@app.after_request
def add_cors_headers(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET,POST,OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type,Authorization'
    return response

@app.route('/study-selection')
def study_selection():
    from study_selection import build_selection_flow
    flow = build_selection_flow(request.args.get('disease'), request.args.get('exposure'),
                                request.args.get('outcome'))
    return render_template('study_selection.html', flow=flow, site_name='MetaGut')


@app.route('/about')
def about():
    return render_template('about.html')

@app.route('/summary')
def summary():
    """Show cross-exposure summaries for a selected digestive disease."""
    disease_scopes = load_disease_scopes()
    scopes_by_value = {
        scope["value"]: scope
        for parent in disease_scopes
        for scope in (parent, *parent.get("children", []))
    }
    manifest = load_summary_manifest()
    requested_scope = request.args.get('disease', '').strip()
    selected_scope = requested_scope if requested_scope in scopes_by_value else ''
    if not requested_scope:
        available_scopes = []
        for scope_value in scopes_by_value:
            manifest_scope = manifest.get('scopes', {}).get(summary_scope_key(scope_value), {})
            exposure_count = (
                (manifest_scope.get('workbooks') or {})
                .get('combined', {})
                .get('exposure_count', 0)
            )
            if exposure_count:
                available_scopes.append((int(exposure_count), scope_value))
        if available_scopes:
            selected_scope = max(available_scopes)[1]
    selected_scope_key = summary_scope_key(selected_scope) if selected_scope else ''
    plot_root = summary_plot_root(selected_scope_key)
    if is_nonmalignant_disease(selected_scope):
        manifest = load_json(os.path.join(plot_root, 'summary_manifest.json'), {})
    summary_scope = manifest.get('scopes', {}).get(selected_scope_key)
    manifest_path = os.path.join(plot_root, 'summary_manifest.json')
    plot_version = int(os.path.getmtime(manifest_path)) if os.path.isfile(manifest_path) else None
    return render_template(
        'summary.html',
        disease_scopes=disease_scopes,
        selected_scope=selected_scope,
        selected_scope_key=selected_scope_key,
        selected_scope_label=(scopes_by_value.get(selected_scope) or {}).get('label'),
        summary_scope=summary_scope,
        screening_coverage=nonmalignant_screening_coverage(selected_scope),
        eligibility_note=manifest.get('eligibility_note'),
        generated_at=manifest.get('generated_at'),
        plot_version=plot_version,
    )


@app.route('/summary/plots/<scope_key>/<plot_name>')
def summary_plot(scope_key, plot_name):
    """Serve only generated PDF plots declared in the summary manifest."""
    if plot_name not in SUMMARY_PLOT_NAMES:
        return jsonify({"error": "Summary plot not found."}), 404
    plot_root = summary_plot_root(scope_key)
    scope = load_summary_manifest().get('scopes', {}).get(scope_key, {})
    plot = (scope.get('plots') or {}).get(plot_name, {})
    english_filename = os.path.basename(str(plot.get('filename') or ''))
    if not plot.get('available') or not english_filename:
        return jsonify({"error": "Summary plot is not available yet."}), 404
    language = request.args.get('lang', '').strip()
    localized_filename = _localized_summary_plot_path(english_filename, language)
    declared_locales = plot.get('locales') or {}
    localized_is_declared = (
        language in SUMMARY_PLOT_LANGUAGES
        and declared_locales.get(language) == localized_filename
    )
    filename = (
        localized_filename
        if localized_is_declared and os.path.isfile(os.path.join(plot_root, localized_filename))
        else english_filename
    )
    _verify_policy_summary_file(scope_key, os.path.join(plot_root, filename))
    if not os.path.isfile(os.path.join(plot_root, filename)):
        return jsonify({"error": "Summary plot is not available yet."}), 404
    response = send_from_directory(plot_root, filename, mimetype='application/pdf')
    response.headers['Cache-Control'] = 'no-store, no-cache, max-age=0, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    return response


@app.route('/summary/workbooks/<scope_key>/<dataset>')
def summary_workbook(scope_key, dataset):
    """Download a generated combined or dietary cross-exposure workbook."""
    if dataset not in {'combined', 'dietary'}:
        return jsonify({"error": "Summary workbook not found."}), 404
    plot_root = summary_plot_root(scope_key)
    scope = load_summary_manifest().get('scopes', {}).get(scope_key, {})
    workbook = (scope.get('workbooks') or {}).get(dataset, {})
    filename = os.path.basename(str(workbook.get('filename') or ''))
    if not workbook.get('available') or not filename:
        return jsonify({"error": "Summary workbook is not available yet."}), 404
    _verify_policy_summary_file(scope_key, os.path.join(plot_root, filename))
    if not os.path.isfile(os.path.join(plot_root, filename)):
        return jsonify({"error": "Summary workbook is not available yet."}), 404
    return send_from_directory(
        plot_root,
        filename,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=('yes_' if requested_subexposures() else 'no_') + filename,
    )


def _requested_analysis_locale(data):
    """Read the browser locale while accepting the names used by older clients."""
    data = data or {}
    return meta_analysis.normalize_analysis_locale(
        data.get("locale") or data.get("language") or data.get("lang") or "en"
    )


def _regenerate_cached_localized_plots(
    result,
    disease,
    exposure,
    outcome,
    exclude_meta,
    locale,
):
    """Replace legacy cached plot URLs with localized assets only.

    Cached numerical and narrative results remain untouched.  The original
    extracted study rows are sufficient to recreate the graphics.  Clearing
    the URLs before attempting regeneration guarantees that a failed localized
    render never falls back to a cached English image.
    """
    locale = meta_analysis.normalize_analysis_locale(locale)
    cached_locale = result.get("plot_locale")
    # Legacy caches predate the locale field and their plot assets are English.
    # A newly cached non-English result must be rebuilt before an English user
    # sees it, because the statistical cache key is deliberately locale-neutral.
    if locale == "en" and cached_locale in (None, "en"):
        return result
    if cached_locale == locale:
        locale_token = locale.lower().replace("-", "_")
        expected_suffix = f"_{locale_token}.png"
        primary_urls = (result.get("plot_url"), result.get("funnel_plot_url"))
        if all(
            isinstance(url, str) and url.split("?", 1)[0].endswith(expected_suffix)
            for url in primary_urls
        ):
            return result

    plot_keys = ("plot_url", "funnel_plot_url", "baujat_plot_url")
    for key in plot_keys:
        result[key] = None
    result["plot_locale"] = locale

    studies = result.get("studies")
    if not isinstance(studies, list) or not studies:
        return result

    all_studies = pd.DataFrame(studies)
    required = {"Effect Size", "Lower CI", "Upper CI", "Effect Type", "Study"}
    if not required.issubset(all_studies.columns):
        log_event(
            "[MetaGut] Cached localized plots skipped: required study columns are missing."
        )
        return result

    for column in ("Effect Size", "Lower CI", "Upper CI", "SE"):
        if column in all_studies.columns:
            all_studies[column] = pd.to_numeric(all_studies[column], errors="coerce")
    derived_se = all_studies.apply(meta_analysis.calculate_se, axis=1)
    if "SE" not in all_studies.columns:
        all_studies["SE"] = derived_se
    else:
        all_studies["SE"] = all_studies["SE"].fillna(derived_se)

    analysis_studies = all_studies.dropna(subset=["Effect Size", "SE"]).copy()
    if analysis_studies.empty:
        return result

    try:
        localized = meta_analysis.perform_meta_analysis(
            analysis_studies,
            disease,
            exposure,
            outcome=outcome,
            exclude_meta=exclude_meta,
            df_all=all_studies,
            generate_plots=True,
            locale=locale,
            plot_output_root=os.path.join(subexposure_view_root(), 'static', 'localized'),
            plot_url_prefix='subexposure-assets/' + ('yes' if requested_subexposures() else 'no') + '/localized',
        )
    except Exception as exc:
        log_event(f"[MetaGut] Cached localized plot regeneration failed: {exc}")
        return result

    if localized.get("success"):
        for key in plot_keys:
            result[key] = localized.get(key)
    return result


@app.route('/analyze', methods=['POST'])
def analyze():
    data = request.json or {}
    disease = data.get('disease', DEFAULT_DISEASE)
    exposure = data.get('exposure', 'Coffee')
    outcome = data.get('outcome', 'Incidence')
    exclude_meta = data.get('exclude_meta', False)
    locale = _requested_analysis_locale(data)
    model = data.get('model', DEFAULT_MODEL)
    if model == 'openai.gpt-4o-mini':
        model = DEFAULT_MODEL
    # The UI toggle is removed, so we default to False for downstream terms
    use_downstream = data.get('use_downstream', False)
    force_refresh = data.get('force_refresh', False)
    if force_refresh:
        return jsonify({'error': 'Exposure hierarchy views use saved evidence and cannot start live screening.'}), 400

    started_at = time.time()
    log_event(
        f"[MetaGut] Analyze request: disease={disease}, exposure={exposure}, "
        f"outcome={outcome}, exclude_meta={exclude_meta}, force_refresh={force_refresh}, model={model}"
    )

    best_cache_path = None
    if not force_refresh:
        # Try requested downstream setting first, then fallback to opposite
        for ds_flag in [use_downstream, not use_downstream]:
            for p_model in model_cache_priority(model):
                p_path = get_cache_path(disease, exposure, outcome, exclude_meta, ds_flag, p_model)
                log_event(f"[MetaGut] Checking cache candidate: {p_path}")
                if os.path.exists(p_path):
                    best_cache_path = p_path
                    log_event(f"[MetaGut] Cache hit found: {best_cache_path}")
                    break
            if best_cache_path:
                break
    else:
        log_event("[MetaGut] Force refresh requested; bypassing cached result lookup.")
        if READ_ONLY_MODE:
            return jsonify({"error": "Refreshing evidence is disabled in this read-only deployment."}), 400

    if not best_cache_path:
        return jsonify({'success': True, 'studies': [], 'headline': None,
                        'plot_url': None, 'funnel_plot_url': None, 'baujat_plot_url': None,
                        'summary_html': '<p>No saved evidence is available for this exposure and subexposure setting.</p>',
                        'include_subexposures': 'yes' if requested_subexposures() else 'no'})

    if READ_ONLY_MODE and not best_cache_path:
        log_event("[MetaGut] No cached result found for request in read-only mode.")
        return jsonify({"error": "The digestive-cancer evidence library has not been populated yet. Live analysis is unavailable in this read-only deployment."}), 400

    if best_cache_path:
        log_event(f"[MetaGut] Returning best available cached results from {best_cache_path}")
        result = load_json(best_cache_path, {})
        if result.get('canonical_track') != 'combined':
            return jsonify({'error': 'The saved result is not combined evidence.'}), 409
        screening_stats = result.get("screening_stats")
        if not screening_stats and "studies" in result:
            screening_stats = {
                "total_fetched": "N/A (Legacy Cache)",
                "after_prefilter": "N/A (Legacy Cache)",
                "prefilter_skip": {},
                "llm_screened_in": len(result["studies"]),
                "llm_screened_out": 0,
                "consensus_bypassed": 0,
                "extracted": len(result["studies"])
            }
        if screening_stats:
            log_event("\n" + "="*60)
            log_event("[MetaGut] SCREENING & PIPELINE STATISTICS SUMMARY (LOADED FROM CACHE):")
            log_event(f"  - Total Articles Fetched from PubMed: {screening_stats.get('total_fetched', 0)}")
            log_event(f"  - Articles Remaining After Pre-filter: {screening_stats.get('after_prefilter', 0)}")
            skips = screening_stats.get('prefilter_skip', {})
            if skips:
                skips_str = ", ".join([f"{k}={v}" for k, v in skips.items() if v > 0])
                if skips_str:
                    log_event(f"    (Pre-filter skips: {skips_str})")
            log_event(f"  - LLM Screening:")
            log_event(f"    * Screened IN / Accepted:   {screening_stats.get('llm_screened_in', 0)}")
            log_event(f"    * Screened OUT / Rejected:  {screening_stats.get('llm_screened_out', 0)}")
            log_event(f"    * Consensus Bypassed:       {screening_stats.get('consensus_bypassed', 0)}")
            log_event(f"  - Final Extracted Studies: {screening_stats.get('extracted', 0)}")
            log_event("="*60 + "\n")

        result = result if is_nonmalignant_disease(disease) else _regenerate_cached_localized_plots(
            result,
            disease,
            meta_analysis.get_canonical_name(exposure),
            outcome,
            exclude_meta,
            locale,
        )
    else:
        # Resolve canonical name for analysis engine consumption
        canonical_exposure = meta_analysis.get_canonical_name(exposure)
        log_event(f"[MetaGut] Running new analysis for {disease} / {canonical_exposure} (from '{exposure}') using model: {model}")
        result = meta_analysis.get_analysis_data(
            disease,
            canonical_exposure,
            outcome=outcome,
            exclude_meta=exclude_meta,
            use_downstream=use_downstream,
            model=model,
            locale=locale,
        )
        
        # Cache successful analyses OR empty results
        is_empty = result.get("error") == "No relevant evidence was identified in the reviewed sources."
        if "error" not in result or is_empty:
            result['last_run'] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            # Save using the model that actually ran
            target_cache_path = get_cache_path(disease, exposure, outcome, exclude_meta, use_downstream, model)
            save_json(target_cache_path, result)
            log_event(f"[MetaGut] Saved refreshed result cache to {target_cache_path}")
        else:
            log_event(f"[MetaGut] Analysis returned an error; not caching: {result.get('error')}")
    
    # Inject advisory crowdsourcing counts. Reports never alter study data or results.
    verifications = load_json(VERIFICATIONS_FILE, {})
    canonical_exp = meta_analysis.get_canonical_name(exposure)
    context_key = f"{disease}_{canonical_exp}_{outcome}".lower().replace(" ", "_")
    
    if "studies" in result:
        result['studies'] = analysis_candidates([
            dietary.website_row(complete_ratio_row(row), exposure) for row in result['studies']
        ])
        for study in result['studies']:
            if 'exposure_measurement_type' not in study or study['exposure_measurement_type'] in [None, '', '-']:
                study['exposure_measurement_type'] = 'unclear'
            if 'exposure_measurement_supporting_text' not in study or study['exposure_measurement_supporting_text'] is None:
                study['exposure_measurement_supporting_text'] = ''
            if 'extraction_supporting_text' not in study or not isinstance(study.get('extraction_supporting_text'), dict):
                study['extraction_supporting_text'] = {
                    "sample_size": "",
                    "effect_size": "",
                    "effect_direction": "",
                    "p_value": "",
                    "confidence_interval": "",
                    "outcome_definition": "",
                    "exposure_definition": ""
                }
            else:
                est = study['extraction_supporting_text']
                for k in ["sample_size", "effect_size", "effect_direction", "p_value", "confidence_interval", "outcome_definition", "exposure_definition"]:
                    if k not in est or est[k] is None:
                        est[k] = ""
            pmid = str(study.get('PMID'))
            v_info = verifications.get(pmid, {})
            
            study['exclusions'] = 0
            study['exclusion_flags'] = 0

            # Legacy handling and structured advisory status
            if isinstance(v_info, int):
                study['verifications'] = v_info
                study['verification_status'] = 'partial' if v_info > 0 else 'unverified'
            else:
                context_excl = v_info.get('context_exclusions', {})
                study['exclusion_flags'] = context_excl.get(context_key, 0)
                
                contexts = v_info.get('contexts', {})
                current_context_data = contexts.get(context_key, {})
                
                if current_context_data:
                    submissions = current_context_data.get('submissions', [])
                else:
                    submissions = []
                
                study['verifications'] = len(submissions)
                if matching_submission_signature(submissions) or study['exclusion_flags'] >= 2:
                    study['verification_status'] = 'review_requested'
                elif study['verifications'] > 0:
                    study['verification_status'] = 'partial'
                else:
                    study['verification_status'] = 'unverified'

        # Rebuild the narrative at read time so every legacy cache uses the
        # current guidance without modifying the saved analysis artifact.
        if result.get("headline"):
            result["headline"]["funnel_interpretation"] = (
                meta_analysis.get_funnel_interpretation(
                    disease,
                    exposure,
                    len(result["studies"]),
                    result["headline"].get("eggers_p"),
                    None,
                )
            )
            
    log_event(
        f"[MetaGut] Analyze complete in {time.time() - started_at:.1f}s: "
        f"studies={len(result.get('studies', []))}, error={result.get('error')}"
    )
    if not is_nonmalignant_disease(disease):
        result = provisional_ui_runtime.ensure_plots(result, BASE_DIR, 'yes' if requested_subexposures() else 'no', data, meta_analysis)
    result = provisional_ui_runtime.identify_rows(result, BASE_DIR, 'yes' if requested_subexposures() else 'no')
    return jsonify(sanitize_data(result))

@app.route('/verify', methods=['POST'])
def verify():
    data = request.json or {}
    pmid = str(data.get('pmid') or '').strip()
    study_data = data.get('study_data') or {}
    exposure = data.get('exposure')
    
    # Resolve canonical name for context key consistency
    canonical_exp = meta_analysis.get_canonical_name(exposure) if exposure else "unknown_exposure"
    disease = data.get('disease', DEFAULT_DISEASE)
    outcome = data.get('outcome', 'incidence')
    context_key = f"{disease}_{canonical_exp}_{outcome}".lower().replace(" ", "_")
    
    if not pmid:
        return jsonify({"error": "No PMID provided"}), 400

    if not study_data:
        study_data = find_saved_study(pmid, exposure)
    
    # Load verifications
    verifications = load_json(VERIFICATIONS_FILE, {})
    
    # Initialize entry if not exists or if legacy
    if pmid not in verifications or isinstance(verifications[pmid], int):
        legacy_count = verifications.get(pmid, 0) if isinstance(verifications.get(pmid), int) else 0
        verifications[pmid] = {
            "submissions": [],
            "consensus_data": None,
            "legacy_count": legacy_count,
            "context_exclusions": {},
            "contexts": {}
        }
    
    if "contexts" not in verifications[pmid]:
        verifications[pmid]["contexts"] = {}
        
    if context_key not in verifications[pmid]["contexts"]:
        verifications[pmid]["contexts"][context_key] = {
            "submissions": [],
            "consensus_data": None,
            "notifications": {}
        }

    context = verifications[pmid]["contexts"][context_key]
    context.setdefault("submissions", [])
    context.setdefault("notifications", {})
    # Clear legacy automatic overlays for this context. Runtime analysis also
    # ignores all historical consensus_data values.
    context["consensus_data"] = None
    
    # Extract only the fields we want to track/compare for consensus
    if study_data:
        metrics = {
            "Effect Size": study_data.get("Effect Size"),
            "Lower CI": study_data.get("Lower CI"),
            "Upper CI": study_data.get("Upper CI"),
            "Cases": study_data.get("Cases"),
            "Sample Size": study_data.get("Sample Size"),
            "Design": study_data.get("Design"),
            "Timing": study_data.get("Timing"),
            "Comparison Type": study_data.get("comparison_type"),
            "exposure_measurement_type": study_data.get("exposure_measurement_type")
        }
        
        # Add new submission
        context["submissions"].append({
            "data": metrics,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        })

    matching_signature = matching_submission_signature(context["submissions"])
    notified_signatures = context["notifications"].setdefault("matching_submission_signatures", [])
    notification_sent = False
    notification_already_sent = bool(matching_signature and matching_signature in notified_signatures)
    if matching_signature and not notification_already_sent:
        notification_sent, _ = send_developer_notification(
            "matching_submissions", exposure, disease, outcome, pmid, study_data
        )
        if notification_sent:
            notified_signatures.append(matching_signature)
            context["notifications"]["matching_submission_last_sent_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    save_json(VERIFICATIONS_FILE, verifications)
    
    # Count includes legacy count + new structured submissions
    total_count = len(context["submissions"]) + verifications[pmid].get("legacy_count", 0)
    review_requested = matching_signature is not None
    status = "review_requested" if review_requested else "partial"
    
    return jsonify({
        "success": True, 
        "count": total_count, 
        "status": status,
        "consensus_reached": False,
        "review_requested": review_requested,
        "notification_sent": notification_sent,
        "notification_already_sent": notification_already_sent,
        "results_changed": False
    })

@app.route('/exclude', methods=['POST'])
def exclude():
    data = request.json or {}
    pmid = str(data.get('pmid') or '').strip()
    exposure = data.get('exposure')
    study_data = data.get('study_data') or {}
    canonical_exp = meta_analysis.get_canonical_name(exposure) if exposure else "unknown_exposure"
    disease = data.get('disease', DEFAULT_DISEASE)
    outcome = data.get('outcome', 'incidence')
    context_key = f"{disease}_{canonical_exp}_{outcome}".lower().replace(" ", "_")
    
    if not pmid:
        return jsonify({"error": "No PMID provided"}), 400

    if not study_data:
        study_data = find_saved_study(pmid, exposure)
    
    verifications = load_json(VERIFICATIONS_FILE, {})
    
    # Initialize entry if not exists or if legacy
    if pmid not in verifications or isinstance(verifications[pmid], int):
        legacy_count = verifications.get(pmid, 0) if isinstance(verifications.get(pmid), int) else 0
        verifications[pmid] = {
            "submissions": [],
            "consensus_data": None,
            "legacy_count": legacy_count,
            "context_exclusions": {},
            "contexts": {}
        }
    
    if "context_exclusions" not in verifications[pmid]:
        verifications[pmid]["context_exclusions"] = {}
    if "contexts" not in verifications[pmid]:
        verifications[pmid]["contexts"] = {}
    if context_key not in verifications[pmid]["contexts"]:
        verifications[pmid]["contexts"][context_key] = {
            "submissions": [],
            "consensus_data": None,
            "notifications": {}
        }

    context = verifications[pmid]["contexts"][context_key]
    context.setdefault("notifications", {})
    context["consensus_data"] = None
        
    if context_key not in verifications[pmid]["context_exclusions"]:
        verifications[pmid]["context_exclusions"][context_key] = 0
            
    verifications[pmid]["context_exclusions"][context_key] += 1
    exclusion_count = verifications[pmid]["context_exclusions"][context_key]

    notification_sent = False
    notification_already_sent = bool(context["notifications"].get("exclusion_flags_sent_at"))
    if exclusion_count >= 2 and not notification_already_sent:
        notification_sent, _ = send_developer_notification(
            "exclusion_flags", exposure, disease, outcome, pmid, study_data
        )
        if notification_sent:
            context["notifications"]["exclusion_flags_sent_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    save_json(VERIFICATIONS_FILE, verifications)
    
    return jsonify({
        "success": True,
        "pmid": pmid,
        "context_key": context_key,
        "exclusions": exclusion_count,
        "review_requested": exclusion_count >= 2,
        "notification_sent": notification_sent,
        "notification_already_sent": notification_already_sent,
        "results_changed": False
    })

@app.route('/reanalyze', methods=['POST'])
def reanalyze():
    data = request.json or {}
    studies = data.get('studies', [])
    disease = data.get('disease', 'Custom Analysis')
    exposure = data.get('exposure', 'Custom Exposure')
    
    saved = load_json(get_cache_path(disease, exposure, data.get('outcome', 'Incidence'), True, False), {})
    saved['studies'] = [complete_ratio_row(row) for row in
                        adapt_trusted_source_rows(saved.get('studies', []), BASE_DIR, exposure)]
    try:
        studies = provisional_ui_runtime.bind_submitted_rows(studies, saved, BASE_DIR, 'yes' if requested_subexposures() else 'no')
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 409

    from scripts.subexposure_views import submitted_rows
    studies = [complete_ratio_row(row) for row in studies]
    # Rerun the existing overlap election for ordinary rows before adding
    # quality-only Fair candidates; the shared helper keeps selected studies first.
    fair_candidates = [row for row in studies if str(row.get('Quality Score') or '').strip().lower() == 'fair']
    ordinary_rows = [row for row in studies if str(row.get('Quality Score') or '').strip().lower() != 'fair']
    studies = submitted_rows(ordinary_rows, exposure, requested_subexposures())
    studies = quality_request_rows(studies + fair_candidates, data, exposure)
    # Deselecting a stratum does not turn a two-sex report with unmatched
    # reference groups into a single-sex study. Keep it visible for review.
    if (data.get('analysis_settings') or {}).get('sex', 'both') == 'both':
        for row in studies:
            if row.get('sex_pair_unverified') is True:
                row.update(ui_display_only=True, ui_display_reason=(
                    'The sex-specific estimates do not report a comparable contrast.'))
    # Projection above restores source-level intake subtypes for selection.
    studies = [dietary.website_row(row, exposure) for row in studies]

    if not studies:
        return jsonify({"error": "No studies provided for analysis."})
    
    # Convert list of dicts to DataFrame
    df = pd.DataFrame(studies)
    
    # Ensure numeric columns are floats
    numeric_cols = ['Effect Size', 'Lower CI', 'Upper CI', 'SE']
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors='coerce')
            
    request_digest = hashlib.sha256(json.dumps({'mode': requested_subexposures(), 'disease': disease, 'exposure': exposure, 'studies': studies}, sort_keys=True, default=str).encode()).hexdigest()[:20]
    plot_root = os.path.join(subexposure_view_root(), 'static', 'reanalysis', request_digest)
    plot_prefix = 'subexposure-assets/' + ('yes' if requested_subexposures() else 'no') + '/reanalysis/' + request_digest
    if is_nonmalignant_disease(disease):
        plot_root = os.path.join(nonmalignant_campaign(disease)[1], 'static', 'reanalysis', request_digest)
        asset_route = 'ibd-assets' if canonical_disease(disease) in IBD_DISEASES else 'nonmalignant-assets'
        plot_prefix = asset_route + '/reanalysis/' + request_digest
    result = meta_analysis.perform_meta_analysis(
        df,
        disease,
        exposure,
        outcome=data.get('outcome', 'Incidence'),
        exclude_meta=data.get('exclude_meta', False),
        locale=_requested_analysis_locale(data),
        plot_output_root=plot_root,
        plot_url_prefix=plot_prefix,
    )
    result['include_subexposures'] = 'yes' if requested_subexposures() else 'no'
    return jsonify(sanitize_data(result))

@app.route('/usage')
def usage():
    stats = load_json(USAGE_FILE, {})
    
    # Calculate costs
    # Pricing per token (per 1M tokens)
    pricing = {
        # OpenAI
        "gpt-4o-mini":        {"in": 0.15  / 1_000_000, "out": 0.60  / 1_000_000},
        "openai.gpt-4o-mini": {"in": 0.15  / 1_000_000, "out": 0.60  / 1_000_000},
        "gpt-4o":             {"in": 2.50  / 1_000_000, "out": 10.00 / 1_000_000},
        "gpt-4.1":            {"in": 2.00  / 1_000_000, "out": 8.00  / 1_000_000},
        "openai.gpt-4.1":     {"in": 2.00  / 1_000_000, "out": 8.00  / 1_000_000},
        # Gemini
        "gemini-2.0-flash":         {"in": 0.10 / 1_000_000, "out": 0.40  / 1_000_000},
        "gemini-2.5-flash":         {"in": 0.30 / 1_000_000, "out": 2.50  / 1_000_000},
        "google.gemini-2.5-flash":  {"in": 0.30 / 1_000_000, "out": 2.50  / 1_000_000},
        "gemini-2.5-pro":           {"in": 1.25 / 1_000_000, "out": 10.00 / 1_000_000},
        "google.gemini-2.5-pro":    {"in": 1.25 / 1_000_000, "out": 10.00 / 1_000_000},
    }

    def compute_cost_breakdown(usage_dict):
        total = 0
        rows = []
        for model, d in usage_dict.items():
            price = pricing.get(model, {"in": 0, "out": 0})
            cost = (d["input_tokens"] * price["in"]) + (d["output_tokens"] * price["out"])
            total += cost
            rows.append({
                "model": model,
                "input_tokens": d["input_tokens"],
                "output_tokens": d["output_tokens"],
                "calls": d["calls"],
                "cost": round(cost, 4)
            })
        return round(total, 4), rows

    total_cost, detailed_stats = compute_cost_breakdown(stats)

    # Last-analysis cost
    last_stats = load_json(os.path.join(DATA_DIR, 'last_analysis_usage.json'), {})
    last_cost, last_detailed = compute_cost_breakdown(last_stats)

    return jsonify({
        "total_cost": total_cost,
        "models": detailed_stats,
        "last_analysis_cost": last_cost,
        "last_analysis_models": last_detailed,
    })

def get_last_updated_time():
    """Find the latest modification time of any file in CACHE_DIR as a Unix timestamp."""
    latest_time = 0.0
    if os.path.exists(CACHE_DIR):
        for root, dirs, files in os.walk(CACHE_DIR):
            for file in files:
                if file.endswith('.json'):
                    fp = os.path.join(root, file)
                    try:
                        mtime = os.path.getmtime(fp)
                        if mtime > latest_time:
                            latest_time = mtime
                    except Exception:
                        pass
    return latest_time if latest_time > 0 else None

@app.route('/api/config')
def get_config():
    """Return read-only status, last updated time, and the list of pre‑cached exposures."""
    exposures = []
    if os.path.exists(CACHE_DIR):
        for d in os.listdir(CACHE_DIR):
            d_path = os.path.join(CACHE_DIR, d)
            if os.path.isdir(d_path):
                try:
                    if any(f.endswith('.json') for f in os.listdir(d_path)):
                        exposures.append(d)
                except Exception:
                    pass
    for mode in ('yes', 'no'):
        root = os.path.join(SUBEXPOSURE_ROOT, mode, 'Cached_results')
        if os.path.isdir(root):
            exposures.extend(name for name in os.listdir(root) if os.path.isdir(os.path.join(root, name)))
    last_updated = get_last_updated_time()
    campaign_statuses = {}
    for disease in (None, IBD_DISEASES[0]):
        try:
            interim = active_nonmalignant_view(disease)
        except InvalidInterimView:
            continue  # Other saved disease campaigns remain available independently.
        result_root = interim['root'] if interim else nonmalignant_campaign(disease)[1]
        for mode in ('yes', 'no'):
            root = os.path.join(result_root, 'subexposure_views', mode, 'Cached_results')
            if os.path.isdir(root):
                exposures.extend(name for name in os.listdir(root) if os.path.isdir(os.path.join(root, name)))
        campaign = nonmalignant_campaign(disease)[0]
        if interim:
            campaign_statuses[campaign] = {'publication_status': (
                interim['manifest']['publication_status'] if interim.get('kind') == 'policy'
                else 'interim_screening_incomplete')}
            if interim.get('kind') == 'policy':
                campaign_statuses[campaign]['policy_id'] = interim['manifest']['policy_id']
        manifest_path = (interim['manifest_path'] if interim else
                         os.path.join(BASE_DIR, 'data', 'monthly_updates', campaign, 'publication_report.json'))
        if os.path.isfile(manifest_path):
            last_updated = max(last_updated or 0, os.path.getmtime(manifest_path))
    exposures = sorted(set(exposures))
    return jsonify({
        "read_only": True,
        "cached_exposures": exposures,
        "last_updated": last_updated,
        "campaign_statuses": campaign_statuses,
    })

@app.route('/api/disease-scopes')
def get_disease_scopes():
    """Return the CSV-backed digestive cancer site/subtype hierarchy."""
    try:
        scopes = load_disease_scopes()
    except (OSError, ValueError) as exc:
        return jsonify({"error": str(exc), "scopes": []}), 500
    return jsonify({
        "source": "digestive_cancer_types.csv",
        "additional_source": "nonmalignant_disease_config.py",
        "incidence_field": "50:50 lifetime risk (%)",
        "parent_incidence_method": "explicit_csv_parent_row",
        "scopes": scopes,
    })

# Diagnostic endpoint for cache status
@app.route('/debug/cache_status', methods=['POST'])
def debug_cache_status():
    data = request.json or {}
    disease = data.get('disease', DEFAULT_DISEASE)
    exposure = data.get('exposure', 'Coffee')
    outcome = data.get('outcome', 'Incidence')
    exclude_meta = data.get('exclude_meta', False)
    model = data.get('model', DEFAULT_MODEL)
    use_downstream = data.get('use_downstream', False)
    path = get_cache_path(disease, exposure, outcome, exclude_meta, use_downstream, model)
    exists = os.path.exists(path)
    return jsonify({
        "cache_path": path,
        "exists": exists,
        "message": f"Cache {'found' if exists else 'not found'} for exposure '{exposure}'"
    })

@app.route('/api/exposures')
def get_ui_exposures():
    """Return the collision-deduped current/additional UI catalog."""
    return jsonify(
        build_ui_exposure_catalog(
            CURRENT_EXPOSURES_FILE,
            (ADDITIONAL_EXPOSURES_FILE, ADDITIONAL_EXPOSURES_V2_FILE),
            EXPOSURE_HIERARCHY_FILE,
        )
    )


@app.route('/api/synonyms')
def get_synonyms():
    """Return bounded UI aliases without merging colliding vocabularies."""
    synonyms = build_ui_synonym_catalog(
        SYNONYMS_FILE,
        CURRENT_EXPOSURES_FILE,
        (ADDITIONAL_EXPOSURES_FILE, ADDITIONAL_EXPOSURES_V2_FILE),
        EXPOSURE_HIERARCHY_FILE,
    )
    return jsonify(synonyms)

@app.route('/static/<path:filename>')
def serve_static(filename):
    return send_from_directory(STATIC_DIR, filename)



# Latest-cohort summaries are additive views over the saved release.
def latest_cohort_mode():
    """Default to the latest poolable publication; explicit no includes earlier records."""
    if not has_request_context():
        return False
    value = request.args.get('latest_cohort', request.args.get('keep_latest_cohort', 'yes'))
    normalized = str(value).strip().casefold()
    if normalized not in {'yes', 'true', '1', 'no', 'false', '0'}:
        raise ValueError('latest_cohort must be yes or no.')
    return normalized in {'yes', 'true', '1'}


@app.before_request
def validate_latest_cohort_summary_mode():
    try:
        latest_cohort_mode()
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

@app.context_processor
def latest_cohort_template_context():
    return {'latest_cohort': latest_cohort_mode()}

@app.url_defaults
def latest_cohort_summary_urls(endpoint, values):
    if has_request_context() and 'summary' in endpoint:
        values.setdefault('latest_cohort', 'yes' if latest_cohort_mode() else 'no')

def _cohort_summary_root(root):
    return os.path.join(root, 'cohort_latest') if latest_cohort_mode() and os.path.basename(root) != 'cohort_latest' else root

_all_records_current_ui_plot_root = current_ui_plot_root
def current_ui_plot_root(*args, **kwargs):
    return _cohort_summary_root(_all_records_current_ui_plot_root(*args, **kwargs))

_all_records_summary_plot_root = summary_plot_root
def summary_plot_root(*args, **kwargs):
    return _cohort_summary_root(_all_records_summary_plot_root(*args, **kwargs))


# Every summary/download validates the registry used to generate its values.
from cohort_summary_support import validate_cohort_summary_file
_all_records_load_json = load_json
def load_json(filepath, default_val):
    payload = _all_records_load_json(filepath, default_val)
    return validate_cohort_summary_file(filepath, payload, default_val, BASE_DIR, latest_cohort_mode())

# Recompute saved evidence under request-local baseline/display settings.
from analysis_settings_backend import install_app as install_analysis_settings
install_analysis_settings(app, meta_analysis, __file__)

@app.route('/subexposure-assets/<mode>/<path:filename>')
def subexposure_assets(mode, filename):
    if mode not in {'yes', 'no'}:
        return jsonify({'error': 'Unknown subexposure mode.'}), 404
    return send_from_directory(os.path.join(SUBEXPOSURE_ROOT, mode, 'static'), filename)


# Completed IBD policies use a separate seal for additive latest-cohort summaries.
from ibd_cohort_summary import install_ibd_summary_adapter
install_ibd_summary_adapter(globals())


from sample_size_summary import install_app as install_sample_size_summary
install_sample_size_summary(app, globals())

if __name__ == '__main__':
    # Keep local apps on separate ports; preserve PORT for hosted deployments.
    port = int(os.environ.get('PORT', 5003))
    host = '0.0.0.0' if 'PORT' in os.environ else '127.0.0.1'
    print(f'Starting MetaGut. Open http://127.0.0.1:{port}', flush=True)
    # Register every route before starting; disable reloads during analysis.
    app.run(host=host, port=port, debug=True, use_reloader=False)
