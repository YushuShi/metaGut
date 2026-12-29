"""Resolve measurement for each estimate, including legacy dietary overrides."""
from __future__ import annotations
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
import re
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
AUDIT_FIELDS = (
    'exposure_measurement_type_original', 'exposure_measurement_original_fields',
    'exposure_measurement_overridden', 'exposure_measurement_policy',
)
ALIASES = ('exposure_measurement_type', 'exposure_measurement',
           'Exposure Measurement Type', 'Exposure Measurement', 'Exposure measurement')


def key(value):
    text = unicodedata.normalize('NFKC', str(value or '')).casefold()
    return re.sub(r'[^a-z0-9]+', '_', text).strip('_')


@lru_cache(maxsize=16)
def _config(path, mtime_ns):
    return json.loads(Path(path).read_text())


def config(repo_root=None):
    path = Path(repo_root or ROOT) / 'data/dietary_only_exposures.json'
    return _config(str(path), path.stat().st_mtime_ns)


def is_dietary_only_exposure(exposure, repo_root=None):
    return key(exposure) in {key(name) for name in config(repo_root)['exposures']}


def exposure_for(record):
    return (record.get('hierarchy_requested_exposure') or record.get('Displayed Exposure')
            or record.get('displayed_exposure') or record.get('exposure')
            or record.get('Exposure') or record.get('Direct Exposure')
            or record.get('direct_exposure'))


# Use fields tied to the selected estimate. Article titles and abstracts can
# describe several exposures, covariates, and outcomes in the same sentence.
_SPECIMEN = re.compile(
    r'\b(?:human biospecimens?|biospecimens?|biomarkers?|circulating|serum|plasma|'
    r'blood(?! (?:relative|pressure|donor))|urine|urinary(?! (?:tract|bladder))|'
    r'saliva|salivary|hair|toenails?|tissue|erythrocytes?|fecal|faecal|stool|'
    r'metabolomics|methylation|consumption marker)\b'
)
_INTAKE = re.compile(
    r'\b(?:intakes?|consumption|dietary|diet|foods?|beverages?|supplements?|'
    r'supplementation|supplemental|ffqs?|servings?|drinks?)\b'
)
_SUPPLEMENT = re.compile(r'\b(?:supplements?|supplementation|supplemental)\b')
_TOTAL = re.compile(r'\btotal (?:\w+ ){0,5}intake\b')
_DAILY_DOSE = re.compile(r'\b(?:[mkμu]?g|mcg|iu|dfe)\s*(?:/|per )\s*(?:d|day)\b')
_DIRECT_MEASUREMENT = re.compile(
    r'\b(?:measured|quantified|assessed|levels?|concentrations?|assays?|ffq|food.frequency questionnaire)\b', re.I
)
_UNCLEAR = {'', 'none', 'unclear', 'unknown', 'na', 'n_a', 'not_specified', 'not_reported', 'nan'}
_INTAKE_TYPES = {'dietary_intake', 'supplement', 'total_intake'}


def _method(value, *, descriptor=False):
    """Classify an unambiguous measurement, leaving mixed descriptions open."""
    if not isinstance(value, str):
        return None
    text = unicodedata.normalize('NFKC', value).casefold().replace('_', ' ').replace('-', ' ')
    if re.search(r'\b(?:predicted|proxy|ecological|genetically|imputed|estimated serum)\b', text):
        return None
    specimen = _SPECIMEN.search(text)
    intake = _INTAKE.search(text)
    if specimen:
        return None if intake else 'human_biospecimen'
    if _TOTAL.search(text) or (_SUPPLEMENT.search(text) and re.search(r'\b(?:dietary intake|foods?|beverages?)\b', text)):
        return 'total_intake'
    if _SUPPLEMENT.search(text):
        return 'supplement'
    if intake:
        return 'dietary_intake'
    if descriptor and re.search(r'\b(?:questionnaire|recall|self report(?:ed)?)\b', text):
        return 'dietary_intake'
    return None


def _contrast_method(value):
    if not isinstance(value, str):
        return None
    return _method(re.split(r'\b(?:within|among|adjusted for)\b', value, flags=re.I)[0])


def _original(row):
    fields = row.get('exposure_measurement_original_fields')
    if isinstance(fields, dict):
        return fields
    if isinstance(row.get('exposure_measurement_type_original'), str) or row.get('exposure_measurement_overridden') is True:
        return {'exposure_measurement_type': row.get('exposure_measurement_type_original')}
    return row


def _resolve(row, exposure, repo_root):
    # An inherited parent can differ from the measured exposure. A legacy
    # project label is never evidence of the original method.
    sources = [row]
    for field in ('combined_source_extraction', 'extraction'):
        if isinstance(row.get(field), dict):
            sources.append(row[field])
    descriptors = [original.get(field) for original in map(_original, sources) for field in ALIASES]
    for field in ('comparison_group', 'reference_group', 'exposure_subtype', 'comparison_type'):
        for source in sources:
            method = _contrast_method(source.get(field))
            if method:
                return method, field
    for source in sources:
        support = source.get('exposure_measurement_supporting_text')
        if isinstance(support, str) and _DIRECT_MEASUREMENT.search(support):
            method = _contrast_method(support)
            if method:
                return method, 'measurement_evidence'
        details = source.get('extraction_supporting_text')
        evidence = source.get('evidence')
        for field in ('exposure_measurement_type', 'exposure_measurement', 'exposure_definition'):
            for block in (evidence, details):
                value = block.get(field) if isinstance(block, dict) else None
                method = _contrast_method(value.get('excerpt') if isinstance(value, dict) else value)
                if method:
                    return method, 'measurement_evidence'
    for value in descriptors:
        method = _method(value, descriptor=True)
        if method:
            return method, 'reported_method'
    for source in sources:
        for field in ('exposure_measurement_supporting_text', 'scale', 'unit', 'supporting_text'):
            method = _method(source.get(field))
            if method:
                return method, 'measurement_evidence'
    if 'mixed' in descriptors and any(key(source.get('exposure_subtype')).startswith('total_') for source in sources):
        return 'total_intake', 'exposure_subtype'
    if all(key(value) in _UNCLEAR or key(value) == 'mixed' for value in descriptors):
        for source in sources:
            if any(_DAILY_DOSE.search(str(source.get(k, '')).casefold())
                   for k in ('comparison_group', 'reference_group', 'unit')):
                return ('total_intake' if 'mixed' in descriptors else 'dietary_intake'), 'daily_dose'
    # Reserve the existing food list as a fallback for missing method data.
    # A genuinely mixed or unrecognized measurement does not authorize it.
    direct = row.get('direct_exposure') or row.get('Direct Exposure') or row.get('subexposure_source')
    if ((direct or exposure) and all(key(value) in _UNCLEAR for value in descriptors)
            and is_dietary_only_exposure(direct or exposure, repo_root)):
        return 'dietary_intake', 'food_list_fallback'
    return 'unclear', 'unresolved'


def apply_row(record, exposure=None, repo_root=None, *, inplace=False, website=False):
    """Normalize the effective measurement without altering source evidence."""
    if not isinstance(record, dict):
        return deepcopy(record) if not inplace else record
    row = record if inplace else deepcopy(record)
    target = exposure if exposure is not None else exposure_for(row)
    original = _original(row)
    measurement, source = _resolve(row, target, repo_root)
    # Preserve the published intake subtype when the article already provided
    # one. Distinct source labels can be grouped by an explicit website filter.
    reported = original.get('exposure_measurement_type')
    if measurement in _INTAKE_TYPES and isinstance(reported, str) and reported in _INTAKE_TYPES:
        if not website or measurement == 'dietary_intake':
            measurement = reported
    subtype = measurement if website and measurement in {'supplement', 'total_intake'} else None
    if subtype:
        measurement = 'dietary_intake'
    if original is row and row.get('exposure_measurement_type') == measurement and not subtype:
        return row
    if original is row and measurement == 'unclear' and not any(k in row for k in ALIASES):
        return row
    fields = {field: deepcopy(original[field]) for field in ALIASES if field in original}
    row['exposure_measurement_original_fields'] = fields
    row['exposure_measurement_type_original'] = fields.get('exposure_measurement_type')
    for field in ALIASES[1:]:
        if field in fields:
            row[field] = fields[field]
    row['exposure_measurement_type'] = measurement
    row['exposure_measurement_overridden'] = source == 'food_list_fallback'
    row['exposure_measurement_policy'] = {
        'id': 'article-measurement-v2', 'source': source,
    }
    if subtype:
        row['exposure_measurement_policy']['intake_type'] = subtype
    return row


def website_row(record, exposure=None, repo_root=None):
    """Group food, beverage, supplement and total intake after resolving the estimate."""
    row = apply_row(record, exposure, repo_root, website=True)
    if isinstance(row, dict):
        row.setdefault('exposure_measurement_type', 'unclear')
    return row


def apply_record(record, exposure=None, repo_root=None, *, inplace=False):
    """Apply to one effective screening record and its extraction/extra estimates.

    Raw model response, request, history, and audit fields are never traversed.
    """
    if not isinstance(record, dict):
        return deepcopy(record) if not inplace else record
    result = record if inplace else deepcopy(record)
    target = exposure if exposure is not None else exposure_for(result)
    apply_row(result, target, repo_root, inplace=True)
    extraction = result.get('extraction')
    if isinstance(extraction, dict):
        result['extraction'] = apply_record(extraction, target, repo_root, inplace=True)
    for field in ('additional_records', 'additional_extractions'):
        if isinstance(result.get(field), list):
            result[field] = [apply_record(child, target, repo_root, inplace=True) for child in result[field]]
    return result


def prompt_note(exposure=None, repo_root=None):
    return (
        "\nFor each selected estimate, classify the actual exposure measurement in the article. "
        "Use dietary_intake for reported food, beverage, supplement or total intake, "
        "and human_biospecimen for measurements in biological samples. "
        "Use the selected contrast when the article reports both. Do not infer measurement "
        "from an exposure name or a different estimate. If unresolved, use unclear. "
        "Record the measurement method in supporting_text.\n"
    )


# Descriptive aliases for adapters in the individual repositories.
apply_dietary_only_policy = apply_record
is_dietary_only = is_dietary_only_exposure
PROMPT = prompt_note()
