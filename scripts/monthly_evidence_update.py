#!/usr/bin/env python3
"""Discover and audit newly published MetaGut digestive-cancer evidence.

The workflow is deliberately resumable. Discovery writes an immutable candidate
packet before any relevance screening or saved-result mutation takes place.
"""

from __future__ import annotations

import argparse
import calendar
import concurrent.futures
import glob
import hashlib
import json
import math
import os
import re
import shutil
import socket
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import NormalDist
from typing import Any, Callable, Iterable, Iterator, Mapping, TypeVar

import httpx
from Bio import Entrez
from dotenv import load_dotenv
from openai import OpenAI


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from automation import monthly_profile
from digestive_cancer_config import (
    digestive_cancer_fetch_manifest,
    digestive_cancer_queries,
)
from scripts.screening_usage import (
    MODEL_PRICING_USD_PER_MILLION,
    canonical_pricing_model,
    add_usage,
    calculated_cost_usd,
    effective_cost,
    empty_usage,
    reconcile_usage_from_ledger,
    snapshot_usage,
)
from scripts import ncbi_resilience
from scripts import pdf_only_r3_policy as pdf_only_policy
from scripts import reclassification_review
from scripts import poolability_policy
from scripts import dietary_only_policy as dietary
from scripts import incidence_endpoint
from scripts.pmc_pdf_contract import (
    PmcPdfContractError,
    validate_and_extract_pmc_pdf,
    validate_pmc_pdf_receipt,
)
from scripts.screening_contract import (
    ESTIMATE_IDENTITY_FIELDS,
    SEMANTIC_CONTRACT_VERSION,
    digest_json,
    digest_strings,
    estimate_bundle_digest,
    estimate_identity_digest,
    exact_model_results,
    merge_r3_estimate_bundle,
    normalize_and_apply_inversion,
    result_units,
    strict_bool,
    validate_and_extract_jats,
    validate_and_extract_pmc_html,
    validate_pmc_html_receipt,
    validate_pmc_receipt,
    validate_result_units,
)

DATA_DIR = REPO_ROOT / "data"
CACHE_DIR = REPO_ROOT / "Cached_results"
EXPOSURES_FILE = REPO_ROOT / "static" / "exposures.json"
SYNONYMS_FILE = DATA_DIR / "synonyms_cache.json"
ADDITIONAL_EXPOSURES_FILE = DATA_DIR / "additionalExposure.json"
ADDITIONAL_EXPOSURES_V2_FILE = DATA_DIR / "additionalExposureV2.json"
EXPOSURE_REVISION_FILE = DATA_DIR / "exposure_revision_manifest.json"
EXPOSURE_HIERARCHY_FILE = DATA_DIR / "exposure_hierarchy.json"
ADDITIONAL_EXPOSURE_COST_FILE = REPO_ROOT / "additionalExposureCost.txt"

CANCER_QUERIES = digestive_cancer_queries()
CANCER_SCOPE_SUMMARY = "; ".join(CANCER_QUERIES)

SCREENING_PROTOCOL_VERSION = 5
SCREENING_PACKET_SCHEMA_VERSION = 2
# R1 is an already-completed, valid Luna generation and must remain reusable.
# R2 has its own protocol lineage because changing its transport/output contract
# must not invalidate or rewrite R1.  Version 1 was the legacy Chat Completions
# free-form JSON route; version 2 is Responses with strict Structured Outputs.
SECOND_SCREEN_STAGE_PROTOCOL_VERSION = 2
SECOND_SCREEN_API_STYLE = "responses"
SECOND_SCREEN_STRUCTURED_OUTPUT_VERSION = 1
PMC_MINIMUM_TEXT_CHARACTERS = 5000
POOLABLE_JBI_GRADES = frozenset({"Moderate", "Good"})
POOLABLE_RATIO_EFFECT_TYPES = frozenset({"OR", "RR", "IRR", "HR"})
SCREENING_MODEL_CONFIG = {
    "first": ("MONTHLY_FIRST_SCREEN_MODEL", "gpt-5.6-luna"),
    "second": ("MONTHLY_SECOND_SCREEN_MODEL", "gpt-5.6-sol"),
    "full_text": ("MONTHLY_FULL_TEXT_MODEL", "gpt-5.6-luna"),
}
# Isolated campaigns opt in explicitly. The historical defaults and their
# hashes remain unchanged when this mapping is empty.
_SCREENING_PROFILE: dict[str, dict[str, str]] = {}


def configure_screening_profile(*, models: Mapping[str, str], efforts: Mapping[str, str]) -> None:
    """Install an explicit, complete model/effort contract for one campaign."""
    stages = set(SCREENING_MODEL_CONFIG)
    if set(models) != stages or set(efforts) != stages:
        raise ValueError("A screening profile must specify every stage model and effort")
    approved_models = {
        "first": {"gpt-5.6-luna", "gpt-6-luna"},
        "second": {"gpt-5.6-sol", "gpt-6.1-sol"},
        "full_text": {"gpt-5.6-luna", "gpt-6-luna"},
    }
    approved_efforts = {"none", "low", "medium", "high", "xhigh", "max"}
    profile = {}
    for stage in stages:
        model, effort = str(models[stage]), str(efforts[stage])
        if model not in approved_models[stage] or effort not in approved_efforts:
            raise ValueError(f"Unsupported screening profile for {stage}: {model}/{effort}")
        if model == "gpt-6.1-sol" and effort == "none":
            raise ValueError("GPT-6.1 Sol does not support none reasoning effort")
        profile[stage] = {"model": model, "reasoning_effort": effort}
    _SCREENING_PROFILE.clear()
    _SCREENING_PROFILE.update(profile)


def clear_screening_profile() -> None:
    """Restore the sealed historical pipeline contract without changing files."""
    _SCREENING_PROFILE.clear()


def screening_request_parameters(stage: str) -> dict[str, Any]:
    if stage not in SCREENING_MODEL_CONFIG:
        raise ValueError(f"Unknown screening stage: {stage}")
    profile = _SCREENING_PROFILE.get(stage)
    return ({"reasoning_effort": profile["reasoning_effort"], "drop_params": False}
            if profile else {})


if monthly_profile.enabled():
    _monthly_stages = {"first": "r1", "second": "sol", "full_text": "luna"}
    configure_screening_profile(
        models={stage: monthly_profile.MODELS[role] for stage, role in _monthly_stages.items()},
        efforts={stage: monthly_profile.EFFORT[role] for stage, role in _monthly_stages.items()},
    )


def empty_stage_usage(stage: str) -> dict[str, Any]:
    usage = empty_usage(configured_screening_model(stage))
    parameters = screening_request_parameters(stage)
    if parameters:
        usage["request_parameters"] = parameters
    return usage


RECLASSIFICATION_ROLE_INSTRUCTIONS = """
When a context supplies reclassification_roles, those roles and its
classification_instruction are binding. Judge the source and every approved
target independently; never infer a direct parent/family exposure from an atomic
name alone. In particular, DHA/EPA-only wording can support the corresponding
atomic exposure but is not direct Fish oil or direct Omega-3 evidence. Accepted
atomic evidence reaches its parent only through the post-screen hierarchy roll-up.
"""
SCREENING_GATEWAY_PROFILES = {
    "first": {
        "connect_timeout": 10.0,
        "read_timeout": 90.0,
        "write_timeout": 30.0,
        "pool_timeout": 10.0,
        "max_completion_tokens": 4096,
    },
    "second": {
        "connect_timeout": 10.0,
        "read_timeout": 120.0,
        "write_timeout": 30.0,
        "pool_timeout": 10.0,
        "max_completion_tokens": 8192,
    },
    "full_text": {
        "connect_timeout": 10.0,
        "read_timeout": 180.0,
        "write_timeout": 30.0,
        "pool_timeout": 10.0,
        "max_completion_tokens": 8192,
    },
}
FIRST_SCREEN_DEFAULT_BATCH_SIZE = 10
SECOND_SCREEN_DEFAULT_BATCH_SIZE = 8
SCREENING_DEFERRED_RETRY_PASSES = 2
SCREENING_DEFERRED_RETRY_DELAY_SECONDS = 30.0
DISCOVERY_PROGRESS_SCHEMA_VERSION = 2
ESEARCH_PROTOCOL_VERSION = 5
ESEARCH_PAGE_SIZE = 5000
FIXED_SEARCH_PERIOD_ANCHOR_YEAR = 1900
FIXED_SEARCH_PERIOD_YEARS = 10
# PubMed ESearch exposes only the first 10,000 UIDs for one query. Large date
# ranges are split until every leaf query stays within that server-side limit.
PUBMED_ESEARCH_UID_LIMIT = 10000
EFETCH_PROGRESS_PROTOCOL_VERSION = 1
EFETCH_CHUNK_SCHEMA_VERSION = 1
PUBMED_EFETCH_BATCH_SIZE = 200
NCBI_KEYED_MIN_INTERVAL_SECONDS = 0.1
# Match Biopython's conservative public-endpoint spacing (the documented limit
# is three requests/second, but exactly 1/3 second can still produce 429s).
NCBI_PUBLIC_MIN_INTERVAL_SECONDS = 0.37
FIRST_SCREEN_EXCLUSION_CODES = {
    "S1-NO-ABSTRACT",
    "S1-NOT-DIRECT",
    "S1-REVIEW",
}
IMPORTANT_FULL_TEXT_FIELDS = (
    "effect_size",
    "effect_type",
    "ci_lower",
    "ci_upper",
    "p_value",
    "total_n",
    "cases",
    "comparison_type",
    "comparison_direction",
    "comparison_group",
    "reference_group",
    "adjusted_model",
    "design",
)

REVISION_SCOPE_FIELDS = (
    "alias_expanded_existing",
    "new_in_modified_synonyms",
)
RECLASSIFICATION_REVIEW_FIELDS = ("alias_narrowed_or_reclassified",)

# These edges keep the already-approved subtype behavior deterministic even
# before a shared hierarchy file is installed.  A repository-local hierarchy
# file may extend them, but conflicting parents are rejected.
DEFAULT_EXPOSURE_HIERARCHY_EDGES = (
    ("Vitamin K1", "Vitamin K"),
    ("Vitamin K2", "Vitamin K"),
    ("Vitamin K3", "Vitamin K"),
    ("Linoleic acid", "Omega-6 fatty acids"),
    ("Gamma-linolenic acid", "Omega-6 fatty acids"),
    ("Omega-3 fatty acids", "Polyunsaturated fat (PUFA)"),
    ("Omega-6 fatty acids", "Polyunsaturated fat (PUFA)"),
    ("Lion's mane mushroom", "Mushrooms"),
    ("Collagen type I", "Collagen"),
    ("Collagen type II", "Collagen"),
    ("Collagen type III", "Collagen"),
    ("Collagen type V", "Collagen"),
    ("Collagen type X", "Collagen"),
)


class NcbiRateLimiter:
    """Serialize NCBI request starts across worker threads."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        self._clock = clock or time.monotonic
        self._sleeper = sleeper or time.sleep
        self._lock = threading.Lock()
        self._last_request_started: float | None = None
        self._minimum_interval = NCBI_PUBLIC_MIN_INTERVAL_SECONDS

    @property
    def minimum_interval_seconds(self) -> float:
        return self._minimum_interval

    def configure(self, *, keyed: bool) -> None:
        """Select keyed 10/s or public 3/s spacing without resetting history."""
        with self._lock:
            self._minimum_interval = ncbi_resilience.request_interval(
                NCBI_KEYED_MIN_INTERVAL_SECONDS if keyed else NCBI_PUBLIC_MIN_INTERVAL_SECONDS,
                keyed=keyed,
            )

    def wait(self) -> float:
        """Wait for and reserve the next globally rate-limited request start."""
        with self._lock:
            ncbi_resilience.wait_for_cooldown()
            now = self._clock()
            if self._last_request_started is not None:
                target = self._last_request_started + self._minimum_interval
                delay = target - now
                while delay > 0:
                    self._sleeper(delay)
                    now = self._clock()
                    delay = target - now
            if ncbi_resilience.wait_for_cooldown():
                now = self._clock()
            self._last_request_started = now
            return now


NCBI_RATE_LIMITER = NcbiRateLimiter()
_ENTREZ_CONFIGURATION_LOCK = threading.RLock()
_ENTREZ_VALIDATED_KEY_DIGEST: str | None = None
_ENTREZ_REJECTED_KEY_DIGEST: str | None = None


def _ncbi_error_is_http_400(error: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attribute in ("code", "status", "status_code"):
            try:
                if int(getattr(current, attribute)) == 400:
                    return True
            except (AttributeError, TypeError, ValueError):
                pass
        if re.search(r"(?<!\d)400(?!\d)", str(current)):
            return True
        current = current.__cause__ or current.__context__
    return False


def reject_invalid_ncbi_api_key(
    error: BaseException,
    attempted_api_key: str | None,
) -> bool:
    """Latch an HTTP-400 key rejection and select the public endpoint once."""
    global _ENTREZ_REJECTED_KEY_DIGEST
    if ncbi_resilience.handle_throttle(error, attempted_api_key, Entrez):
        NCBI_RATE_LIMITER.configure(keyed=False)
        return True
    if not attempted_api_key or not _ncbi_error_is_http_400(error):
        return False
    digest = hashlib.sha256(attempted_api_key.encode("utf-8")).hexdigest()
    with _ENTREZ_CONFIGURATION_LOCK:
        first_rejection = _ENTREZ_REJECTED_KEY_DIGEST != digest
        _ENTREZ_REJECTED_KEY_DIGEST = digest
        current_key = str(Entrez.api_key or "")
        if current_key and hashlib.sha256(current_key.encode("utf-8")).hexdigest() == digest:
            Entrez.api_key = None
        NCBI_RATE_LIMITER.configure(keyed=False)
    if first_rejection:
        print(
            "WARNING: NCBI_API_KEY was rejected (HTTP 400; likely expired or invalid). "
            "Continuing through NCBI's public rate-limited endpoint.",
            flush=True,
        )
    return True

REVIEW_TITLE_PATTERN = re.compile(
    r"\b(?:systematic|scoping|narrative|umbrella|integrative)\s+review\b|"
    r"\bmeta[-\s]?analys(?:is|es)\b",
    re.IGNORECASE,
)

MENDELIAN_RANDOMIZATION_PATTERN = re.compile(
    r"\b(?:mendelian\s+randomi[sz](?:ation|ed)|genetically\s+predicted|"
    r"genetic\s+risk\s+score|instrumental\s+variables?|two[-\s]+sample\s+mr|"
    r"genome[-\s]+wide\s+association\s+stud(?:y|ies)|gwas)\b",
    re.IGNORECASE,
)
GENETIC_FOCUS_TITLE_PATTERN = re.compile(
    r"\b(?:gene[-\s]+(?:diet|nutrient|supplement|exposure)|"
    r"genetic[-\s]+nutrient|genotype[-\s]+exposure|genotype[-\s]+stratified|"
    r"stratified\s+by\s+genotype|single\s+nucleotide\s+polymorphism|"
    r"polymorphisms?|genotypes?|snp|family\s+history|familial\s+(?:risk|"
    r"aggregation|predisposition)|hereditary\s+(?:cancer|syndrome)|"
    r"familial\s+adenomatous\s+polyposis|lynch\s+syndrome|brca[12]?)\b|"
    r"\b(?:interaction|interactions)\b.*\b(?:gene|genotype|genetic|"
    r"polymorphism|variant|mutation|snp|allele)\b|"
    r"\b(?:gene|genotype|genetic|polymorphism|variant|mutation|snp|allele)\b"
    r".*\b(?:interaction|interactions)\b",
    re.IGNORECASE,
)

DIGESTIVE_ADENOMA_TITLE_PATTERN = re.compile(
    r"\b(?:adenomas?|adenomatous\s+(?:polyps?|lesions?)|cystadenomas?)\b",
    re.IGNORECASE,
)
DIGESTIVE_ORGAN_TITLE_PATTERN = re.compile(
    r"\b(?:esophag(?:us|eal)|oesophag(?:us|eal)|gastric|stomach|"
    r"gastroesophageal|duoden(?:um|al)|jejun(?:um|al)|ile(?:um|al)|"
    r"small\s+(?:intestine|intestinal|bowel)|ampull(?:a|ary)|colorectal|"
    r"colon(?:ic)?|rect(?:um|al)|hepatic|liver|intrahepatic|biliary|"
    r"bile\s+duct|gallbladder|pancrea(?:s|tic))\b",
    re.IGNORECASE,
)
MALIGNANT_TITLE_PATTERN = re.compile(
    r"\b(?:cancers?|\w*carcinomas?|malignan(?:t|cy|cies))\b",
    re.IGNORECASE,
)


def is_benign_digestive_adenoma_title(title: Any) -> bool:
    """Identify clearly adenoma-only digestive titles without overriding cancer."""
    value = str(title or "")
    return bool(
        DIGESTIVE_ADENOMA_TITLE_PATTERN.search(value)
        and DIGESTIVE_ORGAN_TITLE_PATTERN.search(value)
        and not MALIGNANT_TITLE_PATTERN.search(value)
    )

FIRST_SCREEN_SYSTEM = """You are the sensitive first screening layer for a systematic review of nutritional exposures and incident primary digestive system cancers. Return valid JSON only."""

FIRST_SCREEN_INSTRUCTIONS = """
For every supplied exposure-cancer context, decide whether the article's title,
abstract, or MeSH terms plausibly study the association between that exposure
and the incidence/risk/development of that cancer.

PASS when the requested exposure (or a direct nutritional synonym/biomarker)
and requested cancer are genuinely connected to a risk/incidence question. When
uncertain, PASS so the detailed second layer can decide. A null association is
relevant. A missing effect size, p-value, confidence interval, sample size, or
case count must NEVER by itself cause failure. Records without an abstract are
stopped deterministically as S1-NO-ABSTRACT before any model call and therefore
will not appear in the supplied articles.

FAIL with S1-REVIEW when the article itself is clearly a meta-analysis or a
systematic, scoping, narrative, umbrella, or other review rather than an original
study. Do not fail an original study merely because its abstract discusses a
prior review or meta-analysis.

FAIL with S1-NOT-DIRECT only when this is clearly a lexical false match, the
exposure is incidental, the requested primary digestive cancer is not studied,
or the article is clearly limited to treatment, survival, prognosis, recurrence,
or mechanism with no incident-cancer question. Animal status, composite
exposure, benign disease, and genetics belong to the second screen.

Return exactly:
{"results":[{"context_id":"...","decision":"PASS or FAIL","exclusion_code":"S1-REVIEW, S1-NOT-DIRECT, or null","reason":"one sentence"}]}
Return one result for every context_id and do not add prose.
"""

SECOND_SCREEN_SYSTEM = """You are the detailed second screening and abstract-extraction layer for a systematic review. Apply the supplied protocol exactly and return valid JSON only."""

SECOND_SCREEN_INSTRUCTIONS = """
Evaluate every supplied context for an original human study of the requested
nutritional exposure and incident requested cancer. Apply these exclusion codes:

S2-REVIEW: meta-analysis, systematic/scoping/narrative/umbrella review.
S2-NONPRIMARY: editorial, commentary, guideline, protocol, non-comparative case
report/series, correction without original results, or retracted publication.
S2-ANIMAL: exclusively animal, cell-line, organoid, xenograft, or preclinical.
S2-EXPOSURE-MISMATCH: requested nutritional exposure is absent, incidental,
another concept, or a medical treatment rather than the exposure.
S2-COMPOUND: target is inseparable from a dietary index, mixture, multi-nutrient
intervention, or combined exposure, with no target-specific estimate.
S2-CANCER-MISMATCH: requested primary digestive site or histologic subtype lacks
separable results, or the requested digestive organ contains only metastasis from
a primary cancer arising elsewhere.
S2-WRONG-OUTCOME: survival, mortality, recurrence, progression, treatment
response, prognosis, prevalence, or another endpoint without incident cancer.
S2-POSTDIAGNOSIS: exposure is measured/administered only after cancer diagnosis
or treatment. A case-control study using prediagnostic exposure remains eligible.
S2-BENIGN-ONLY: only a benign or precursor condition. This includes nonmalignant
adenomas or adenomatous polyps of the esophagus, stomach, duodenum/small bowel,
ampulla, colon/rectum, liver, bile duct, gallbladder, or pancreas; Barrett's
esophagus without esophageal cancer; cirrhosis without liver cancer; pancreatitis
without pancreatic cancer; or another nonmalignant endpoint. A title mentioning
an adenoma together with cancer, carcinoma, or another malignant outcome is not
deterministically excluded and must be evaluated for separable incident cancer.
S2-GENETIC-FOCUS: focus is Mendelian randomization, a genetically predicted
exposure, genetic-risk-score, instrumental-variable or GWAS-proxy analysis;
a particular gene, mutation, SNP, polymorphism, gene expression, genotype-
stratified result, or gene-exposure interaction; or family history, familial risk,
hereditary predisposition, or a hereditary cancer syndrome rather than a
population-wide direct nutritional-exposure effect. These analyses must be
EXCLUDE, including when they concern the requested exposure-cancer relationship.
A study that merely adjusts for family history remains eligible when it reports
a separable population-wide direct nutritional-exposure effect.
S2-DIAGNOSTIC-MECHANISTIC: diagnostic accuracy, tumor tissue, molecular mechanism,
imaging, or biomarker discrimination without evidence about developing cancer.
S2-NO-TARGET-ESTIMATE: target cancer incidence result cannot be separated.
S2-DUPLICATE: clearly a duplicate/overlapping report of the same analysis; use
only when the supplied metadata establishes this.

CRITICAL: Do not exclude an otherwise relevant study merely because the abstract
does not state an effect size, p-value, confidence interval, sample size, or case
count. Mark missing fields and apply the full-text gate below. A null association is relevant.
Mixed animal-human work is eligible when human results are separable. Multiple
cancers are eligible only when the requested primary site/subtype is separable.

Use the article's measurement for the specific estimate to distinguish dietary
intake from a human biospecimen assay. Record the applicable sex in stratum when
reported. Prefer the overall estimate for the target population, then its
highest versus lowest eligible exposure categories and most fully adjusted
model. Never select by effect magnitude, sign or significance.

For each INCLUDE context, extract only explicitly supported abstract data:
effect_size, effect_type (RR/IRR/OR/HR), ci_lower, ci_upper, p_value, total_n, cases,
comparison_type, comparison_direction (higher_vs_lower, lower_vs_higher, or
per_unit_increase), comparison_group, reference_group, unit, scale,
adjusted_model, subgroup, stratum, design, timing, continent,
exposure_measurement_type
(dietary_intake/human_biospecimen/unclear), needs_inversion, and concise supporting
text. For any p value, also return p_value_provenance with exact, two_sided,
same_estimate, same_model, and same_stratum booleans plus kind/test/supporting_text.
For any CI, return ci_provenance with level, two_sided, same_estimate, same_model,
same_stratum, method, kind, and supporting_text. Mark a provenance boolean true
only when the abstract explicitly establishes it; otherwise use false/null. A
trend/global/interaction/heterogeneity/one-sided/bounded p value is not the exact
target p value. Label profile-likelihood, bootstrap, exact, Bayesian/credible,
and other non-Wald interval methods explicitly. Use null when absent.
abstract_sufficient_for_meta is true only when a
usable target-context effect estimate and uncertainty (normally both CI bounds)
are available with enough comparison/design information to pool responsibly.
Set exposure_classification_ambiguous=true when the article is eligible but the
abstract cannot distinguish the requested exposure from a sibling, parent,
subtype, mixture, or similarly named exposure. Ambiguity is a full-text trigger,
not an exclusion reason.

Perform preliminary JBI appraisal using the appropriate current checklist:
cohort q1-q11, case_control q1-q10, cross_sectional q1-q8, or rct q1-q13. Answers
must be Yes, No, Unclear, or NA. Score Yes/complete-checklist-total*100; NA does
not shrink the denominator. Good >80%; Moderate
51-80%; Fair <51%. Do not infer unreported methods as Yes.
Always return q1-q13; mark questions beyond the selected checklist NA.

needs_full_text must be true for an INCLUDE context when any important field
needed for quantitative pooling remains missing after deterministic completion,
or the preliminary JBI grade is Fair. Missing sample size alone does not trigger
review for a usable ratio with uncertainty. PMCID availability
does not change eligibility; it only determines whether full text can be fetched.

Return exactly:
{"results":[{
 "context_id":"...","eligibility":"INCLUDE or EXCLUDE",
 "exclusion_code":"one approved code or null","reason":"one sentence",
 "is_mendelian_randomization":false,"abstract_sufficient_for_meta":false,
 "exposure_classification_ambiguous":false,
 "missing_quantitative_fields":["..."],"needs_full_text":false,
 "extraction":{"effect_size":null,"effect_type":null,"ci_lower":null,
 "ci_upper":null,"p_value":null,"total_n":null,"cases":null,
 "p_value_provenance":null,"ci_provenance":null,
 "comparison_type":null,"comparison_direction":null,"comparison_group":null,
 "reference_group":null,"unit":null,"scale":null,"adjusted_model":null,
 "subgroup":null,"stratum":null,"design":null,"timing":null,"continent":null,
 "exposure_measurement_type":"unclear","needs_inversion":false,
 "supporting_text":""},
 "jbi":{"checklist_type":"cohort/case_control/cross_sectional/rct",
 "answers":{"q1":"Unclear"},"score_percent":0,"grade":"Good/Moderate/Fair"}
}]}
Return one result for every context_id and do not add prose.
"""

FULL_TEXT_SYSTEM = """You are a systematic-review full-text extractor and JBI appraiser. Use only the supplied article text, apply the protocol exactly, and return valid JSON only."""

FULL_TEXT_INSTRUCTIONS = """
Re-evaluate each supplied exposure-cancer-incidence context using the complete PMC
article text. Missing abstract statistics were not an exclusion; now inspect text
and tables for context-specific quantitative results.
Resolve any abstract-stage exposure-classification ambiguity explicitly; do not
silently substitute a sibling, parent, subtype, or mixture for the requested
direct exposure.

The requested cancer must be a primary malignancy arising at the requested
digestive site and histologic subtype. A primary cancer from another organ that
metastasizes to the requested digestive organ, an inseparable multi-cancer result,
or a benign/precursor-only endpoint is not eligible. Genotype-stratified,
gene-exposure-interaction, family-history/hereditary-focus, Mendelian-
randomization, and other genetic-proxy analyses without a separable population-
wide direct exposure effect are EXCLUDE with S2-GENETIC-FOCUS.

Return one of:
- INCLUDE_META: an eligible original human incidence study with a usable effect
  estimate and uncertainty, and a full-text JBI grade of Moderate or Good.
- ELIGIBLE_NOT_POOLABLE: relevant, but quantitative data remain unusable or the
  full-text JBI grade remains Fair.
- EXCLUDE: full text establishes one of the approved S2 exclusion codes.

Use the same S2 exclusion codes and interpretations supplied in the second-screen
protocol. Use the actual measurement for the estimate and record the applicable
sex in stratum when reported. Prefer the overall estimate for the target
population, then its highest versus lowest eligible categories and most fully
adjusted model. Never rank by effect size or significance. Standardize to
higher versus lower exposure and flag needs_inversion when the published contrast
is lower versus higher. Never invent values.

Extract: effect_size, effect_type (RR/IRR/OR/HR), ci_lower, ci_upper, p_value, total_n,
cases, comparison_type, comparison_direction (higher_vs_lower,
lower_vs_higher, or per_unit_increase), comparison_group, reference_group,
unit, scale, adjusted_model, subgroup, stratum, design, timing, continent,
exposure_measurement_type, needs_inversion, and concise supporting_text. Supply
the same explicit
p_value_provenance and ci_provenance fields defined by the abstract protocol;
never infer exact/two-sided/same-estimate/model/stratum, 95% level, or a
Wald-compatible method when the full text does not establish it. Reperform JBI using cohort q1-q11,
case_control q1-q10, cross_sectional q1-q8, or rct q1-q13, with Yes/No/Unclear/NA.
Unreported information is Unclear, not Yes.

When the supplied context contains an R2 estimate_identity_digest, also return
reaffirms_r2_estimate as a JSON boolean and r2_estimate_identity_digest as that
exact supplied digest. Set reaffirms_r2_estimate=true only when the full-text
estimate has exactly the same effect value, comparison/reference, direction,
unit/scale, adjusted model, subgroup/stratum, and estimate-specific sample size.
If it is a different estimate, return a complete standalone estimate bundle and
set the boolean false. If no full-text estimate is found, return null quantitative
fields and false; the deterministic merger will preserve R2 without overlaying
partial R3 fields.

Return exactly:
{"results":[{"context_id":"...","status":"INCLUDE_META, ELIGIBLE_NOT_POOLABLE, or EXCLUDE","exclusion_code":null,"reason":"one sentence","reaffirms_r2_estimate":false,"r2_estimate_identity_digest":"exact supplied digest or null","extraction":{"effect_size":null,"effect_type":null,"ci_lower":null,"ci_upper":null,"p_value":null,"p_value_provenance":null,"ci_provenance":null,"total_n":null,"cases":null,"comparison_type":null,"comparison_direction":null,"comparison_group":null,"reference_group":null,"unit":null,"scale":null,"adjusted_model":null,"subgroup":null,"stratum":null,"design":null,"timing":null,"continent":null,"exposure_measurement_type":"unclear","needs_inversion":false,"supporting_text":""},"jbi":{"checklist_type":"cohort/case_control/cross_sectional/rct","answers":{"q1":"Unclear"}}}]}
Return one result for every context_id and do not add prose.
"""


def configured_screening_model(
    stage: str, environ: Mapping[str, str] | None = None
) -> str:
    """Return the configured model for one protocol stage."""
    if stage not in SCREENING_MODEL_CONFIG:
        raise ValueError(f"Unknown screening stage: {stage}")
    env_name, default_model = SCREENING_MODEL_CONFIG[stage]
    default_model = _SCREENING_PROFILE.get(stage, {}).get("model", default_model)
    environment = os.environ if environ is None else environ
    configured = str(environment.get(env_name) or default_model)
    if configured != default_model:
        raise RuntimeError(
            f"{env_name}={configured!r} violates the approved exact model "
            f"for {stage}: {default_model}"
        )
    return default_model


FIRST_SCREEN_INSTRUCTIONS += incidence_endpoint.PROMPT_RULE
SECOND_SCREEN_INSTRUCTIONS += (
    poolability_policy.PROMPT + dietary.PROMPT + incidence_endpoint.PROMPT_RULE
)
FULL_TEXT_INSTRUCTIONS += (
    poolability_policy.PROMPT + dietary.PROMPT + incidence_endpoint.PROMPT_RULE
)

def screening_gateway_profile(stage: str) -> dict[str, float | int]:
    """Return an isolated copy of the fail-fast transport profile for a stage."""
    if stage not in SCREENING_GATEWAY_PROFILES:
        raise ValueError(f"Unknown screening stage: {stage}")
    return dict(SCREENING_GATEWAY_PROFILES[stage])


def load_runtime_environment() -> None:
    """Load an optional shared secret file, then a repository-local override."""
    shared_env = str(os.getenv("METAGUT_ENV_FILE") or "").strip()
    if shared_env:
        shared_path = Path(shared_env).expanduser()
        if not shared_path.is_file():
            raise RuntimeError(f"METAGUT_ENV_FILE does not exist: {shared_path}")
        load_dotenv(shared_path, override=True)
    load_dotenv(REPO_ROOT / "mykey.env", override=True)


def configure_cornell(stage: str) -> tuple[OpenAI, str]:
    load_runtime_environment()
    api_key = (
        os.getenv("CORNELL_API_KEY")
        or os.getenv("Cornell_API_Key")
        or os.getenv("OPENAI_API_KEY")
    )
    base_url = (
        os.getenv("CORNELL_API_BASE_URL")
        or os.getenv("API_Base_URI")
        or os.getenv("OPENAI_BASE_URL")
    )
    if not api_key or not base_url:
        raise RuntimeError(
            "CORNELL_API_KEY/Cornell_API_Key and CORNELL_API_BASE_URL/API_Base_URI must be configured"
        )
    profile = screening_gateway_profile(stage)
    timeout = httpx.Timeout(
        connect=float(profile["connect_timeout"]),
        read=float(profile["read_timeout"]),
        write=float(profile["write_timeout"]),
        pool=float(profile["pool_timeout"]),
    )
    return (
        OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            # Retry in exactly one place.  The SDK default of two retries would
            # otherwise multiply the explicit attempts below.
            max_retries=0,
        ),
        configured_screening_model(stage),
    )


def screen_packet_is_reusable(packet: dict[str, Any], stage: str) -> bool:
    """Reject packets created by an older protocol or a different stage model."""
    usage = packet.get("usage") if isinstance(packet, dict) else None
    reusable = bool(
        packet
        and packet.get("protocol_version") == SCREENING_PROTOCOL_VERSION
        and isinstance(usage, dict)
        and usage.get("model") == configured_screening_model(stage)
        and isinstance(usage.get("by_exposure"), dict)
        and (
            not screening_request_parameters(stage)
            or usage.get("request_parameters") == screening_request_parameters(stage)
        )
    )
    if stage == "second":
        reusable = bool(
            reusable
            and packet.get("stage_protocol_version")
            == SECOND_SCREEN_STAGE_PROTOCOL_VERSION
            and packet.get("api_style") == SECOND_SCREEN_API_STYLE
            and packet.get("structured_output_version")
            == SECOND_SCREEN_STRUCTURED_OUTPUT_VERSION
            and packet.get("response_schema_digest")
            == second_screen_response_schema_digest()
        )
    return reusable


def artifact_sha256(path: Path) -> str:
    if not path.is_file():
        raise RuntimeError(f"Required screening artifact is missing: {path}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stage_input_digest(
    stage: str,
    model: str,
    inputs: Mapping[str, Any],
) -> str:
    payload = {
        "stage": stage,
        "model": model,
        "protocol_version": SCREENING_PROTOCOL_VERSION,
        "inputs": dict(inputs),
    }
    if screening_request_parameters(stage):
        payload["request_parameters"] = screening_request_parameters(stage)
    # Preserve the completed R1 digest byte-for-byte while making the new R2
    # generation impossible to confuse with legacy Chat Completions progress.
    if stage == "second":
        payload.update(
            {
                "stage_protocol_version": SECOND_SCREEN_STAGE_PROTOCOL_VERSION,
                "api_style": SECOND_SCREEN_API_STYLE,
                "structured_output_version": (
                    SECOND_SCREEN_STRUCTURED_OUTPUT_VERSION
                ),
                "response_schema_digest": second_screen_response_schema_digest(),
            }
        )
    return hashlib.sha256(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()


# Frozen pre-2026-12-21 prompt digests for validation of sealed reviews only.
# Keep their original missing-N decisions without modifying source receipts.
_REQUIRED_N_CONTRACTS = {
    "second": "f33850d12a23e947ac11f68a7cba7592aef3141a1898000140c4cc7fefa16092",
    "full_text": "e4fa050918428587a2ba0327558391722f07ca2a4c76eff2506f4f3ac3ca404d",
}


_P_REQUIRED_N_CONTRACTS = {
    "second": "d07667e065154dbc4cda4f4d62cec065229c2416df92e242b1f545ba9e8e9e1d",
    "full_text": "f43d1d3a3473cfe671fb0ef30c4020cf2167cc832078b62cb7ff24d956428574",
}


def prompt_contract_digest(stage: str) -> str:
    """Bind a screening generation to the exact instructions and policies."""
    prompts = {
        "first": (FIRST_SCREEN_SYSTEM, FIRST_SCREEN_INSTRUCTIONS),
        "second": (SECOND_SCREEN_SYSTEM, SECOND_SCREEN_INSTRUCTIONS),
        "full_text": (FULL_TEXT_SYSTEM, FULL_TEXT_INSTRUCTIONS),
    }
    if stage not in prompts:
        raise ValueError(f"Unknown screening stage: {stage}")
    system, instructions = prompts[stage]
    contract = {
        "semantic_contract_version": SEMANTIC_CONTRACT_VERSION,
        "stage": stage,
        "system": system,
        "instructions": instructions,
        "reclassification_instructions": RECLASSIFICATION_ROLE_INSTRUCTIONS,
        "exclusion_codes": sorted(
            FIRST_SCREEN_EXCLUSION_CODES
            if stage == "first"
            else globals().get("EXCLUSION_CODES", set())
        ),
        "poolable_effect_types": sorted(POOLABLE_RATIO_EFFECT_TYPES),
        "poolable_jbi_grades": sorted(POOLABLE_JBI_GRADES),
    }
    if screening_request_parameters(stage):
        contract["request_parameters"] = screening_request_parameters(stage)
    if stage == "second":
        contract.update(
            {
                "stage_protocol_version": SECOND_SCREEN_STAGE_PROTOCOL_VERSION,
                "api_style": SECOND_SCREEN_API_STYLE,
                "structured_output_version": (
                    SECOND_SCREEN_STRUCTURED_OUTPUT_VERSION
                ),
                "response_schema_digest": second_screen_response_schema_digest(),
            }
        )
    return digest_json(contract)


def candidate_context_map(candidates: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Reconstruct the immutable canonical metadata for every candidate context."""
    expected: dict[str, dict[str, Any]] = {}
    articles = candidates.get("articles")
    if not isinstance(articles, list):
        raise RuntimeError("Candidate packet lacks an articles array")
    for article in articles:
        if not isinstance(article, Mapping):
            raise RuntimeError("Candidate article must be an object")
        pmid = str(article.get("pmid") or "").strip()
        if not pmid:
            raise RuntimeError("Candidate article lacks PMID")
        contexts = article.get("candidate_contexts")
        if not isinstance(contexts, list):
            raise RuntimeError(f"Candidate {pmid} lacks candidate_contexts")
        for context in contexts:
            if not isinstance(context, Mapping):
                raise RuntimeError(f"Candidate {pmid} context must be an object")
            exposure = str(context.get("exposure") or "").strip()
            cancer = str(context.get("cancer") or "").strip()
            cid = context_id(pmid, exposure, cancer)
            if not exposure or not cancer or cid in expected:
                raise RuntimeError(f"Invalid or duplicate candidate context: {cid!r}")
            expected[cid] = {
                "context_id": cid,
                "pmid": pmid,
                "pmcid": str(article.get("pmcid") or ""),
                "published_date": article.get("published_date") or "Unknown",
                "title": article.get("title") or "",
                "authors": article.get("authors") or [],
                "journal": article.get("journal") or "",
                "pubmed_url": article.get("pubmed_url") or "",
                "exposure": exposure,
                "cancer": cancer,
                "outcome": "Incidence",
                "catalog_source": context.get("catalog_source") or "current",
                "direct_search_context": True,
                "reclassification_roles": context.get("reclassification_roles") or [],
                "approved_target_for_sources": context.get("approved_target_for_sources") or [],
                "classification_instruction": context.get("classification_instruction") or "",
                "has_abstract": bool(str(article.get("abstract") or "").strip()),
            }
    return expected


def _require_exact_metadata(
    item: Mapping[str, Any],
    expected: Mapping[str, Any],
    fields: Iterable[str],
    *,
    stage: str,
) -> None:
    for field in fields:
        if item.get(field) != expected.get(field):
            raise RuntimeError(
                f"{stage} result {expected.get('context_id')} changed candidate "
                f"metadata field {field!r}"
            )


def _validate_reason(item: Mapping[str, Any], stage: str) -> None:
    if not one_line(item.get("reason")):
        raise RuntimeError(
            f"{stage} result {item.get('context_id')} lacks a reason"
        )


def _validate_first_result(
    item: Mapping[str, Any], expected: Mapping[str, Any]
) -> None:
    _require_exact_metadata(
        item,
        expected,
        (
            "context_id",
            "exposure",
            "cancer",
            "outcome",
            "catalog_source",
            "direct_search_context",
            "reclassification_roles",
            "approved_target_for_sources",
            "classification_instruction",
        ),
        stage="first",
    )
    _validate_reason(item, "first")
    decision = item.get("decision")
    if decision not in {"PASS", "FAIL"}:
        raise RuntimeError(f"Invalid first-screen decision for {item.get('context_id')}")
    code = item.get("exclusion_code")
    if decision == "PASS" and code is not None:
        raise RuntimeError("First-screen PASS cannot have an exclusion code")
    if decision == "FAIL" and code not in FIRST_SCREEN_EXCLUSION_CODES:
        raise RuntimeError("First-screen FAIL has an invalid exclusion code")
    if not expected.get("has_abstract") and (
        decision != "FAIL" or code != "S1-NO-ABSTRACT"
    ):
        raise RuntimeError("Candidate without an abstract must be S1-NO-ABSTRACT")


def _canonicalize_include_extraction(item: dict[str, Any], stage: str) -> None:
    extraction = item.get("extraction")
    if not isinstance(extraction, Mapping):
        raise RuntimeError(f"{stage} INCLUDE result lacks an extraction object")
    try:
        normalized = (normalize_effective_extraction(extraction) if extraction.get("poolability_policy_version") else normalize_and_apply_inversion(extraction))
    except ValueError as exc:
        raise RuntimeError(
            f"{stage} extraction is invalid for {item.get('context_id')}: {exc}"
        ) from exc
    if normalized != extraction:
        raise RuntimeError(
            f"{stage} extraction for {item.get('context_id')} is not canonical"
        )
    if extraction.get("estimate_identity_digest") != estimate_identity_digest(
        extraction
    ) or extraction.get("estimate_bundle_digest") != estimate_bundle_digest(
        extraction
    ):
        raise RuntimeError(
            f"{stage} extraction digest is invalid for {item.get('context_id')}"
        )
    if not validate_wald_derivation_binding(extraction):
        raise RuntimeError(
            f"{stage} Wald provenance is invalid for {item.get('context_id')}"
        )


def _validate_second_result(
    item: Mapping[str, Any],
    expected: Mapping[str, Any],
    first_item: Mapping[str, Any],
    *, use_legacy_policy: bool | None = None, sealed_required_n: bool = False, sealed_p_required_n: bool = False,
) -> None:
    if use_legacy_policy is True:
        from scripts import monthly_evidence_update_pre_policy_20260905 as legacy
        return legacy._validate_second_result(item, expected, first_item)
    _require_exact_metadata(
        item,
        expected,
        (
            "context_id",
            "pmid",
            "pmcid",
            "published_date",
            "title",
            "authors",
            "journal",
            "pubmed_url",
            "exposure",
            "cancer",
            "outcome",
            "catalog_source",
            "direct_search_context",
            "reclassification_roles",
            "approved_target_for_sources",
            "classification_instruction",
        ),
        stage="second",
    )
    if item.get("first_screen_reason") != first_item.get("reason"):
        raise RuntimeError("Second-screen result changed its R1 reason binding")
    _validate_reason(item, "second")
    eligibility = item.get("eligibility")
    if eligibility not in {"INCLUDE", "EXCLUDE"}:
        raise RuntimeError("Second-screen eligibility is invalid")
    if type(item.get("is_mendelian_randomization")) is not bool:
        raise RuntimeError("Second-screen MR flag must be a JSON boolean")
    if eligibility == "EXCLUDE":
        if item.get("exclusion_code") not in EXCLUSION_CODES:
            raise RuntimeError("Second-screen exclusion code is invalid")
        if item.get("extraction") is not None or item.get("jbi") is not None:
            raise RuntimeError("Second-screen EXCLUDE must have null extraction/JBI")
        return
    if item.get("exclusion_code") is not None:
        raise RuntimeError("Second-screen INCLUDE cannot have an exclusion code")
    for field in (
        "abstract_sufficient_for_meta",
        "abstract_sufficient_before_wald",
        "exposure_classification_ambiguous",
        "wald_confidence_interval_added_after_second_screen",
        "wald_p_value_added_after_second_screen",
        "needs_full_text",
    ):
        if type(item.get(field)) is not bool:
            raise RuntimeError(f"Second-screen {field} must be a JSON boolean")
    mutable = dict(item)
    _canonicalize_include_extraction(mutable, "second")
    if item.get("jbi") != normalise_jbi(item.get("jbi")):
        raise RuntimeError("Second-screen JBI is not canonical")
    # A current-policy discarded quantitative bundle intentionally has no
    # policy marker. Packet callers select the replay contract from its seal;
    # retain the old heuristic only for direct compatibility callers.
    if use_legacy_policy is None and not (item.get("extraction") or {}).get("poolability_policy_version"):
        from scripts import monthly_evidence_update_pre_policy_20260905 as legacy
        return legacy._validate_second_result(item, expected, first_item)
    missing = important_missing_fields(item.get("extraction"), sealed_required_n=sealed_required_n, sealed_p_required_n=sealed_p_required_n)
    if item.get("missing_quantitative_fields") != missing:
        raise RuntimeError("Second-screen missing-field list is stale")
    expected_gate = bool(missing or item["jbi"].get("grade") == "Fair")
    if item.get("needs_full_text") is not expected_gate:
        raise RuntimeError("Second-screen full-text gate is stale")


def _stage_results(packet: Mapping[str, Any], *, progress: bool) -> list[dict[str, Any]]:
    if progress:
        mapping = packet.get("results_by_context")
        if not isinstance(mapping, Mapping):
            raise RuntimeError("Progress packet lacks results_by_context")
        if any(str(key) != str(value.get("context_id") or "") for key, value in mapping.items() if isinstance(value, Mapping)):
            raise RuntimeError("Progress result map key/context mismatch")
        results = list(mapping.values())
    else:
        results = packet.get("results")
        if not isinstance(results, list):
            raise RuntimeError("Completed packet lacks a results array")
    if any(not isinstance(item, dict) for item in results):
        raise RuntimeError("Screen results must be objects")
    return list(results)


def seal_stage_packet(
    packet: dict[str, Any],
    *,
    stage: str,
    results: list[dict[str, Any]],
    expected_context_ids: Iterable[str],
    progress: bool = False,
) -> dict[str, Any]:
    """Attach deterministic semantic, set, usage, and per-result lineage."""
    expected = {str(value) for value in expected_context_ids}
    actual = {str(item.get("context_id") or "") for item in results}
    if len(actual) != len(results) or not actual.issubset(expected):
        raise RuntimeError(f"Cannot seal invalid {stage} context set")
    if not progress and actual != expected:
        raise RuntimeError(f"Cannot seal incomplete {stage} packet")
    model = configured_screening_model(stage)
    input_digest = str(packet.get("input_digest") or "")
    packet["schema_version"] = SCREENING_PACKET_SCHEMA_VERSION
    packet["semantic_contract_version"] = SEMANTIC_CONTRACT_VERSION
    packet["prompt_contract_digest"] = prompt_contract_digest(stage)
    if stage == "second":
        packet.update(
            {
                "stage_protocol_version": SECOND_SCREEN_STAGE_PROTOCOL_VERSION,
                "api_style": SECOND_SCREEN_API_STYLE,
                "structured_output_version": (
                    SECOND_SCREEN_STRUCTURED_OUTPUT_VERSION
                ),
                "response_schema_digest": second_screen_response_schema_digest(),
            }
        )
    packet["expected_context_ids_digest"] = digest_strings(expected)
    packet["completed_context_ids_digest"] = digest_strings(actual)
    packet["results_digest"] = digest_json(sorted(results, key=lambda row: row["context_id"]))
    packet["usage_digest"] = digest_json(packet.get("usage"))
    packet["result_units"] = result_units(
        results,
        stage=stage,
        model=model,
        input_digest=input_digest,
    )
    unsigned = {key: value for key, value in packet.items() if key != "packet_digest"}
    packet["packet_digest"] = digest_json(unsigned)
    return packet


def validate_usage_semantics(usage: Any, model: str) -> None:
    if not isinstance(usage, dict) or usage.get("model") != model:
        raise RuntimeError("Screening usage has the wrong model")
    ledger = usage.get("call_ledger")
    if not isinstance(ledger, list):
        raise RuntimeError("Screening usage lacks a call ledger")
    if int(usage.get("calls") or 0) != len(ledger):
        raise RuntimeError("Screening usage call count does not match its ledger")
    for index, entry in enumerate(ledger, start=1):
        if not isinstance(entry, dict) or entry.get("call") != index:
            raise RuntimeError("Screening usage ledger sequence is invalid")
        if entry.get("model") != model or not str(entry.get("exposure") or "").strip():
            raise RuntimeError("Screening usage ledger model/exposure is invalid")
        numeric_fields = (
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
            "reasoning_tokens",
        )
        values: dict[str, int] = {}
        for field in numeric_fields:
            value = entry.get(field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise RuntimeError(f"Screening usage {field} is invalid")
            values[field] = value
        if values["cached_input_tokens"] > values["input_tokens"]:
            raise RuntimeError("Cached input tokens exceed total input tokens")
        writes = entry.get("cache_write_tokens", 0)
        long_writes = entry.get("cache_write_12h_tokens", 0)
        if (type(writes) is not int or type(long_writes) is not int
                or not 0 <= long_writes <= writes <= values["input_tokens"] - values["cached_input_tokens"]):
            raise RuntimeError("Screening usage cache-write token counts are invalid")
        expected_cost = calculated_cost_usd(
            model,
            values["input_tokens"],
            values["output_tokens"],
            values["cached_input_tokens"],
            writes,
            long_writes,
        )
        if not math.isclose(
            float(entry.get("calculated_cost_usd") or 0),
            expected_cost,
            rel_tol=0.0,
            abs_tol=5e-10,
        ):
            raise RuntimeError("Screening usage calculated cost is invalid")
        for field in ("gateway_reported_cost_usd", "effective_cost_usd"):
            value = entry.get(field)
            if value is not None and (
                isinstance(value, bool)
                or not math.isfinite(float(value))
                or float(value) < 0
            ):
                raise RuntimeError(f"Screening usage {field} is invalid")
    try:
        reconciled = reconcile_usage_from_ledger(usage)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"Screening usage ledger is invalid: {exc}") from exc
    if reconciled != usage:
        raise RuntimeError("Screening usage aggregates do not match the call ledger")


def _validate_packet_seal(
    packet: Mapping[str, Any],
    *,
    stage: str,
    results: list[dict[str, Any]],
    expected_context_ids: set[str],
    progress: bool,
) -> None:
    if stage != "first" and packet.get("prompt_contract_digest") != prompt_contract_digest(stage):
        from scripts import monthly_evidence_update_pre_policy_20260905 as legacy
        # Validate the frozen source seals; a new extraction policy cannot erase
        # accepted machine receipts or completed first/second rounds.
        if packet.get("prompt_contract_digest") == legacy.prompt_contract_digest(stage):
            return legacy._validate_packet_seal(packet, stage=stage, results=results, expected_context_ids=expected_context_ids, progress=progress)
    if packet.get("schema_version") != SCREENING_PACKET_SCHEMA_VERSION:
        raise RuntimeError(f"{stage} packet schema is stale")
    if packet.get("semantic_contract_version") != SEMANTIC_CONTRACT_VERSION:
        raise RuntimeError(f"{stage} packet semantic contract is stale")
    if packet.get("prompt_contract_digest") != prompt_contract_digest(stage) and not (
        stage in _REQUIRED_N_CONTRACTS
        and packet.get("prompt_contract_digest") in (_REQUIRED_N_CONTRACTS[stage], _P_REQUIRED_N_CONTRACTS[stage])
    ):
        raise RuntimeError(f"{stage} prompt contract is stale")
    if stage == "second" and (
        packet.get("stage_protocol_version")
        != SECOND_SCREEN_STAGE_PROTOCOL_VERSION
        or packet.get("api_style") != SECOND_SCREEN_API_STYLE
        or packet.get("structured_output_version")
        != SECOND_SCREEN_STRUCTURED_OUTPUT_VERSION
        or packet.get("response_schema_digest")
        != second_screen_response_schema_digest()
    ):
        raise RuntimeError("second packet Responses/Structured Outputs lineage is stale")
    model = configured_screening_model(stage)
    if packet.get("model") != model:
        raise RuntimeError(f"{stage} packet top-level model is invalid")
    validate_usage_semantics(packet.get("usage"), model)
    actual = [str(item.get("context_id") or "") for item in results]
    if len(actual) != len(set(actual)):
        raise RuntimeError(f"{stage} packet has duplicate contexts")
    actual_set = set(actual)
    if not actual_set.issubset(expected_context_ids) or (
        not progress and actual_set != expected_context_ids
    ):
        raise RuntimeError(f"{stage} packet has the wrong exact context set")
    if packet.get("expected_context_ids_digest") != digest_strings(expected_context_ids):
        raise RuntimeError(f"{stage} expected-context digest is invalid")
    if packet.get("completed_context_ids_digest") != digest_strings(actual_set):
        raise RuntimeError(f"{stage} completed-context digest is invalid")
    sorted_results = sorted(results, key=lambda row: row["context_id"])
    if packet.get("results_digest") != digest_json(sorted_results):
        raise RuntimeError(f"{stage} result digest is invalid")
    if packet.get("usage_digest") != digest_json(packet.get("usage")):
        raise RuntimeError(f"{stage} usage digest is invalid")
    validate_result_units(
        results,
        packet.get("result_units"),
        stage=stage,
        model=model,
        input_digest=str(packet.get("input_digest") or ""),
    )
    unsigned = {key: value for key, value in packet.items() if key != "packet_digest"}
    if packet.get("packet_digest") != digest_json(unsigned):
        raise RuntimeError(f"{stage} packet digest is invalid")
    if not progress:
        if stage == "first":
            if packet.get("source_contexts") != len(expected_context_ids):
                raise RuntimeError("First-screen source-context count is invalid")
            if packet.get("pass") != sum(
                item.get("decision") == "PASS" for item in results
            ) or packet.get("fail") != sum(
                item.get("decision") == "FAIL" for item in results
            ):
                raise RuntimeError("First-screen disposition counts are invalid")
        elif stage == "second":
            if packet.get("source_first_screen_pass") != len(expected_context_ids):
                raise RuntimeError("Second-screen source count is invalid")
            if packet.get("include") != sum(
                item.get("eligibility") == "INCLUDE" for item in results
            ) or packet.get("exclude") != sum(
                item.get("eligibility") == "EXCLUDE" for item in results
            ):
                raise RuntimeError("Second-screen disposition counts are invalid")
            if packet.get("needs_full_text") != sum(
                item.get("needs_full_text") is True for item in results
            ) or packet.get("pmcid_full_text_candidates") != sum(
                item.get("needs_full_text") is True and bool(item.get("pmcid"))
                for item in results
            ):
                raise RuntimeError("Second-screen gate counts are invalid")
        elif stage == "full_text":
            if packet.get("contexts") != len(expected_context_ids):
                raise RuntimeError("Full-text context count is invalid")
            expected_status = Counter(
                item.get("full_text_status") for item in results
            )
            if packet.get("status_counts", {}) != dict(expected_status):
                raise RuntimeError("Full-text status counts are invalid")


def validate_first_screen_packet(
    candidates: Mapping[str, Any],
    packet: Mapping[str, Any],
    *,
    progress: bool = False,
    allow_legacy_active_r1: bool = False,
) -> dict[str, dict[str, Any]]:
    if not screen_packet_is_reusable(dict(packet), "first"):
        raise RuntimeError("First-screen packet has invalid protocol/model usage")
    validate_usage_semantics(
        packet.get("usage"), configured_screening_model("first")
    )
    expected = candidate_context_map(candidates)
    results = _stage_results(packet, progress=progress)
    by_context: dict[str, dict[str, Any]] = {}
    for item in results:
        cid = str(item.get("context_id") or "")
        if cid in by_context or cid not in expected:
            raise RuntimeError("First-screen packet has duplicate/unknown contexts")
        _validate_first_result(item, expected[cid])
        by_context[cid] = item
    if progress:
        if not set(by_context).issubset(expected):
            raise RuntimeError("First-screen progress has unknown contexts")
    elif set(by_context) != set(expected):
        raise RuntimeError("First-screen packet does not cover the exact candidate set")
    if not progress and packet.get("source_candidates") != len(
        candidates.get("articles", [])
    ):
        raise RuntimeError("First-screen source-candidate count is invalid")
    if packet.get("semantic_contract_version") == SEMANTIC_CONTRACT_VERSION:
        _validate_packet_seal(
            packet,
            stage="first",
            results=results,
            expected_context_ids=set(expected),
            progress=progress,
        )
    elif not allow_legacy_active_r1:
        raise RuntimeError("Unsealed legacy first-screen packet cannot be reused")
    # The sole compatibility bridge for the already-running production R1 is
    # semantic validation of its exact packet; no legacy downstream packet is
    # accepted and the R1 bytes are never rewritten here.
    return by_context


def validate_second_screen_packet(
    candidates: Mapping[str, Any],
    first_packet: Mapping[str, Any],
    packet: Mapping[str, Any],
    *,
    progress: bool = False,
) -> dict[str, dict[str, Any]]:
    if not screen_packet_is_reusable(dict(packet), "second"):
        raise RuntimeError("Second-screen packet has invalid protocol/model usage")
    candidate_map = candidate_context_map(candidates)
    first_by_context = validate_first_screen_packet(
        candidates,
        first_packet,
        allow_legacy_active_r1=True,
    )
    expected_ids = {
        cid for cid, item in first_by_context.items() if item.get("decision") == "PASS"
    }
    results = _stage_results(packet, progress=progress)
    from scripts import monthly_evidence_update_pre_policy_20260905 as legacy
    contract = packet.get("prompt_contract_digest")
    if contract in (prompt_contract_digest("second"), _REQUIRED_N_CONTRACTS["second"], _P_REQUIRED_N_CONTRACTS["second"]):
        use_legacy_policy = False
    elif contract == legacy.prompt_contract_digest("second"):
        use_legacy_policy = True
    else:
        raise RuntimeError("Second-screen packet has an unknown sealed prompt contract")
    by_context: dict[str, dict[str, Any]] = {}
    for item in results:
        cid = str(item.get("context_id") or "")
        if cid in by_context or cid not in expected_ids:
            raise RuntimeError("Second-screen packet has duplicate/unknown contexts")
        _validate_second_result(
            item, candidate_map[cid], first_by_context[cid], use_legacy_policy=use_legacy_policy,
            sealed_required_n=contract == _REQUIRED_N_CONTRACTS["second"],
            sealed_p_required_n=contract == _P_REQUIRED_N_CONTRACTS["second"],
        )
        by_context[cid] = item
    _validate_packet_seal(
        packet,
        stage="second",
        results=results,
        expected_context_ids=expected_ids,
        progress=progress,
    )
    return by_context


def validate_abstract_screen_lineage(output_dir: Path) -> dict[str, Any]:
    """Bind Sol input to the exact candidates and Luna-R1 artifacts."""
    candidates_path = output_dir / "candidates.json"
    first_path = output_dir / "first_screen.json"
    second_path = output_dir / "second_screen.json"
    candidates_sha256 = artifact_sha256(candidates_path)
    candidates_packet = load_json(candidates_path, {})
    first_sha256 = artifact_sha256(first_path)
    first_packet = load_json(first_path, {})
    expected_first_input = stage_input_digest(
        "first",
        configured_screening_model("first"),
        {"candidates_sha256": candidates_sha256},
    )
    if (
        not screen_packet_is_reusable(first_packet, "first")
        or first_packet.get("input_digest") != expected_first_input
        or first_packet.get("source_candidates_sha256") != candidates_sha256
    ):
        raise RuntimeError(
            "First-screen packet has stale lineage or is not bound to the "
            "current candidates artifact"
        )
    validate_first_screen_packet(
        candidates_packet,
        first_packet,
        allow_legacy_active_r1=True,
    )

    second_sha256 = artifact_sha256(second_path)
    second_packet = load_json(second_path, {})
    expected_second_input = stage_input_digest(
        "second",
        configured_screening_model("second"),
        {
            "candidates_sha256": candidates_sha256,
            "first_screen_sha256": first_sha256,
        },
    )
    if (
        not screen_packet_is_reusable(second_packet, "second")
        or second_packet.get("input_digest") != expected_second_input
        or second_packet.get("source_candidates_sha256") != candidates_sha256
        or second_packet.get("source_first_screen_sha256") != first_sha256
    ):
        raise RuntimeError(
            "Second-screen packet has stale lineage or is not bound to the "
            "current candidates and first-screen artifacts"
        )
    validate_second_screen_packet(candidates_packet, first_packet, second_packet)
    return {
        "candidates_sha256": candidates_sha256,
        "first_screen_sha256": first_sha256,
        "second_screen_sha256": second_sha256,
        "first_packet": first_packet,
        "second_packet": second_packet,
        "candidates_packet": candidates_packet,
    }


def full_text_source_manifest(
    full_text_dir: Path,
    pmcids: Iterable[str] | Mapping[str, str],
    expected_pmids: Mapping[str, str] | None = None,
    expected_identities: Mapping[str, Mapping[str, str]] | None = None,
) -> tuple[dict[str, str], dict[str, dict[str, Any]]] | None:
    """Load only receipt-bound, identity-matched complete official PMC sources."""
    if isinstance(pmcids, Mapping):
        requirements = {
            str(pmcid).upper(): str(pmid)
            for pmcid, pmid in pmcids.items()
            if str(pmcid) and str(pmid)
        }
    else:
        normalized_pmcids = {
            str(value).upper() for value in pmcids if str(value)
        }
        if not normalized_pmcids:
            requirements = {}
        elif expected_pmids is None:
            # A PMCID alone cannot prove that the article is the expected PMID.
            return None
        else:
            requirements = {
                pmcid: str(expected_pmids.get(pmcid) or "")
                for pmcid in normalized_pmcids
            }
            if any(not pmid for pmid in requirements.values()):
                return None
    texts: dict[str, str] = {}
    manifest: dict[str, dict[str, Any]] = {}
    for pmcid, pmid in sorted(requirements.items()):
        policy_receipt = pdf_only_policy.load_pdf_only_source(
            full_text_dir, pmcid=pmcid, pmid=pmid,
            identity=(expected_identities or {}).get(pmcid),
        )
        if policy_receipt is not None:
            texts[pmcid] = ''
            manifest[pmcid] = policy_receipt
            continue
        xml_path = full_text_dir / f"{pmcid}.xml"
        html_path = full_text_dir / f"{pmcid}.html"
        pdf_path = full_text_dir / f"{pmcid}.pdf"
        pdf_link_path = full_text_dir / f"{pmcid}.source.html"
        text_path = full_text_dir / f"{pmcid}.txt"
        receipt_path = full_text_dir / f"{pmcid}.receipt.json"
        if not (text_path.is_file() and receipt_path.is_file()):
            return None
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if receipt.get("source_format") == "pmc_pdf":
                identity = (
                    expected_identities.get(pmcid)
                    if expected_identities is not None
                    else None
                )
                if (
                    not isinstance(identity, Mapping)
                    or not pdf_path.is_file()
                    or not pdf_link_path.is_file()
                ):
                    return None
                text, verified = validate_pmc_pdf_receipt(
                    pdf_link_path.read_bytes(),
                    pdf_path.read_bytes(),
                    text_path.read_bytes(),
                    receipt,
                    expected_pmcid=pmcid,
                    expected_pmid=pmid,
                    expected_title=str(identity.get("title") or ""),
                    expected_doi=str(identity.get("doi") or ""),
                )
            elif receipt.get("source_format") == "pmc_html":
                if not html_path.is_file():
                    return None
                text, verified = validate_pmc_html_receipt(
                    html_path.read_bytes(),
                    text_path.read_bytes(),
                    receipt,
                    expected_pmcid=pmcid,
                    expected_pmid=pmid,
                    minimum_characters=PMC_MINIMUM_TEXT_CHARACTERS,
                )
            else:
                if not xml_path.is_file():
                    return None
                text, verified = validate_pmc_receipt(
                    xml_path.read_bytes(),
                    text_path.read_bytes(),
                    receipt,
                    expected_pmcid=pmcid,
                    expected_pmid=pmid,
                    minimum_characters=PMC_MINIMUM_TEXT_CHARACTERS,
                )
        except (
            OSError,
            UnicodeError,
            json.JSONDecodeError,
            ValueError,
            PmcPdfContractError,
        ) as exc:
            raise RuntimeError(
                f"Invalid complete-source PMC cache for {pmcid}/{pmid}: {exc}"
            ) from exc
        texts[pmcid] = text
        manifest[pmcid] = {**verified, "status": "full_text"}
    return texts, manifest


def normalize_effective_extraction(extraction: Any, context=None) -> dict[str, Any]:
    """Complete an effective copy without changing the sealed source bundle."""
    from scripts.p_value_guard import attach_context
    raw = dict(extraction or {})
    attach_context(raw, context)
    if raw.get("inversion_applied") is True:
        # Validate the recorded inversion before completing any new uncertainty.
        if not raw.get("poolability_policy_version"):
            normalize_and_apply_inversion(raw)
        values = poolability_policy.normalize(raw)
    else:
        values = poolability_policy.normalize(raw)
        p = poolability_policy.number(values.get("p_value"))
        if p is None or not 0 < p <= 1:
            if values.get("p_value") is not None:
                values["reported_p_value_not_used"] = values["p_value"]
            values["p_value"] = None
            values = poolability_policy.normalize(values)
        values = normalize_and_apply_inversion(values)
    values["estimate_identity_digest"] = estimate_identity_digest(values)
    values["estimate_bundle_digest"] = estimate_bundle_digest(values)
    return values


def important_missing_fields(extraction: Any, *, sealed_required_n: bool = False, sealed_p_required_n: bool = False) -> list[str]:
    """Require a coherent ratio and valid uncertainty."""
    try:
        values = normalize_effective_extraction(extraction)
    except (ValueError, OverflowError):
        return ["invalid_quantitative_bundle"]
    return poolability_policy.issues(values, sealed_required_n=sealed_required_n, sealed_p_required_n=sealed_p_required_n)


def requires_full_text(
    eligibility: str,
    extraction: Any,
    jbi: Any,
    abstract_sufficient_for_meta: bool,
    exposure_classification_ambiguous: bool = False,
) -> bool:
    """Apply the exact post-Sol, post-Wald deterministic full-text trigger.

    ``abstract_sufficient_for_meta`` remains in the signature for checkpoint
    compatibility, but a model's generic sufficiency opinion must not broaden
    the deterministic gate after the quantitative fields have been validated.
    """
    if eligibility != "INCLUDE":
        return False
    grade = str((jbi or {}).get("grade") or "") if isinstance(jbi, dict) else ""
    return bool(
        important_missing_fields(extraction)
        or grade == "Fair"
    )


def json_from_model_text(text: str) -> dict[str, Any]:
    value = str(text or "").strip()
    if value.startswith("```"):
        value = re.sub(r"^```(?:json)?\s*", "", value, flags=re.IGNORECASE)
        value = re.sub(r"\s*```$", "", value)
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        start = value.find("{")
        end = value.rfind("}")
        if start >= 0 and end > start:
            return json.loads(value[start : end + 1])
        raise


def _nullable_schema(*types: str) -> dict[str, Any]:
    return {"type": [*types, "null"]}


def _second_screen_provenance_schema(kind: str) -> dict[str, Any]:
    common = {
        "two_sided": _nullable_schema("boolean"),
        "same_estimate": _nullable_schema("boolean"),
        "same_model": _nullable_schema("boolean"),
        "same_stratum": _nullable_schema("boolean"),
        "kind": _nullable_schema("string"),
        "supporting_text": _nullable_schema("string"),
    }
    if kind == "p_value":
        properties = {
            "exact": _nullable_schema("boolean"),
            **common,
            "test": _nullable_schema("string"),
        }
    elif kind == "ci":
        properties = {
            "level": _nullable_schema("number", "string"),
            **common,
            "method": _nullable_schema("string"),
        }
    else:  # pragma: no cover - internal programming invariant
        raise ValueError(f"Unknown provenance schema: {kind}")
    return {
        "type": ["object", "null"],
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _second_screen_extraction_schema() -> dict[str, Any]:
    properties = {
        "effect_size": _nullable_schema("number"),
        "effect_type": _nullable_schema("string"),
        "ci_lower": _nullable_schema("number"),
        "ci_upper": _nullable_schema("number"),
        "p_value": _nullable_schema("number", "string"),
        "total_n": _nullable_schema("number"),
        "cases": _nullable_schema("number"),
        "p_value_provenance": _second_screen_provenance_schema("p_value"),
        "ci_provenance": _second_screen_provenance_schema("ci"),
        "comparison_type": _nullable_schema("string"),
        "comparison_direction": {
            "type": ["string", "null"],
            "enum": [
                "higher_vs_lower",
                "lower_vs_higher",
                "per_unit_increase",
                None,
            ],
        },
        "comparison_group": _nullable_schema("string"),
        "reference_group": _nullable_schema("string"),
        "unit": _nullable_schema("string"),
        "scale": _nullable_schema("string"),
        "adjusted_model": _nullable_schema("string"),
        "subgroup": _nullable_schema("string"),
        "stratum": _nullable_schema("string"),
        "design": _nullable_schema("string"),
        "timing": _nullable_schema("string"),
        "continent": _nullable_schema("string"),
        "exposure_measurement_type": {
            "type": "string",
            "enum": ["dietary_intake", "human_biospecimen", "unclear"],
        },
        "needs_inversion": {"type": "boolean"},
        "supporting_text": {"type": "string"},
    }
    return {
        "type": ["object", "null"],
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _second_screen_jbi_schema() -> dict[str, Any]:
    answers = {
        f"q{index}": {
            "type": "string",
            "enum": ["Yes", "No", "Unclear", "NA"],
        }
        for index in range(1, 14)
    }
    properties = {
        "checklist_type": {
            "type": "string",
            "enum": ["cohort", "case_control", "cross_sectional", "rct"],
        },
        "answers": {
            "type": "object",
            "properties": answers,
            "required": list(answers),
            "additionalProperties": False,
        },
        "score_percent": {"type": "number"},
        "grade": {
            "type": "string",
            "enum": ["Good", "Moderate", "Fair"],
        },
    }
    return {
        "type": ["object", "null"],
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def second_screen_response_schema() -> dict[str, Any]:
    """Return the exact strict Structured Outputs contract for Sol R2."""
    item_properties = {
        "context_id": {"type": "string"},
        "eligibility": {"type": "string", "enum": ["INCLUDE", "EXCLUDE"]},
        "exclusion_code": _nullable_schema("string"),
        "reason": {"type": "string"},
        "is_mendelian_randomization": {"type": "boolean"},
        "abstract_sufficient_for_meta": {"type": "boolean"},
        "exposure_classification_ambiguous": {"type": "boolean"},
        "missing_quantitative_fields": {
            "type": "array",
            "items": {"type": "string"},
        },
        "needs_full_text": {"type": "boolean"},
        "extraction": _second_screen_extraction_schema(),
        "jbi": _second_screen_jbi_schema(),
    }
    schema = {
        "type": "object",
        "properties": {
            "results": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": item_properties,
                    "required": list(item_properties),
                    "additionalProperties": False,
                },
            }
        },
        "required": ["results"],
        "additionalProperties": False,
    }
    return {
        "type": "json_schema",
        "name": "metagut_monthly_second_screen",
        "strict": True,
        "schema": schema,
    }


def second_screen_response_schema_digest() -> str:
    return digest_json(second_screen_response_schema())


def second_screen_contracted_prompt(prompt: str) -> str:
    schema = second_screen_response_schema()
    return (
        prompt
        + "\n\nOUTPUT CONTRACT:\nReturn exactly one JSON object matching this "
        "JSON Schema. Include every required property, use null for unavailable "
        "values, and do not add prose.\n"
        + json.dumps(schema["schema"], ensure_ascii=False, separators=(",", ":"))
    )


class ScreeningResponseContractError(RuntimeError):
    """A paid response cannot be accepted under the requested model contract."""


def validate_profile_response(response: Any, *, model: str, stage: str) -> None:
    parameters = screening_request_parameters(stage)
    if not parameters:
        return
    reported = str(getattr(response, "model", "") or "")
    if reported != model:
        raise ScreeningResponseContractError(
            f"Gateway reported model {reported!r}; campaign requires {model!r}"
        )
    reasoning = getattr(response, "reasoning", None)
    effort = (reasoning.get("effort") if isinstance(reasoning, Mapping)
              else getattr(reasoning, "effort", None))
    effort = effort or getattr(response, "reasoning_effort", None)
    if effort is not None and effort != parameters["reasoning_effort"]:
        raise ScreeningResponseContractError(
            f"Gateway reported reasoning effort {effort!r}; campaign requires "
            f"{parameters['reasoning_effort']!r}"
        )


def cornell_json_call(
    client: OpenAI,
    model: str,
    system: str,
    prompt: str,
    usage: dict[str, Any],
    *,
    exposure: str,
    stage: str,
) -> dict[str, Any]:
    profile = screening_gateway_profile(stage)
    request_parameters = screening_request_parameters(stage)
    if request_parameters and model != configured_screening_model(stage):
        raise RuntimeError("Screening request model differs from the campaign profile")
    effort = request_parameters.get("reasoning_effort")
    reasoning_options = (
        {"reasoning": {"effort": effort}, "extra_body": {"drop_params": False}}
        if stage == "second" and effort else
        {"reasoning_effort": effort, "extra_body": {"drop_params": False}}
        if effort else {}
    )
    api_style = SECOND_SCREEN_API_STYLE if stage == "second" else "chat_completions"
    request_prompt = (
        second_screen_contracted_prompt(prompt) if stage == "second" else prompt
    )
    last_error: Exception | None = None
    for attempt in range(1, 3):
        started = time.monotonic()
        print(
            f"Gateway {stage} start: exposure={exposure!r}; model={model}; "
            f"api_style={api_style}; attempt={attempt}/2; "
            f"prompt_chars={len(request_prompt):,}",
            flush=True,
        )
        try:
            if stage == "second":
                response = client.responses.create(
                    model=model,
                    instructions=system,
                    input=request_prompt,
                    text={"format": second_screen_response_schema()},
                    store=False,
                    **reasoning_options,
                )
                add_usage(usage, response, None, exposure=exposure)
                validate_profile_response(response, model=model, stage=stage)
                payload = json_from_model_text(response.output_text)
            else:
                raw_response = client.chat.completions.with_raw_response.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": request_prompt},
                    ],
                    max_completion_tokens=int(profile["max_completion_tokens"]),
                    **reasoning_options,
                )
                response = raw_response.parse()
                add_usage(
                    usage,
                    response,
                    raw_response.headers,
                    exposure=exposure,
                )
                validate_profile_response(response, model=model, stage=stage)
                payload = json_from_model_text(
                    response.choices[0].message.content
                )
            print(
                f"Gateway {stage} complete: exposure={exposure!r}; model={model}; "
                f"attempt={attempt}/2; elapsed={time.monotonic() - started:.1f}s",
                flush=True,
            )
            return payload
        except Exception as exc:  # pragma: no cover - API retry path
            # The received charge is already recorded. Repeating a response
            # from the wrong model/effort cannot repair the scientific lineage.
            if isinstance(exc, ScreeningResponseContractError):
                raise
            last_error = exc
            print(
                f"Gateway {stage} error: exposure={exposure!r}; model={model}; "
                f"attempt={attempt}/2; elapsed={time.monotonic() - started:.1f}s; "
                f"{type(exc).__name__}: {exc}",
                flush=True,
            )
            if attempt < 2:
                time.sleep(2 ** (attempt - 1))
    raise RuntimeError(
        f"Cornell {stage} screening call failed after 2 attempts: {last_error}"
    )


def load_json(path: Path, default: Any) -> Any:
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path: Path, data: Any, indent: int = 2, ensure_ascii: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=ensure_ascii, indent=indent)
    temporary.replace(path)


def archive_stale_second_screen_generation(
    output_dir: Path,
    *,
    current_input_digest: str,
    force: bool,
) -> dict[str, Any] | None:
    """Preserve an incompatible R2 generation before an explicit fresh start.

    R1 is deliberately outside this operation.  A stale R2 is never consumed,
    overwritten, or merged.  ``--force`` is the explicit migration authority;
    its files are copied, hash-verified, and only then removed from the active
    filenames so the Responses generation starts with empty scientific state.
    """
    names = (
        "second_screen.json",
        "second_screen_progress.json",
        "second_screen_errors.json",
    )
    paths = [output_dir / name for name in names]
    existing = [path for path in paths if path.is_file()]
    if not existing:
        return None

    screen_packets = [
        load_json(path, {})
        for path in paths[:2]
        if path.is_file()
    ]
    stale = any(
        packet.get("input_digest") != current_input_digest
        or not screen_packet_is_reusable(packet, "second")
        for packet in screen_packets
    )
    # A detached error file has no scientific results and no independently
    # sufficient lineage; never attach it to a new generation implicitly.
    if not screen_packets and paths[2].is_file():
        stale = True
    if not stale:
        return None
    if not force:
        raise RuntimeError(
            "Stale second-screen Chat Completions artifacts cannot be resumed "
            "under the Responses/Structured Outputs protocol. Re-run the "
            "second-screen stage with --force to hash-archive only R2 state; "
            "the completed first_screen.json will be preserved."
        )

    old_packet = next((packet for packet in screen_packets if packet), {})
    old_digest = str(old_packet.get("input_digest") or "unknown")
    generation_key = hashlib.sha256(
        ("legacy-second-screen\n" + old_digest).encode("utf-8")
    ).hexdigest()[:16]
    archive_dir = (
        output_dir / "superseded_second_screen_generations" / generation_key
    )
    archive_dir.mkdir(parents=True, exist_ok=True)
    archived_files: list[dict[str, Any]] = []
    for source in existing:
        source_sha256 = artifact_sha256(source)
        destination = archive_dir / source.name
        if destination.exists():
            if artifact_sha256(destination) != source_sha256:
                raise RuntimeError(
                    f"R2 archive collision for {destination}; active state was not changed"
                )
        else:
            shutil.copy2(source, destination)
        if artifact_sha256(destination) != source_sha256:
            raise RuntimeError(
                f"R2 archive verification failed for {source.name}; active state was not changed"
            )
        archived_files.append(
            {
                "active_name": source.name,
                "archive_path": str(destination.relative_to(output_dir)),
                "sha256": source_sha256,
                "bytes": source.stat().st_size,
            }
        )

    manifest = {
        "schema_version": 1,
        "archived_at": datetime.now().astimezone().isoformat(),
        "reason": (
            "Legacy R2 used Chat Completions/free-form JSON and is incompatible "
            "with the required Responses/strict Structured Outputs generation."
        ),
        "old_lineage": {
            "protocol_version": old_packet.get("protocol_version"),
            "stage_protocol_version": old_packet.get("stage_protocol_version", 1),
            "api_style": old_packet.get("api_style", "chat_completions"),
            "input_digest": old_packet.get("input_digest"),
            "response_schema_digest": old_packet.get("response_schema_digest"),
        },
        "new_lineage": {
            "protocol_version": SCREENING_PROTOCOL_VERSION,
            "stage_protocol_version": SECOND_SCREEN_STAGE_PROTOCOL_VERSION,
            "api_style": SECOND_SCREEN_API_STYLE,
            "structured_output_version": SECOND_SCREEN_STRUCTURED_OUTPUT_VERSION,
            "input_digest": current_input_digest,
            "response_schema_digest": second_screen_response_schema_digest(),
        },
        "r1_preserved": True,
        "files": archived_files,
    }
    save_json(archive_dir / "migration_manifest.json", manifest)
    # Every byte is now recoverable under the verified archive.
    for source in existing:
        source.unlink()
    save_json(output_dir / "second_screen_generation_migration.json", manifest)
    return manifest


_Job = TypeVar("_Job")
_Result = TypeVar("_Result")


def bounded_thread_results(
    jobs: Iterable[_Job],
    worker: Callable[[_Job], _Result],
    *,
    max_workers: int,
) -> Iterator[tuple[_Job, _Result]]:
    """Yield results with at most ``max_workers`` submitted at any time.

    Bounded submission prevents a failed job from leaving a large executor queue
    running without the caller being able to checkpoint those paid results.
    """
    if max_workers < 1:
        raise ValueError("max_workers must be at least 1")
    iterator = iter(jobs)
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
    pending: dict[concurrent.futures.Future[_Result], _Job] = {}

    def submit_next() -> bool:
        try:
            job = next(iterator)
        except StopIteration:
            return False
        pending[executor.submit(worker, job)] = job
        return True

    for _ in range(max_workers):
        if not submit_next():
            break
    try:
        while pending:
            done, _ = concurrent.futures.wait(
                pending, return_when=concurrent.futures.FIRST_COMPLETED
            )
            completed: list[tuple[_Job, _Result]] = []
            first_error: BaseException | None = None
            for future in done:
                job = pending.pop(future)
                try:
                    result = future.result()
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
                else:
                    completed.append((job, result))

            # Yield every success before replenishing the queue. The caller's
            # loop body can therefore checkpoint it before another paid call is
            # submitted.
            for job, result in completed:
                yield job, result

            if first_error is not None:
                # Stop queued work immediately. Running calls cannot be
                # cancelled reliably, so drain them and yield any successes for
                # checkpointing before surfacing the original worker failure.
                for future in list(pending):
                    if future.cancel():
                        pending.pop(future)
                while pending:
                    drained, _ = concurrent.futures.wait(
                        pending, return_when=concurrent.futures.FIRST_COMPLETED
                    )
                    for future in drained:
                        job = pending.pop(future)
                        if future.cancelled():
                            continue
                        try:
                            result = future.result()
                        except BaseException:
                            continue
                        yield job, result
                raise first_error

            for _ in completed:
                submit_next()
    finally:
        for future in pending:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)


class ScreeningBatchError(RuntimeError):
    """A model response omitted or invalidated specific screening contexts."""

    def __init__(
        self,
        message: str,
        failed_context_ids: Iterable[str] = (),
        partial_results: Iterable[dict[str, Any]] = (),
    ) -> None:
        super().__init__(message)
        self.failed_context_ids = tuple(sorted(set(failed_context_ids)))
        self.partial_results = tuple(partial_results)


class DeferredScreeningError(RuntimeError):
    """Raised only after all other jobs and bounded deferred retries finish."""

    def __init__(
        self,
        label: str,
        failures: list[tuple[Any, Exception, int]],
        deferred_passes: int,
    ) -> None:
        self.label = label
        self.failures = failures
        super().__init__(
            f"{label} has {len(failures)} unresolved batch(es) after all other "
            f"work and {deferred_passes} deferred retry pass(es)"
        )


def deferred_screening_results(
    jobs: Iterable[_Job],
    worker: Callable[[_Job], _Result],
    *,
    max_workers: int,
    label: str,
    on_failure: Callable[[_Job, Exception, int], None] | None = None,
    max_deferred_passes: int = SCREENING_DEFERRED_RETRY_PASSES,
    retry_delay_seconds: float = SCREENING_DEFERRED_RETRY_DELAY_SECONDS,
) -> Iterator[tuple[_Job, _Result]]:
    """Continue past failed jobs, then retry only those jobs in later passes.

    A worker exception is converted into a deferred job so one malformed model
    response or transient gateway failure cannot cancel unrelated articles.
    Successful results are yielded immediately for checkpointing. If bounded
    retries are exhausted, the exception is raised only after every other job
    has had its opportunity to complete.
    """
    if max_deferred_passes < 0:
        raise ValueError("max_deferred_passes must be nonnegative")
    if retry_delay_seconds < 0:
        raise ValueError("retry_delay_seconds must be nonnegative")

    remaining = list(jobs)
    deferred_pass = 0
    while remaining:
        failures: list[tuple[_Job, Exception, int]] = []

        def guarded(job: _Job) -> tuple[bool, _Result | None, Exception | None]:
            try:
                return True, worker(job), None
            except Exception as exc:  # a failed job must not stop its peers
                return False, None, exc

        for job, outcome in bounded_thread_results(
            remaining, guarded, max_workers=max_workers
        ):
            succeeded, result, error = outcome
            if succeeded:
                yield job, result  # type: ignore[misc]
                continue
            assert error is not None
            failures.append((job, error, deferred_pass))
            if on_failure is not None:
                on_failure(job, error, deferred_pass)

        if not failures:
            return
        if deferred_pass >= max_deferred_passes:
            raise DeferredScreeningError(label, failures, max_deferred_passes)

        deferred_pass += 1
        print(
            f"{label}: deferred retry pass {deferred_pass}/"
            f"{max_deferred_passes} for {len(failures)} failed batch(es); "
            "all other queued work completed first.",
            flush=True,
        )
        if retry_delay_seconds:
            time.sleep(retry_delay_seconds)
        remaining = [job for job, _, _ in failures]


def previous_month(today: date | None = None) -> tuple[str, str]:
    today = today or date.today()
    first_this_month = today.replace(day=1)
    last_previous = first_this_month - timedelta(days=1)
    first_previous = last_previous.replace(day=1)
    return first_previous.isoformat(), last_previous.isoformat()


def _retryable_ncbi_request_failure(exc: BaseException) -> bool:
    """Retry transient backend failures while stopping bad requests/invariants."""
    shared_status = ncbi_resilience.http_status(exc)
    if shared_status is not None:
        return shared_status in {408, 425, 429} or 500 <= shared_status <= 599
    code = getattr(exc, "code", None)
    if isinstance(code, int) and 400 <= code < 500 and code not in {408, 429}:
        return False
    message = str(exc)
    status_match = re.search(
        r"\b(?:HTTP(?:\s+(?:request\s+returned|error))?\s+)?"
        r"(\d{3})(?:\s+status)?\b",
        message,
        flags=re.IGNORECASE,
    )
    if status_match:
        status = int(status_match.group(1))
        if 400 <= status < 500 and status not in {408, 429}:
            return False
    deterministic_markers = (
        "NCBI ESearch returned a non-object payload",
        "NCBI ESearch returned invalid Count",
        "NCBI ESearch returned negative Count",
        "NCBI ESearch Count changed during pagination",
        "NCBI ESearch returned a non-list IdList",
        "NCBI ESearch returned a non-numeric PubMed ID",
        "Paginated PubMed ESearch returned",
        "PubMed results changed while recursively splitting",
        "Date-partitioned PubMed ESearch returned",
        "exceeding PubMed's 10,000-UID retrieval limit",
        "NCBI EFetch returned unexpected PMID",
        "NCBI EFetch omitted requested PMID",
    )
    return not any(marker in message for marker in deterministic_markers)


def configure_ncbi_socket_timeout() -> float:
    """Bound silent Entrez socket reads so checkpointed retries can progress."""
    raw = os.getenv("NCBI_REQUEST_TIMEOUT_SECONDS", "120")
    try:
        timeout = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("NCBI_REQUEST_TIMEOUT_SECONDS must be numeric") from exc
    if not 10 <= timeout <= 1800:
        raise ValueError(
            "NCBI_REQUEST_TIMEOUT_SECONDS must be between 10 and 1800 seconds"
        )
    socket.setdefaulttimeout(timeout)
    return timeout


def configure_entrez(*, validate_api_key: bool = True) -> str:
    """Configure optional NCBI credentials with bounded, paced public fallback."""
    global _ENTREZ_VALIDATED_KEY_DIGEST
    with _ENTREZ_CONFIGURATION_LOCK:
        load_runtime_environment()
        configure_ncbi_socket_timeout()
        Entrez.email = (os.getenv("NCBI_EMAIL") or "").strip() or (os.getenv("PUBMED_EMAIL") or "").strip()
        requested_key = (os.getenv("NCBI_API_KEY") or "").strip() or (os.getenv("PUBMED_API_KEY") or "").strip() or None
        Entrez.max_tries = 1
        if not Entrez.email:
            raise RuntimeError("NCBI_EMAIL (or PUBMED_EMAIL) is not configured")
        if not requested_key or ncbi_resilience.is_throttled(requested_key):
            Entrez.api_key = None
            NCBI_RATE_LIMITER.configure(keyed=False)
            return "throttled_http_429" if requested_key else "not_configured"
        key_digest = hashlib.sha256(requested_key.encode("utf-8")).hexdigest()
        if _ENTREZ_REJECTED_KEY_DIGEST == key_digest:
            Entrez.api_key = None
            NCBI_RATE_LIMITER.configure(keyed=False)
            return "rejected_http_400"
        if ncbi_resilience.configure_key(Entrez, requested_key) is None:
            return "throttled_http_429"
        NCBI_RATE_LIMITER.configure(keyed=True)
        if not validate_api_key:
            # Included-only metadata refresh must never issue ESearch.
            return "configured_unvalidated"
        if _ENTREZ_VALIDATED_KEY_DIGEST == key_digest:
            return "working"
        status = ncbi_resilience.validate_key(
            Entrez, term="colorectal cancer", wait=NCBI_RATE_LIMITER.wait,
            key_error=reject_invalid_ncbi_api_key, retryable=_retryable_ncbi_request_failure,
        )
        if status == "working":
            _ENTREZ_VALIDATED_KEY_DIGEST = key_digest
        return status


def safe_context_part(value: Any) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "_", str(value or "").casefold()).strip("_")


def context_specific_exclusion_reason(
    reason: Any,
    exposure: Any,
    cancer: Any,
) -> str:
    """Require a substantive reason and bind it to one exposure/outcome context."""
    text = re.sub(r"\s+", " ", str(reason or "")).strip()
    if not text:
        raise ValueError(
            f"Excluded {exposure!r}/{cancer!r} context lacks an exclusion reason"
        )
    suffix = f"This decision applies to {exposure} and incident {cancer}."
    if suffix.casefold() not in text.casefold():
        text = f"{text.rstrip('.')}. {suffix}"
    return text


def saved_contexts() -> set[tuple[str, str, str]]:
    """Return saved PMID/exposure/cancer contexts, never PMID-only exclusions."""
    values: set[tuple[str, str, str]] = set()
    for filename in glob.glob(str(CACHE_DIR / "**" / "*.json"), recursive=True):
        path = Path(filename)
        cached = load_json(path, {})
        if not isinstance(cached, dict):
            continue
        exposure = safe_context_part(cached.get("exposure") or path.parent.name)
        cancer = safe_context_part(cached.get("cancer"))
        if not exposure or not cancer:
            continue
        for study in cached.get("studies", []):
            pmid = str(study.get("PMID") or "").strip()
            if pmid and pmid.lower() not in {"none", "nan"}:
                values.add((pmid, exposure, cancer))
    return values


def included_direct_contexts(
    exposures: Iterable[str],
    cancers: Iterable[str],
) -> set[tuple[str, str, str]]:
    """Return canonical prior direct contexts for authoritative rescreening."""
    exposure_by_key = {
        safe_context_part(value): str(value) for value in exposures
    }
    cancer_by_key = {
        safe_context_part(value): str(value) for value in cancers
    }
    values: set[tuple[str, str, str]] = set()
    for path in sorted(CACHE_DIR.glob("**/*.json")):
        cached = load_json(path, {})
        if not isinstance(cached, dict):
            continue
        exposure_key = safe_context_part(
            cached.get("exposure") or path.parent.name
        )
        cancer_key = safe_context_part(cached.get("cancer"))
        exposure = exposure_by_key.get(exposure_key)
        cancer = cancer_by_key.get(cancer_key)
        if not exposure or not cancer:
            continue
        for study in cached.get("studies", []):
            if not isinstance(study, dict):
                continue
            pmid = str(study.get("PMID") or "").strip()
            direct = str(
                study.get("direct_exposure")
                or study.get("Direct Exposure")
                or exposure
            )
            if (
                pmid
                and pmid.casefold() not in {"none", "nan"}
                and safe_context_part(direct)
                == safe_context_part(exposure)
            ):
                values.add((pmid, exposure, cancer))
    return values


def clean_search_term(term: str) -> str:
    return re.sub(r"\s+", " ", str(term or "")).strip().strip('"')


def _catalog_alias_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple, set)):
        return ", ".join(str(item) for item in value if str(item).strip())
    return ""


def _catalog_search_value(value: Any) -> str | list[str]:
    """Keep structured search terms structured, including embedded commas."""
    if isinstance(value, str):
        return value
    if isinstance(value, set):
        value = sorted(value, key=lambda item: str(item).casefold())
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    return ""


def _catalog_alias_terms(value: Any) -> list[str]:
    """Preserve list-backed aliases that legitimately contain commas."""
    if isinstance(value, str):
        return [part for part in value.split(",") if part.strip()]
    if isinstance(value, set):
        value = sorted(value, key=lambda item: str(item).casefold())
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    return []


def _normalise_additional_catalog(raw: Any) -> dict[str, dict[str, Any]]:
    """Accept the approved object form and a conservative list form."""
    if isinstance(raw, dict):
        for key in ("exposures", "entries", "additional_exposures"):
            if isinstance(raw.get(key), (dict, list)):
                raw = raw[key]
                break
    if isinstance(raw, list):
        entries: dict[str, Any] = {}
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("additionalExposure.json list entries must be objects")
            name = str(
                item.get("exposure")
                or item.get("name")
                or item.get("canonical")
                or ""
            ).strip()
            if not name or name in entries:
                raise ValueError(
                    "additionalExposure.json requires unique nonblank exposure names"
                )
            entries[name] = item
        raw = entries
    if not isinstance(raw, dict):
        raise ValueError("additionalExposure.json must contain an object or exposure list")

    result: dict[str, dict[str, Any]] = {}
    for raw_name, raw_entry in raw.items():
        name = str(raw_name or "").strip()
        if not name:
            raise ValueError("additionalExposure.json contains a blank exposure name")
        if isinstance(raw_entry, dict):
            entry = dict(raw_entry)
        elif isinstance(raw_entry, (str, list, tuple, set)):
            entry = {"core": raw_entry}
        else:
            raise ValueError(f"Invalid additional exposure entry for {name!r}")
        # Search vocabulary fields must retain list item boundaries: chemical
        # names such as ``1,4-dihydronicotinamide mononucleotide`` contain a
        # meaningful comma and cannot safely make a list -> CSV -> list round
        # trip.  Legacy string values remain comma-delimited for compatibility.
        core = _catalog_search_value(entry.get("core") or entry.get("aliases"))
        downstream = _catalog_alias_text(
            entry.get("downstream") or entry.get("guarded_aliases")
        )
        guarded = _catalog_search_value(
            entry.get("guarded") or entry.get("guarded_aliases")
        )
        search_terms = _catalog_search_value(entry.get("search_terms"))
        excluded = _catalog_search_value(entry.get("excluded"))
        result[name] = {
            **entry,
            "core": core,
            "downstream": downstream,
            "guarded": guarded,
            "search_terms": search_terms,
            "excluded": excluded,
            "catalog_source": "additional",
        }
    return result


def current_exposure_catalog() -> dict[str, dict[str, Any]]:
    exposures = load_json(EXPOSURES_FILE, [])
    synonyms = load_json(SYNONYMS_FILE, {})
    synonyms_by_name = {str(name).casefold(): entry for name, entry in synonyms.items()}
    result: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for exposure in exposures:
        cache_entry = synonyms_by_name.get(str(exposure).casefold())
        if cache_entry is None:
            missing.append(str(exposure))
            continue
        entry = dict(cache_entry) if isinstance(cache_entry, dict) else {"core": cache_entry}
        result[str(exposure)] = {**entry, "catalog_source": "current"}
    if missing:
        raise ValueError(
            "static/exposures.json entries missing from synonyms_cache.json: "
            + ", ".join(missing)
        )
    return result


def additional_exposure_catalog(
    path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Load one explicit catalog or the collision-checked V1 + V2 union."""
    paths = (
        (path,)
        if path is not None
        else (ADDITIONAL_EXPOSURES_FILE, ADDITIONAL_EXPOSURES_V2_FILE)
    )
    result: dict[str, dict[str, Any]] = {}
    canonical_by_key: dict[str, tuple[str, Path]] = {}
    for catalog_path in paths:
        if not catalog_path.exists():
            continue
        catalog = _normalise_additional_catalog(load_json(catalog_path, {}))
        for name, entry in catalog.items():
            key = name.casefold()
            if key in canonical_by_key:
                prior_name, prior_path = canonical_by_key[key]
                raise ValueError(
                    "Additional exposure catalogs duplicate canonical exposure "
                    f"{name!r}: {prior_path} ({prior_name!r}) and {catalog_path}"
                )
            canonical_by_key[key] = (name, catalog_path)
            result[name] = entry
    return result


def revision_scope_names(path: Path = EXPOSURE_REVISION_FILE) -> set[str]:
    if not path.exists():
        raise FileNotFoundError(
            f"Revision-aware discovery requires {path.relative_to(REPO_ROOT)}"
        )
    packet = load_json(path, {})
    groups = packet.get("sets") if isinstance(packet, dict) else None
    groups = groups if isinstance(groups, dict) else packet
    if not isinstance(groups, dict):
        raise ValueError("Exposure revision manifest must be an object")
    selected: set[str] = set()
    for field in REVISION_SCOPE_FIELDS:
        values = groups.get(field, [])
        if values is None:
            continue
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ValueError(f"Revision manifest field {field!r} must be a string list")
        selected.update(value.strip().casefold() for value in values if value.strip())
    if not selected:
        raise ValueError(
            "Revision manifest selects no modified current exposures; expected one "
            f"of {', '.join(REVISION_SCOPE_FIELDS)}"
        )
    return selected


def reclassification_review_names(
    path: Path = EXPOSURE_REVISION_FILE,
) -> set[str]:
    """Return current exposures restricted to included-record review.

    Narrowed or reclassified vocabularies must never enter revision-aware NCBI
    discovery.  They are retained separately so callers can audit only already
    included evidence and move records without deleting them.
    """
    if not path.exists():
        raise FileNotFoundError(
            f"Reclassification review requires {path.relative_to(REPO_ROOT)}"
        )
    packet = load_json(path, {})
    groups = packet.get("sets") if isinstance(packet, dict) else None
    groups = groups if isinstance(groups, dict) else packet
    if not isinstance(groups, dict):
        raise ValueError("Exposure revision manifest must be an object")
    selected: set[str] = set()
    for field in RECLASSIFICATION_REVIEW_FIELDS:
        values = groups.get(field, [])
        if values is None:
            continue
        if not isinstance(values, list) or not all(
            isinstance(value, str) for value in values
        ):
            raise ValueError(f"Revision manifest field {field!r} must be a string list")
        selected.update(value.strip().casefold() for value in values if value.strip())
    return selected


def revision_manifest(
    path: Path = EXPOSURE_REVISION_FILE,
) -> dict[str, Any]:
    packet = load_json(path, {})
    if not isinstance(packet, dict):
        raise ValueError("Exposure revision manifest must be an object")
    return packet


def reclassification_targets(
    path: Path = EXPOSURE_REVISION_FILE,
) -> dict[str, list[str]]:
    packet = revision_manifest(path)
    raw = packet.get("reclassification_targets")
    if not isinstance(raw, dict) or not raw:
        raise ValueError("Revision manifest has no reclassification_targets")
    current_names = {
        name.casefold(): name for name in current_exposure_catalog()
    }
    all_names = {
        name.casefold(): name for name in exposure_catalog("combined")
    }
    result: dict[str, list[str]] = {}
    for raw_source, raw_targets in raw.items():
        source = current_names.get(str(raw_source).casefold())
        if source is None:
            raise ValueError(
                f"Reclassification source is not a current exposure: {raw_source!r}"
            )
        if not isinstance(raw_targets, list) or not raw_targets:
            raise ValueError(
                f"Reclassification source {source!r} has no targets"
            )
        targets = []
        for raw_target in raw_targets:
            target = all_names.get(str(raw_target).casefold())
            if target is None:
                raise ValueError(
                    f"Reclassification target is not catalogued: {raw_target!r}"
                )
            if target.casefold() not in {value.casefold() for value in targets}:
                targets.append(target)
        result[source] = targets
    narrowed = reclassification_review_names(path)
    if set(name.casefold() for name in result) != narrowed:
        raise ValueError(
            "Reclassification targets must exactly cover the narrowed-current set"
        )
    return result


def exposure_catalog(
    catalog: str = "current",
    *,
    revision_aware: bool = False,
    revision_file: Path = EXPOSURE_REVISION_FILE,
) -> dict[str, dict[str, Any]]:
    if catalog not in {"current", "additional", "combined"}:
        raise ValueError(f"Unsupported exposure catalog: {catalog!r}")
    current = current_exposure_catalog() if catalog in {"current", "combined"} else {}
    additional = (
        additional_exposure_catalog()
        if catalog in {"additional", "combined"} or revision_aware
        else {}
    )
    current_norm = {name.casefold(): name for name in current}
    collisions = sorted(
        name for name in additional if name.casefold() in current_norm
    )
    if collisions:
        # The approved cross-repository additional catalog is intentionally
        # identical.  A repository may already contain one of its canonicals;
        # keep a single direct search context and let the additional entry own
        # the revision run instead of screening the same article twice.
        collision_norms = {name.casefold() for name in collisions}
        current = {
            name: entry
            for name, entry in current.items()
            if name.casefold() not in collision_norms
        }
    if revision_aware:
        selected = revision_scope_names(revision_file)
        unknown = sorted(selected - set(current_norm))
        if unknown:
            raise ValueError(
                "Revision manifest names are not current canonical exposures: "
                + ", ".join(unknown)
            )
        current = {
            name: entry for name, entry in current.items() if name.casefold() in selected
        }
        # Revision-scoped runs always search every approved new exposure.
        return {**current, **additional}
    return {**current, **additional}


def exposure_terms_from_catalog(
    entries: Mapping[str, Mapping[str, Any]],
) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for exposure, cache_entry in entries.items():
        core = cache_entry.get("core", "") if isinstance(cache_entry, dict) else str(cache_entry)
        search_terms = cache_entry.get("search_terms", "") if isinstance(cache_entry, dict) else ""
        guarded = cache_entry.get("guarded", "") if isinstance(cache_entry, dict) else ""
        terms = (
            [str(exposure)]
            if not isinstance(cache_entry, dict)
            or cache_entry.get("include_canonical_in_search", True)
            else []
        )
        terms.extend(_catalog_alias_terms(core))
        terms.extend(_catalog_alias_terms(search_terms))
        if (
            not isinstance(cache_entry, dict)
            or cache_entry.get("include_guarded_in_search", True)
        ):
            terms.extend(_catalog_alias_terms(guarded))
        seen: set[str] = set()
        cleaned: list[str] = []
        for raw_term in terms:
            term = clean_search_term(raw_term)
            key = term.casefold()
            if len(term) >= 3 and key not in seen:
                cleaned.append(term)
                seen.add(key)
        result[str(exposure)] = cleaned
    return result


def exposure_terms() -> dict[str, list[str]]:
    """Backward-compatible current-platform search vocabulary."""
    return exposure_terms_from_catalog(current_exposure_catalog())


def exposure_excluded_terms_from_catalog(
    entries: Mapping[str, Mapping[str, Any]],
) -> dict[str, list[str]]:
    """Return explicitly disallowed lookalikes for each canonical exposure."""
    result: dict[str, list[str]] = {}
    for exposure, cache_entry in entries.items():
        excluded = cache_entry.get("excluded", "") if isinstance(cache_entry, dict) else ""
        result[str(exposure)] = [
            clean_search_term(part)
            for part in _catalog_alias_terms(excluded)
            if clean_search_term(part)
        ]
    return result


def exposure_excluded_terms() -> dict[str, list[str]]:
    return exposure_excluded_terms_from_catalog(current_exposure_catalog())


def filter_exposure_terms(
    terms_by_exposure: Mapping[str, list[str]], requested_exposures: list[str] | None
) -> dict[str, list[str]]:
    """Select canonical exposures case-insensitively while preserving catalog order."""
    if not requested_exposures:
        return dict(terms_by_exposure)
    canonical_by_key = {name.casefold(): name for name in terms_by_exposure}
    requested_keys: set[str] = set()
    unknown: list[str] = []
    for raw_name in requested_exposures:
        name = str(raw_name or "").strip()
        canonical = canonical_by_key.get(name.casefold())
        if canonical is None:
            unknown.append(name or "<empty>")
        else:
            requested_keys.add(canonical.casefold())
    if unknown:
        raise ValueError(
            "Unknown exposure filter(s): "
            + ", ".join(unknown)
            + ". Use canonical names from static/exposures.json."
        )
    return {
        name: terms
        for name, terms in terms_by_exposure.items()
        if name.casefold() in requested_keys
    }


VITAMIN_K_PARENT_EXPOSURE = "Vitamin K"
VITAMIN_K_CHILD_EXPOSURES = frozenset({"Vitamin K1", "Vitamin K2", "Vitamin K3"})


def _hierarchy_edges_from_packet(raw: Any) -> list[tuple[str, str]]:
    if isinstance(raw, dict) and isinstance(raw.get("edges"), list):
        raw = raw["edges"]
    if isinstance(raw, dict):
        return [
            (str(child).strip(), str(parent).strip())
            for child, parents in raw.items()
            for parent in (parents if isinstance(parents, list) else [parents])
            if str(child).strip() and str(parent).strip()
        ]
    if not isinstance(raw, list):
        return []
    edges: list[tuple[str, str]] = []
    for item in raw:
        if isinstance(item, dict):
            child = str(item.get("child") or "").strip()
            parent = str(item.get("parent") or "").strip()
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            child, parent = (str(value).strip() for value in item)
        else:
            raise ValueError("Hierarchy edges must contain child and parent")
        if child and parent:
            edges.append((child, parent))
    return edges


def exposure_hierarchy(
    path: Path = EXPOSURE_HIERARCHY_FILE,
) -> dict[str, tuple[str, ...]]:
    """Return a validated DAG of immediate parents keyed case-insensitively."""
    edges = list(DEFAULT_EXPOSURE_HIERARCHY_EDGES)
    if path.exists():
        edges.extend(_hierarchy_edges_from_packet(load_json(path, {})))
    canonical_by_norm: dict[str, str] = {}
    parents: dict[str, set[str]] = defaultdict(set)
    for child, parent in edges:
        child_norm, parent_norm = child.casefold(), parent.casefold()
        if child_norm == parent_norm:
            raise ValueError(f"Exposure hierarchy self-cycle: {child!r}")
        canonical_by_norm.setdefault(child_norm, child)
        canonical_by_norm.setdefault(parent_norm, parent)
        parents[child_norm].add(parent_norm)

    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> None:
        if node in visiting:
            raise ValueError(
                f"Exposure hierarchy cycle includes {canonical_by_norm.get(node, node)!r}"
            )
        if node in visited:
            return
        visiting.add(node)
        for parent in parents.get(node, set()):
            visit(parent)
        visiting.remove(node)
        visited.add(node)

    for node in set(canonical_by_norm):
        visit(node)
    return {
        canonical_by_norm[child]: tuple(
            canonical_by_norm[parent] for parent in sorted(parent_norms)
        )
        for child, parent_norms in parents.items()
    }


def hierarchy_ancestors(
    exposure: str,
    hierarchy: Mapping[str, tuple[str, ...]] | None = None,
) -> list[str]:
    hierarchy = hierarchy or exposure_hierarchy()
    canonical_by_norm = {name.casefold(): name for name in hierarchy}
    parent_by_norm = {
        child.casefold(): tuple(parents) for child, parents in hierarchy.items()
    }
    lipid_classes = {
        "Monounsaturated fat (MUFA)".casefold(),
        "Polyunsaturated fat (PUFA)".casefold(),
    }
    explicit_root_classes = {
        parent.casefold()
        for parent in parent_by_norm.get(str(exposure).casefold(), ())
        if parent.casefold() in lipid_classes
    }
    result: list[str] = []
    seen: set[str] = set()

    def add_parents(child_norm: str) -> None:
        for parent in parent_by_norm.get(child_norm, ()):
            parent_norm = parent.casefold()
            # A leaf's explicit lipid class is authoritative.  Mead acid is an
            # omega-9 PUFA, so its explicit PUFA edge must suppress the generic
            # omega-9 -> MUFA inheritance without suppressing Omega-9 itself.
            if (
                parent_norm in lipid_classes
                and explicit_root_classes
                and parent_norm not in explicit_root_classes
            ):
                continue
            if parent_norm in seen:
                continue
            seen.add(parent_norm)
            result.append(parent)
            add_parents(canonical_by_norm.get(parent_norm, parent).casefold())

    add_parents(str(exposure).casefold())
    return result


def dedupe_parent_search_contexts(
    contexts_by_pmid: dict[str, set[tuple[str, str]]],
    hierarchy: Mapping[str, tuple[str, ...]] | None = None,
) -> list[dict[str, Any]]:
    """Omit redundant parent model contexts while retaining an audit record.

    A direct parent hit remains screenable when no child hit exists for the
    same PMID and cancer scope.  When both exist, only the child is screened;
    accepted child evidence receives its parent memberships after screening.
    """
    hierarchy = hierarchy or exposure_hierarchy()
    omissions: list[dict[str, Any]] = []
    for pmid, contexts in contexts_by_pmid.items():
        by_cancer: dict[str, set[str]] = defaultdict(set)
        for exposure, cancer in contexts:
            by_cancer[cancer].add(exposure)
        for cancer, exposures in by_cancer.items():
            actual_by_norm = {value.casefold(): value for value in exposures}
            children_by_parent: dict[str, set[str]] = defaultdict(set)
            for child in exposures:
                child_norm = child.casefold()
                for ancestor in hierarchy_ancestors(child, hierarchy):
                    parent = actual_by_norm.get(ancestor.casefold())
                    if parent is not None and parent.casefold() != child_norm:
                        children_by_parent[parent].add(child)
            for parent, children in sorted(children_by_parent.items()):
                contexts.discard((parent, cancer))
                omissions.append(
                    {
                        "pmid": str(pmid),
                        "omitted_parent_exposure": parent,
                        "omitted_context": {
                            "exposure": parent,
                            "cancer": cancer,
                            "outcome": "Incidence",
                        },
                        "child_contexts": [
                            {
                                "exposure": child,
                                "cancer": cancer,
                                "outcome": "Incidence",
                            }
                            for child in sorted(children)
                        ],
                        "reason": (
                            "Omitted the redundant parent screening context because "
                            "this PMID also matched a child exposure in the same "
                            "disease/outcome scope; accepted child evidence will roll "
                            "up to the parent after screening."
                        ),
                    }
                )
    return sorted(
        omissions,
        key=lambda item: (
            item["pmid"],
            item["omitted_parent_exposure"].casefold(),
            item["omitted_context"]["cancer"].casefold(),
        ),
    )


def add_candidate_context(
    contexts_by_pmid: dict[str, set[tuple[str, str]]],
    known_contexts: set[tuple[str, str, str]],
    pmid: str,
    exposure: str,
    cancer: str,
    *,
    rollup_vitamin_k: bool = False,
) -> None:
    """Add only the directly searched context.

    ``rollup_vitamin_k`` is retained for CLI/checkpoint compatibility, but
    hierarchy membership is deliberately applied only after direct screening.
    """
    pmid = str(pmid)
    cancer_key = safe_context_part(cancer)
    direct_key = (pmid, safe_context_part(exposure), cancer_key)
    if direct_key not in known_contexts:
        contexts_by_pmid[pmid].add((exposure, cancer))


def build_search_jobs(
    terms_by_exposure: Mapping[str, list[str]],
    cancer_queries: Mapping[str, str],
    exclusions_by_exposure: Mapping[str, list[str]] | None = None,
) -> list[tuple[str, str, str]]:
    exclusions = exclusions_by_exposure or {}
    return [
        (
            exposure,
            cancer,
            build_query(terms, cancer_query, exclusions.get(exposure)),
        )
        for exposure, terms in terms_by_exposure.items()
        for cancer, cancer_query in cancer_queries.items()
    ]


def quote_term(term: str) -> str:
    escaped = term.replace('"', "")
    return f'"{escaped}"[Title/Abstract]'


def build_query(
    terms: list[str],
    cancer_query: str,
    excluded_terms: list[str] | None = None,
) -> str:
    exposure_query = " OR ".join(quote_term(term) for term in terms)
    exclusions = "".join(f" NOT {quote_term(term)}" for term in (excluded_terms or []))
    return f"(({exposure_query}) AND ({cancer_query}){exclusions})"


def _entrez_search_page(
    query: str,
    start_date: date,
    end_date: date,
    *,
    retstart: int,
    retmax: int,
) -> tuple[dict[str, Any], int]:
    """Fetch one ESearch page and report every attempted HTTP request."""
    last_error: Exception | None = None
    request_count = 0
    for attempt in range(4):
        attempted_api_key = Entrez.api_key
        try:
            NCBI_RATE_LIMITER.wait()
            request_count += 1
            ncbi_resilience.wait_for_cooldown()
            attempted_api_key = ncbi_resilience.request_key(Entrez)
            with Entrez.esearch(api_key=attempted_api_key,
                db="pubmed",
                term=query,
                retstart=retstart,
                retmax=retmax,
                datetype="pdat",
                mindate=start_date.isoformat().replace("-", "/"),
                maxdate=end_date.isoformat().replace("-", "/"),
            ) as handle:
                record = Entrez.read(handle)
            if not isinstance(record, dict):
                raise ValueError("NCBI ESearch returned a non-object payload")
            return record, request_count
        except Exception as exc:  # pragma: no cover - network retry path
            last_error = exc
            if reject_invalid_ncbi_api_key(exc, attempted_api_key):
                continue
            if not _retryable_ncbi_request_failure(exc):
                break
            if attempt < 3:
                time.sleep(2 ** attempt)
    raise RuntimeError(
        f"NCBI ESearch page failed after {request_count} request(s) "
        f"(retstart={retstart}, {start_date} through {end_date}): {last_error}"
    )


def _parse_esearch_page(
    record: Mapping[str, Any],
    *,
    expected_count: int | None = None,
) -> tuple[int, list[str]]:
    """Validate one PubMed ESearch page before it can be checkpointed."""
    raw_count = record.get("Count")
    try:
        count = int(str(raw_count))
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"NCBI ESearch returned invalid Count={raw_count!r}") from exc
    if count < 0:
        raise RuntimeError(f"NCBI ESearch returned negative Count={count}")
    if expected_count is not None and count != expected_count:
        raise RuntimeError(
            "NCBI ESearch Count changed during pagination "
            f"({expected_count} to {count}); refusing a potentially incomplete checkpoint"
        )
    raw_ids = record.get("IdList")
    if not isinstance(raw_ids, (list, tuple)):
        raise RuntimeError("NCBI ESearch returned a non-list IdList")
    ids = [str(value).strip() for value in raw_ids]
    if any(not value.isdigit() for value in ids):
        raise RuntimeError("NCBI ESearch returned a non-numeric PubMed ID")
    return count, ids


def _entrez_search_date_slice(
    query: str,
    start_date: date,
    end_date: date,
    *,
    audit_windows: list[dict[str, Any]] | None = None,
) -> tuple[list[str], int]:
    """Retrieve a complete date slice, splitting around PubMed's 10k limit."""
    first_record, request_count = _entrez_search_page(
        query,
        start_date,
        end_date,
        retstart=0,
        retmax=ESEARCH_PAGE_SIZE,
    )
    reported_count, first_ids = _parse_esearch_page(first_record)
    audit_entry = {
        "window_start": start_date.isoformat(),
        "window_end": end_date.isoformat(),
        "reported_count": reported_count,
        "retrieved_count": 0,
        "direct_esearch_requests": request_count,
        "split_required": reported_count > PUBMED_ESEARCH_UID_LIMIT,
    }
    if audit_windows is not None:
        audit_windows.append(audit_entry)

    if reported_count > PUBMED_ESEARCH_UID_LIMIT:
        if start_date >= end_date:
            raise RuntimeError(
                "PubMed ESearch reported "
                f"{reported_count:,} results on {start_date}, exceeding PubMed's "
                f"{PUBMED_ESEARCH_UID_LIMIT:,}-UID retrieval limit for a single "
                "date. Refusing to silently truncate this query."
            )
        span_days = (end_date - start_date).days
        left_end = start_date + timedelta(days=span_days // 2)
        right_start = left_end + timedelta(days=1)
        left_ids, left_requests = _entrez_search_date_slice(
            query,
            start_date,
            left_end,
            audit_windows=audit_windows,
        )
        right_ids, right_requests = _entrez_search_date_slice(
            query,
            right_start,
            end_date,
            audit_windows=audit_windows,
        )
        combined = left_ids + right_ids
        child_occurrence_counts = Counter(combined)
        unique = list(dict.fromkeys(combined))
        child_duplicate_counts = {
            pmid: child_occurrence_counts[pmid]
            for pmid in sorted(
                (
                    pmid
                    for pmid, count in child_occurrence_counts.items()
                    if count > 1
                ),
                key=int,
            )
        }
        audit_entry["child_window_reported_matches"] = len(combined)
        audit_entry["cross_child_duplicate_occurrences"] = sum(
            count - 1 for count in child_duplicate_counts.values()
        )
        audit_entry["cross_child_duplicate_pmids"] = list(
            child_duplicate_counts
        )
        audit_entry["cross_child_duplicate_counts"] = child_duplicate_counts
        if not set(first_ids).issubset(unique):
            raise RuntimeError(
                "PubMed results changed while recursively splitting a date "
                "window; the oversized parent page is not contained in the "
                "child-window union"
            )
        if len(unique) != reported_count:
            raise RuntimeError(
                "Date-partitioned PubMed ESearch returned "
                f"{len(unique):,} unique PMIDs but the parent query reported "
                f"{reported_count:,}; refusing an incomplete checkpoint"
            )
        audit_entry["retrieved_count"] = len(unique)
        return unique, request_count + left_requests + right_requests

    all_ids = list(first_ids)
    for retstart in range(ESEARCH_PAGE_SIZE, reported_count, ESEARCH_PAGE_SIZE):
        page_record, page_requests = _entrez_search_page(
            query,
            start_date,
            end_date,
            retstart=retstart,
            retmax=min(ESEARCH_PAGE_SIZE, reported_count - retstart),
        )
        request_count += page_requests
        audit_entry["direct_esearch_requests"] = request_count
        _, page_ids = _parse_esearch_page(
            page_record, expected_count=reported_count
        )
        all_ids.extend(page_ids)

    unique = list(dict.fromkeys(all_ids))
    if len(unique) != reported_count:
        raise RuntimeError(
            "Paginated PubMed ESearch returned "
            f"{len(unique):,} unique PMIDs but Count reported {reported_count:,}; "
            "refusing an incomplete checkpoint"
        )
    audit_entry["retrieved_count"] = len(unique)
    return unique, request_count


def fixed_pubmed_search_periods(
    start_date: date,
    end_date: date,
) -> list[tuple[date, date]]:
    """Return non-overlapping decade-aligned periods clipped to the request."""
    if start_date > end_date:
        raise ValueError("PubMed search start_date must not be after end_date")
    periods: list[tuple[date, date]] = []
    if start_date.year < FIXED_SEARCH_PERIOD_ANCHOR_YEAR:
        early_end = min(end_date, date(FIXED_SEARCH_PERIOD_ANCHOR_YEAR - 1, 12, 31))
        periods.append((start_date, early_end))
        if end_date.year < FIXED_SEARCH_PERIOD_ANCHOR_YEAR:
            return periods
        start_date = date(FIXED_SEARCH_PERIOD_ANCHOR_YEAR, 1, 1)
    decade_start_year = FIXED_SEARCH_PERIOD_ANCHOR_YEAR + (
        (start_date.year - FIXED_SEARCH_PERIOD_ANCHOR_YEAR)
        // FIXED_SEARCH_PERIOD_YEARS
    ) * FIXED_SEARCH_PERIOD_YEARS
    while decade_start_year <= end_date.year:
        fixed_start = date(decade_start_year, 1, 1)
        fixed_end = date(
            decade_start_year + FIXED_SEARCH_PERIOD_YEARS - 1,
            12,
            31,
        )
        period_start = max(start_date, fixed_start)
        period_end = min(end_date, fixed_end)
        if period_start <= period_end:
            periods.append((period_start, period_end))
        decade_start_year += FIXED_SEARCH_PERIOD_YEARS
    return periods


def pubmed_search_period_manifest(
    periods: Iterable[tuple[date, date]],
) -> list[dict[str, str]]:
    """Serialize the exact fixed search schedule for progress and audit files."""
    return [
        {
            "period_label": f"{period_start.year:04d}-{period_end.year:04d}",
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
        }
        for period_start, period_end in periods
    ]


def entrez_search(
    query: str, start_date: str | None, end_date: str
) -> tuple[list[str], int, dict[str, Any]]:
    """Search every fixed period and return IDs, requests, and period audit."""
    start = date.fromisoformat(start_date or "0001-01-01")
    end = date.fromisoformat(end_date)
    periods = fixed_pubmed_search_periods(start, end)
    all_ids: list[str] = []
    total_requests = 0
    period_audit: list[dict[str, Any]] = []
    for period_start, period_end in periods:
        window_audit: list[dict[str, Any]] = []
        period_ids, period_requests = _entrez_search_date_slice(
            query,
            period_start,
            period_end,
            audit_windows=window_audit,
        )
        split_required = any(
            bool(window.get("split_required")) for window in window_audit
        )
        audit_entry = {
            "period_label": f"{period_start.year:04d}-{period_end.year:04d}",
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
            "reported_count": len(period_ids),
            "retrieved_count": len(period_ids),
            "esearch_requests": period_requests,
            "recursive_split_required": split_required,
        }
        if split_required:
            audit_entry["recursive_windows"] = window_audit
        period_audit.append(audit_entry)
        all_ids.extend(period_ids)
        total_requests += period_requests

    total_period_matches = sum(
        int(period["reported_count"]) for period in period_audit
    )
    if len(all_ids) != total_period_matches:
        raise RuntimeError(
            "Fixed PubMed search periods retrieved "
            f"{len(all_ids):,} PMID occurrences but period Counts sum to "
            f"{total_period_matches:,}; refusing an incomplete checkpoint"
        )
    occurrence_counts = Counter(all_ids)
    unique = list(dict.fromkeys(all_ids))
    duplicate_counts = {
        pmid: occurrence_counts[pmid]
        for pmid in sorted(
            (pmid for pmid, count in occurrence_counts.items() if count > 1),
            key=int,
        )
    }
    duplicate_occurrences = sum(count - 1 for count in duplicate_counts.values())
    return (
        unique,
        total_requests,
        {
            "search_periods": period_audit,
            "total_period_reported_matches": total_period_matches,
            "total_period_retrieved_matches": len(all_ids),
            "unique_pmid_count": len(unique),
            "cross_period_duplicate_occurrences": duplicate_occurrences,
            "cross_period_duplicate_pmids": list(duplicate_counts),
            "cross_period_duplicate_counts": duplicate_counts,
        },
    )


def scalar_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(scalar_text(item) for item in value).strip()
    return str(value).strip()


def journal_publication_date(article: dict[str, Any]) -> str:
    citation = article.get("MedlineCitation", {})
    article_data = citation.get("Article", {})
    # PubMed's PDAT filter follows the issue/publication date. Prefer that over
    # ArticleDate, which is commonly the earlier electronic-publication date.
    pub_date = article_data.get("Journal", {}).get("JournalIssue", {}).get("PubDate", {})
    year = scalar_text(pub_date.get("Year"))
    month_raw = scalar_text(pub_date.get("Month"))
    day = scalar_text(pub_date.get("Day")) or "01"
    if year:
        if not month_raw:
            return year
        try:
            month = str(list(calendar.month_abbr).index(month_raw[:3].title())).zfill(2)
        except ValueError:
            month = month_raw.zfill(2) if month_raw.isdigit() else "01"
        return f"{year}-{month}-{day.zfill(2)}"
    if scalar_text(pub_date.get("MedlineDate")):
        match = re.search(r"\b(19|20)\d{2}\b", scalar_text(pub_date.get("MedlineDate")))
        return match.group(0) if match else "Unknown"

    return "Unknown"


def electronic_publication_date(article: dict[str, Any]) -> str:
    article_data = article.get("MedlineCitation", {}).get("Article", {})
    article_dates = article_data.get("ArticleDate", [])
    if article_dates:
        value = article_dates[0]
        year = scalar_text(value.get("Year"))
        month = scalar_text(value.get("Month")) or "01"
        day = scalar_text(value.get("Day")) or "01"
        if year:
            return f"{year}-{month.zfill(2)}-{day.zfill(2)}"
    return "Unknown"


def article_record(article: dict[str, Any]) -> dict[str, Any]:
    citation = article.get("MedlineCitation", {})
    article_data = citation.get("Article", {})
    pmid = scalar_text(citation.get("PMID"))
    abstract_parts = article_data.get("Abstract", {}).get("AbstractText", [])
    abstract = " ".join(scalar_text(part) for part in abstract_parts).strip()
    mesh = []
    for heading in citation.get("MeshHeadingList", []):
        descriptor = scalar_text(heading.get("DescriptorName"))
        qualifiers = [scalar_text(value) for value in heading.get("QualifierName", [])]
        mesh.append(descriptor + (" / " + ", ".join(qualifiers) if qualifiers else ""))
    identifiers = {}
    for item in article.get("PubmedData", {}).get("ArticleIdList", []):
        id_type = str(getattr(item, "attributes", {}).get("IdType", "")).lower()
        identifiers[id_type] = scalar_text(item)
    authors = []
    for author in article_data.get("AuthorList", []):
        collective = scalar_text(author.get("CollectiveName"))
        if collective:
            authors.append(collective)
        else:
            name = " ".join(filter(None, [scalar_text(author.get("LastName")), scalar_text(author.get("Initials"))]))
            if name:
                authors.append(name)
    return {
        "pmid": pmid,
        "pmcid": identifiers.get("pmc", ""),
        "doi": identifiers.get("doi", ""),
        "published_date": journal_publication_date(article),
        "journal_publication_date": journal_publication_date(article),
        "electronic_publication_date": electronic_publication_date(article),
        "title": scalar_text(article_data.get("ArticleTitle")),
        "abstract": abstract,
        "mesh": mesh,
        "publication_types": [scalar_text(value) for value in article_data.get("PublicationTypeList", [])],
        "authors": authors,
        "journal": scalar_text(article_data.get("Journal", {}).get("Title")),
        "pubmed_url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else "",
    }


def book_article_record(article: dict[str, Any]) -> dict[str, Any]:
    """Parse PubmedBookArticle records, which are absent from PubmedArticle."""
    document = article.get("BookDocument", {})
    book = document.get("Book", {})
    pmid = scalar_text(document.get("PMID"))
    abstract = " ".join(
        scalar_text(part) for part in document.get("Abstract", {}).get("AbstractText", [])
    ).strip()
    authors = []
    for author_group in document.get("AuthorList", []):
        for author in author_group if isinstance(author_group, (list, tuple)) else [author_group]:
            collective = scalar_text(author.get("CollectiveName"))
            name = collective or " ".join(
                filter(None, [scalar_text(author.get("LastName")), scalar_text(author.get("Initials"))])
            )
            if name:
                authors.append(name)
    identifiers = {}
    for item in article.get("PubmedBookData", {}).get("ArticleIdList", []):
        id_type = str(getattr(item, "attributes", {}).get("IdType", "")).lower()
        identifiers[id_type] = scalar_text(item)
    pub_date = book.get("PubDate", {})
    year = scalar_text(pub_date.get("Year"))
    month = scalar_text(pub_date.get("Month"))
    day = scalar_text(pub_date.get("Day"))
    published = year or "Unknown"
    if year and month:
        published = f"{year}-{month.zfill(2)}-{(day or '01').zfill(2)}"
    return {
        "pmid": pmid,
        "pmcid": identifiers.get("pmc", ""),
        "doi": identifiers.get("doi", ""),
        "published_date": published,
        # NCBI book records can omit a chapter-level ArticleTitle while still
        # supplying the exact indexed title as BookTitle.  Preserve that
        # official title so a valid record never enters R2 with a blank title.
        "title": scalar_text(document.get("ArticleTitle"))
        or scalar_text(book.get("BookTitle")),
        "abstract": abstract,
        "mesh": [],
        "publication_types": [scalar_text(value) for value in document.get("PublicationType", [])],
        "authors": authors,
        "journal": scalar_text(book.get("BookTitle")),
        "pubmed_url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else "",
    }


def date_overlaps_window(value: str, start_date: str | None, end_date: str) -> bool:
    """Return whether a PubMed date, including year/month precision, overlaps."""
    match = re.fullmatch(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?", str(value or ""))
    if not match:
        # Preserve records with unknown dates for sensitive downstream screening.
        return True
    year = int(match.group(1))
    month = int(match.group(2) or 1)
    first = date(year, month, int(match.group(3) or 1))
    if match.group(3):
        last = first
    elif match.group(2):
        last = date(year, month, calendar.monthrange(year, month)[1])
    else:
        last = date(year, 12, 31)
    lower_matches = start_date is None or last >= date.fromisoformat(start_date)
    return lower_matches and first <= date.fromisoformat(end_date)


def select_in_window_publication_date(record: dict[str, Any], start_date: str | None, end_date: str) -> str | None:
    """Select the PubMed online or issue publication date falling in-window."""
    issue_date = record.get("journal_publication_date") or record.get("published_date")
    electronic_date = record.get("electronic_publication_date")
    if issue_date and issue_date != "Unknown" and date_overlaps_window(str(issue_date), start_date, end_date):
        return str(issue_date)
    if electronic_date and electronic_date != "Unknown" and date_overlaps_window(str(electronic_date), start_date, end_date):
        return str(electronic_date)
    # Unknown dates remain eligible for sensitive screening; known out-of-range
    # dates do not. PubmedBookArticle has no ArticleDate, preventing a 2026
    # contribution/update date from turning a 2012 book chapter into a new paper.
    if str(issue_date or "Unknown") == "Unknown" and str(electronic_date or "Unknown") == "Unknown":
        return "Unknown"
    return None


def _entrez_fetch_batch(
    pmids: list[str],
) -> tuple[dict[str, dict[str, Any]], int]:
    """Fetch and parse one PubMed batch, returning actual HTTP attempts."""
    request_count = 0
    if not pmids:
        return {}, request_count
    last_error: Exception | None = None
    public_retry_after_key_rejection = False
    # Four ordinary attempts plus one reserved slot for the sole public retry
    # that may follow a keyed HTTP 400.
    for attempt in range(5):
        attempted_api_key = str(Entrez.api_key or "") or None
        try:
            NCBI_RATE_LIMITER.wait()
            request_count += 1
            ncbi_resilience.wait_for_cooldown()
            attempted_api_key = ncbi_resilience.request_key(Entrez)
            with Entrez.efetch(api_key=attempted_api_key,
                db="pubmed", id=",".join(pmids), retmode="xml"
            ) as handle:
                payload = Entrez.read(handle)
            records: dict[str, dict[str, Any]] = {}
            for article in payload.get("PubmedArticle", []):
                parsed = article_record(article)
                if parsed["pmid"]:
                    records[parsed["pmid"]] = parsed
            for article in payload.get("PubmedBookArticle", []):
                parsed = book_article_record(article)
                if parsed["pmid"]:
                    records[parsed["pmid"]] = parsed
            return records, request_count
        except Exception as exc:  # pragma: no cover - network retry path
            last_error = exc
            if reject_invalid_ncbi_api_key(exc, attempted_api_key):
                public_retry_after_key_rejection = True
                continue
            if public_retry_after_key_rejection:
                break
            if not _retryable_ncbi_request_failure(exc) or attempt >= 3:
                break
            time.sleep(2 ** attempt)
    raise RuntimeError(
        "NCBI EFetch failed after "
        f"{request_count} request(s) for PMID batch {pmids[0]}-{pmids[-1]}: "
        f"{last_error}"
    )


def entrez_fetch(pmids: list[str]) -> tuple[dict[str, dict[str, Any]], int]:
    """Fetch PubMed metadata without checkpoints (used by metadata refresh)."""
    records: dict[str, dict[str, Any]] = {}
    request_count = 0
    for offset in range(0, len(pmids), PUBMED_EFETCH_BATCH_SIZE):
        batch_records, batch_requests = _entrez_fetch_batch(
            pmids[offset : offset + PUBMED_EFETCH_BATCH_SIZE]
        )
        records.update(batch_records)
        request_count += batch_requests
    requested = {str(pmid) for pmid in pmids}
    unexpected = set(records) - requested
    if unexpected:
        raise RuntimeError(
            "NCBI EFetch returned unexpected PMID(s): "
            + ", ".join(sorted(unexpected, key=int))
        )
    missing = requested - set(records)
    if missing:
        raise RuntimeError(
            "NCBI EFetch omitted requested PMID(s): "
            + ", ".join(sorted(missing, key=int))
        )
    return records, request_count


def normalized_efetch_pmids(pmids: Iterable[Any]) -> list[str]:
    """Return a stable numeric PMID order and reject ambiguous inputs."""
    normalized = [str(value).strip() for value in pmids]
    if any(not value.isdigit() for value in normalized):
        raise ValueError("PubMed EFetch checkpoints require numeric PMIDs")
    if len(set(normalized)) != len(normalized):
        raise ValueError("PubMed EFetch checkpoints require unique PMIDs")
    return sorted(normalized, key=int)


def efetch_pmid_fingerprint(
    pmids: Iterable[Any], *, batch_size: int = PUBMED_EFETCH_BATCH_SIZE
) -> str:
    """Identify the exact PMID set, batching, and EFetch checkpoint protocol."""
    if batch_size < 1:
        raise ValueError("PubMed EFetch batch_size must be positive")
    payload = json.dumps(
        {
            "efetch_protocol_version": EFETCH_PROGRESS_PROTOCOL_VERSION,
            "batch_size": batch_size,
            "pmids": normalized_efetch_pmids(pmids),
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _efetch_chunk_path(
    output_dir: Path, pmid_fingerprint: str, batch_index: int
) -> Path:
    return (
        output_dir
        / "discovery_efetch_batches"
        / pmid_fingerprint
        / f"batch_{batch_index:08d}.json"
    )


def _validated_efetch_chunk(
    path: Path,
    *,
    pmid_fingerprint: str,
    batch_index: int,
    requested_pmids: list[str],
) -> dict[str, Any] | None:
    """Load a complete matching batch; ignore stale or malformed chunks."""
    chunk = load_json(path, None)
    if not isinstance(chunk, dict):
        return None
    if (
        chunk.get("schema_version") != EFETCH_CHUNK_SCHEMA_VERSION
        or chunk.get("efetch_protocol_version")
        != EFETCH_PROGRESS_PROTOCOL_VERSION
        or chunk.get("pmid_fingerprint") != pmid_fingerprint
        or chunk.get("batch_index") != batch_index
        or chunk.get("requested_pmids") != requested_pmids
    ):
        return None
    records = chunk.get("records")
    missing_pmids = chunk.get("missing_pmids")
    request_count = chunk.get("request_count")
    if (
        not isinstance(records, dict)
        or not isinstance(missing_pmids, list)
        or isinstance(request_count, bool)
        or not isinstance(request_count, int)
        or request_count < 1
    ):
        return None
    if any(
        not isinstance(key, str)
        or key not in requested_pmids
        or not isinstance(record, dict)
        or str(record.get("pmid") or "") != key
        for key, record in records.items()
    ):
        return None
    expected_missing = [pmid for pmid in requested_pmids if pmid not in records]
    if missing_pmids != expected_missing:
        return None
    return chunk


def checkpointed_entrez_fetch(
    pmids: Iterable[Any],
    output_dir: Path,
    progress_packet: dict[str, Any],
    progress_path: Path,
    *,
    batch_size: int = PUBMED_EFETCH_BATCH_SIZE,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Fetch PubMed records in atomic chunks and resume completed EFetch work."""
    if progress_packet.get("schema_version") != DISCOVERY_PROGRESS_SCHEMA_VERSION:
        raise ValueError("EFetch checkpoint requires a current discovery envelope")
    normalized_pmids = normalized_efetch_pmids(pmids)
    pmid_fingerprint = efetch_pmid_fingerprint(
        normalized_pmids, batch_size=batch_size
    )
    batches = [
        normalized_pmids[offset : offset + batch_size]
        for offset in range(0, len(normalized_pmids), batch_size)
    ]
    completed: dict[int, dict[str, Any]] = {}
    records: dict[str, dict[str, Any]] = {}
    requests_total = 0

    # Scan the atomic chunks instead of trusting only the small manifest. This
    # recovers a batch if the process stopped after its chunk was renamed but
    # before discovery_progress.json was updated.
    for batch_index, batch in enumerate(batches):
        chunk = _validated_efetch_chunk(
            _efetch_chunk_path(output_dir, pmid_fingerprint, batch_index),
            pmid_fingerprint=pmid_fingerprint,
            batch_index=batch_index,
            requested_pmids=batch,
        )
        if chunk is None:
            continue
        completed[batch_index] = chunk
        records.update(chunk["records"])
        requests_total += int(chunk["request_count"])

    resumed_batches = len(completed)
    requests_this_run = 0
    executed_batches_this_run = 0

    def completed_missing_pmids() -> list[str]:
        return [
            pmid
            for batch_index in sorted(completed)
            for pmid in completed[batch_index]["missing_pmids"]
        ]

    def save_metadata_progress() -> None:
        progress_packet["updated_at"] = datetime.now().astimezone().isoformat()
        progress_packet["metadata_fetch"] = {
            "efetch_protocol_version": EFETCH_PROGRESS_PROTOCOL_VERSION,
            "pmid_fingerprint": pmid_fingerprint,
            "pmid_count": len(normalized_pmids),
            "batch_size": batch_size,
            "total_batches": len(batches),
            "completed_batches": sorted(completed),
            "records_retrieved": len(records),
            "missing_pmids": completed_missing_pmids(),
            "requests_total": requests_total,
            "chunk_directory": str(
                Path("discovery_efetch_batches") / pmid_fingerprint
            ),
        }
        save_json(progress_path, progress_packet)

    # Establish the EFetch fingerprint even before the first request. The
    # ESearch progress remains resumable if the first metadata request fails.
    save_metadata_progress()
    for batch_index, batch in enumerate(batches):
        if batch_index in completed:
            continue
        batch_records, batch_requests = _entrez_fetch_batch(batch)
        if batch_requests < 1:
            raise RuntimeError("NCBI EFetch returned an invalid request count")
        unexpected_pmids = set(batch_records) - set(batch)
        if unexpected_pmids:
            raise RuntimeError(
                "NCBI EFetch returned unexpected PMID(s): "
                + ", ".join(sorted(unexpected_pmids, key=int))
            )
        for pmid, record in batch_records.items():
            if not isinstance(record, dict) or str(record.get("pmid") or "") != pmid:
                raise RuntimeError(
                    f"NCBI EFetch returned an invalid record for PMID {pmid}"
                )
        batch_missing = [pmid for pmid in batch if pmid not in batch_records]
        chunk = {
            "schema_version": EFETCH_CHUNK_SCHEMA_VERSION,
            "efetch_protocol_version": EFETCH_PROGRESS_PROTOCOL_VERSION,
            "completed_at": datetime.now().astimezone().isoformat(),
            "pmid_fingerprint": pmid_fingerprint,
            "batch_index": batch_index,
            "requested_pmids": batch,
            "records": batch_records,
            "missing_pmids": batch_missing,
            "request_count": batch_requests,
        }
        # The large payload is durable before the compact manifest names it.
        save_json(
            _efetch_chunk_path(output_dir, pmid_fingerprint, batch_index),
            chunk,
        )
        completed[batch_index] = chunk
        records.update(batch_records)
        requests_total += batch_requests
        requests_this_run += batch_requests
        executed_batches_this_run += 1
        save_metadata_progress()

    stats = {
        "pmid_fingerprint": pmid_fingerprint,
        "total_batches": len(batches),
        "resumed_batches": resumed_batches,
        "executed_batches_this_run": executed_batches_this_run,
        "requests_total": requests_total,
        "requests_this_run": requests_this_run,
        "records_retrieved": len(records),
        "missing_pmids": completed_missing_pmids(),
    }
    return records, stats


def cleanup_efetch_checkpoint(output_dir: Path, pmid_fingerprint: str) -> None:
    """Remove current-run EFetch chunks after final artifacts are durable."""
    chunk_dir = output_dir / "discovery_efetch_batches" / pmid_fingerprint
    if not chunk_dir.is_dir():
        return
    for path in chunk_dir.glob("batch_*.json"):
        path.unlink()
    try:
        chunk_dir.rmdir()
    except OSError:
        return
    parent = chunk_dir.parent
    try:
        parent.rmdir()
    except OSError:
        pass


def write_protocol_artifacts(output_dir: Path) -> dict[str, str]:
    """Materialize the exact disease fetch list and screening criteria per run."""
    disease_path = output_dir / "disease_fetch_list.json"
    criteria_path = output_dir / "screening_criteria.txt"
    save_json(
        disease_path,
        {
            "schema_version": 1,
            "generated_at": datetime.now().astimezone().isoformat(),
            "scope_count": len(CANCER_QUERIES),
            "scopes": digestive_cancer_fetch_manifest(),
        },
    )
    protocol_source = REPO_ROOT / "SCREENING_PROTOCOL.md"
    criteria_path.parent.mkdir(parents=True, exist_ok=True)
    criteria_path.write_text(protocol_source.read_text(encoding="utf-8"), encoding="utf-8")
    return {
        "disease_fetch_list": str(disease_path),
        "screening_criteria": str(criteria_path),
    }


def discovery_job_key(exposure: str, cancer: str) -> str:
    return f"{exposure}|{cancer}"


def pmid_list_sha256(pmids: Iterable[Any]) -> str:
    """Digest a canonical numeric PMID list for durable audit integrity."""
    normalized = [str(value).strip() for value in pmids]
    if any(not value.isdigit() for value in normalized):
        raise ValueError("PMID audit digests require numeric IDs")
    canonical = sorted(set(normalized), key=int)
    payload = json.dumps(canonical, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def discovery_query_fingerprint(search_jobs: list[tuple[str, str, str]]) -> str:
    payload = json.dumps(
        {
            "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
            "page_size": ESEARCH_PAGE_SIZE,
            "pubmed_uid_limit": PUBMED_ESEARCH_UID_LIMIT,
            "fixed_period_anchor_year": FIXED_SEARCH_PERIOD_ANCHOR_YEAR,
            "fixed_period_years": FIXED_SEARCH_PERIOD_YEARS,
            "search_jobs": search_jobs,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def vocabulary_supersession_record_digest(record: Mapping[str, Any]) -> str:
    """Digest a supersession record without its self-referential digest field."""
    payload = {key: value for key, value in record.items() if key != "record_digest"}
    canonical = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validated_vocabulary_supersession(
    output_dir: Path,
    summary: Any,
    *,
    query_fingerprint: str,
) -> dict[str, Any] | None:
    """Validate an optional exact-query migration record before carrying it."""
    if summary is None:
        return None
    if not isinstance(summary, dict):
        raise RuntimeError("Discovery vocabulary supersession summary is malformed")
    manifest_name = summary.get("manifest_file")
    if manifest_name != "discovery_vocabulary_supersession.json":
        raise RuntimeError("Discovery vocabulary supersession path is not canonical")
    manifest = load_json(output_dir / manifest_name, None)
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != 1
        or manifest.get("new_query_fingerprint") != query_fingerprint
        or manifest.get("record_digest")
        != vocabulary_supersession_record_digest(manifest)
        or summary.get("record_digest") != manifest.get("record_digest")
        or summary.get("old_query_fingerprint")
        != manifest.get("old_query_fingerprint")
        or summary.get("new_query_fingerprint")
        != manifest.get("new_query_fingerprint")
    ):
        raise RuntimeError(
            "Discovery vocabulary supersession record is missing or tampered"
        )
    return dict(summary)


def validated_duplicate_summary(
    raw_occurrences: Any,
    raw_pmids: Any,
    raw_counts: Any,
    *,
    max_occurrences_per_pmid: int,
    allowed_pmids: set[str] | None = None,
) -> tuple[int, list[str], dict[str, int]] | None:
    """Validate canonical duplicate occurrence/list/count accounting."""
    if (
        type(raw_occurrences) is not int
        or raw_occurrences < 0
        or not isinstance(raw_pmids, list)
        or not isinstance(raw_counts, dict)
    ):
        return None
    duplicate_pmids = [str(pmid).strip() for pmid in raw_pmids]
    if (
        any(not pmid.isdigit() for pmid in duplicate_pmids)
        or len(set(duplicate_pmids)) != len(duplicate_pmids)
        or duplicate_pmids != sorted(duplicate_pmids, key=int)
    ):
        return None
    duplicate_counts: dict[str, int] = {}
    for raw_pmid, raw_count in raw_counts.items():
        pmid = str(raw_pmid).strip()
        if (
            not pmid.isdigit()
            or type(raw_count) is not int
            or raw_count < 2
            or raw_count > max_occurrences_per_pmid
            or pmid in duplicate_counts
        ):
            return None
        duplicate_counts[pmid] = raw_count
    duplicate_counts = {
        pmid: duplicate_counts[pmid]
        for pmid in sorted(duplicate_counts, key=int)
    }
    if (
        list(duplicate_counts) != duplicate_pmids
        or raw_occurrences
        != sum(count - 1 for count in duplicate_counts.values())
        or (
            allowed_pmids is not None
            and not set(duplicate_pmids).issubset(allowed_pmids)
        )
    ):
        return None
    return raw_occurrences, duplicate_pmids, duplicate_counts


def validated_search_period_audit(
    raw_periods: Any,
    expected_periods: list[dict[str, str]],
) -> list[dict[str, Any]] | None:
    """Validate exact fixed-period coverage and per-period request accounting."""
    if not isinstance(raw_periods, list) or len(raw_periods) != len(
        expected_periods
    ):
        return None
    validated: list[dict[str, Any]] = []
    for raw, expected in zip(raw_periods, expected_periods):
        if not isinstance(raw, dict) or any(
            raw.get(field) != expected[field]
            for field in ("period_label", "period_start", "period_end")
        ):
            return None
        if any(
            type(raw.get(field)) is not int
            for field in ("reported_count", "retrieved_count", "esearch_requests")
        ):
            return None
        reported_count = raw["reported_count"]
        retrieved_count = raw["retrieved_count"]
        request_count = raw["esearch_requests"]
        recursive_split = raw.get("recursive_split_required")
        if (
            reported_count < 0
            or retrieved_count != reported_count
            or request_count < 1
            or not isinstance(recursive_split, bool)
        ):
            return None
        normalized: dict[str, Any] = {
            **expected,
            "reported_count": reported_count,
            "retrieved_count": retrieved_count,
            "esearch_requests": request_count,
            "recursive_split_required": recursive_split,
        }
        recursive_windows = raw.get("recursive_windows")
        if recursive_split:
            if not isinstance(recursive_windows, list) or not recursive_windows:
                return None
            normalized_windows: list[dict[str, Any]] = []
            direct_requests = 0
            has_split_window = False
            for window in recursive_windows:
                if not isinstance(window, dict):
                    return None
                if any(
                    type(window.get(field)) is not int
                    for field in (
                        "reported_count",
                        "retrieved_count",
                        "direct_esearch_requests",
                    )
                ):
                    return None
                try:
                    window_start = date.fromisoformat(str(window.get("window_start")))
                    window_end = date.fromisoformat(str(window.get("window_end")))
                except (TypeError, ValueError):
                    return None
                window_reported = window["reported_count"]
                window_retrieved = window["retrieved_count"]
                window_requests = window["direct_esearch_requests"]
                split_required = window.get("split_required")
                if (
                    window_start > window_end
                    or window_start < date.fromisoformat(expected["period_start"])
                    or window_end > date.fromisoformat(expected["period_end"])
                    or window_reported < 0
                    or window_retrieved != window_reported
                    or window_requests < 1
                    or not isinstance(split_required, bool)
                ):
                    return None
                split_duplicate_fields = (
                    "child_window_reported_matches",
                    "cross_child_duplicate_occurrences",
                    "cross_child_duplicate_pmids",
                    "cross_child_duplicate_counts",
                )
                split_duplicate_summary: tuple[
                    int, list[str], dict[str, int]
                ] | None = None
                child_window_matches: int | None = None
                if split_required:
                    child_window_matches = window.get(
                        "child_window_reported_matches"
                    )
                    if type(child_window_matches) is not int:
                        return None
                    split_duplicate_summary = validated_duplicate_summary(
                        window.get("cross_child_duplicate_occurrences"),
                        window.get("cross_child_duplicate_pmids"),
                        window.get("cross_child_duplicate_counts"),
                        max_occurrences_per_pmid=2,
                    )
                    if (
                        split_duplicate_summary is None
                        or child_window_matches < window_reported
                        or split_duplicate_summary[0]
                        != child_window_matches - window_reported
                    ):
                        return None
                elif any(field in window for field in split_duplicate_fields):
                    return None
                direct_requests += window_requests
                has_split_window = has_split_window or split_required
                normalized_window = {
                    "window_start": window_start.isoformat(),
                    "window_end": window_end.isoformat(),
                    "reported_count": window_reported,
                    "retrieved_count": window_retrieved,
                    "direct_esearch_requests": window_requests,
                    "split_required": split_required,
                }
                if split_required:
                    assert child_window_matches is not None
                    assert split_duplicate_summary is not None
                    normalized_window.update(
                        {
                            "child_window_reported_matches": child_window_matches,
                            "cross_child_duplicate_occurrences": (
                                split_duplicate_summary[0]
                            ),
                            "cross_child_duplicate_pmids": (
                                split_duplicate_summary[1]
                            ),
                            "cross_child_duplicate_counts": (
                                split_duplicate_summary[2]
                            ),
                        }
                    )
                normalized_windows.append(normalized_window)
            windows_by_bounds = {
                (window["window_start"], window["window_end"]): window
                for window in normalized_windows
            }
            root_bounds = (expected["period_start"], expected["period_end"])
            root_window = windows_by_bounds.get(root_bounds)
            expected_bounds = {root_bounds}
            valid_tree = root_window is not None
            if root_window is not None and (
                int(root_window["reported_count"]) != reported_count
                or not root_window["split_required"]
            ):
                valid_tree = False
            for window in normalized_windows:
                if not window["split_required"]:
                    if int(window["reported_count"]) > PUBMED_ESEARCH_UID_LIMIT:
                        valid_tree = False
                    continue
                window_start = date.fromisoformat(window["window_start"])
                window_end = date.fromisoformat(window["window_end"])
                if (
                    int(window["reported_count"]) <= PUBMED_ESEARCH_UID_LIMIT
                    or window_start >= window_end
                ):
                    valid_tree = False
                    continue
                span_days = (window_end - window_start).days
                left_end = window_start + timedelta(days=span_days // 2)
                right_start = left_end + timedelta(days=1)
                left_bounds = (window_start.isoformat(), left_end.isoformat())
                right_bounds = (right_start.isoformat(), window_end.isoformat())
                expected_bounds.update((left_bounds, right_bounds))
                left = windows_by_bounds.get(left_bounds)
                right = windows_by_bounds.get(right_bounds)
                if (
                    left is None
                    or right is None
                    or window["child_window_reported_matches"]
                    != left["reported_count"] + right["reported_count"]
                    or window["cross_child_duplicate_occurrences"]
                    != window["child_window_reported_matches"]
                    - window["reported_count"]
                ):
                    valid_tree = False
            if (
                not has_split_window
                or direct_requests != request_count
                or len(windows_by_bounds) != len(normalized_windows)
                or set(windows_by_bounds) != expected_bounds
                or not valid_tree
            ):
                return None
            normalized["recursive_windows"] = normalized_windows
        elif recursive_windows not in (None, []):
            return None
        validated.append(normalized)
    return validated


def reusable_discovery_queries(
    raw_completed: Any,
    search_jobs: list[tuple[str, str, str]],
    fixed_search_periods: list[dict[str, str]],
) -> dict[str, dict[str, Any]]:
    """Keep only complete, internally consistent current-protocol searches."""
    if not isinstance(raw_completed, dict):
        return {}
    expected = {
        discovery_job_key(exposure, cancer): (exposure, cancer)
        for exposure, cancer, _ in search_jobs
    }
    reusable: dict[str, dict[str, Any]] = {}
    for key, value in raw_completed.items():
        if key not in expected or not isinstance(value, dict):
            continue
        exposure, cancer = expected[key]
        if value.get("exposure") != exposure or value.get("cancer") != cancer:
            continue
        pmids = value.get("pmids")
        if not isinstance(pmids, list):
            continue
        normalized_pmids = [str(pmid).strip() for pmid in pmids]
        if (
            any(not pmid.isdigit() for pmid in normalized_pmids)
            or len(set(normalized_pmids)) != len(normalized_pmids)
            or normalized_pmids != sorted(normalized_pmids, key=int)
        ):
            continue
        if any(
            type(value.get(field)) is not int
            for field in (
                "reported_count",
                "retrieved_count",
                "unique_pmid_count",
                "cross_period_duplicate_occurrences",
                "esearch_requests",
            )
        ):
            continue
        reported_count = value["reported_count"]
        retrieved_count = value["retrieved_count"]
        unique_pmid_count = value["unique_pmid_count"]
        duplicate_occurrences = value["cross_period_duplicate_occurrences"]
        esearch_requests = value["esearch_requests"]
        duplicate_summary = validated_duplicate_summary(
            duplicate_occurrences,
            value.get("cross_period_duplicate_pmids"),
            value.get("cross_period_duplicate_counts"),
            max_occurrences_per_pmid=len(fixed_search_periods),
            allowed_pmids=set(normalized_pmids),
        )
        if duplicate_summary is None:
            continue
        _, duplicate_pmids, duplicate_counts = duplicate_summary
        pmid_sha256 = str(value.get("pmid_sha256") or "")
        search_periods = validated_search_period_audit(
            value.get("search_periods"), fixed_search_periods
        )
        if (
            reported_count < 0
            or retrieved_count != reported_count
            or unique_pmid_count != len(normalized_pmids)
            or unique_pmid_count > reported_count
            or duplicate_occurrences != reported_count - unique_pmid_count
            or esearch_requests < 1
            or pmid_sha256 != pmid_list_sha256(normalized_pmids)
            or search_periods is None
            or sum(
                int(period["reported_count"]) for period in search_periods
            )
            != reported_count
            or sum(
                int(period["retrieved_count"]) for period in search_periods
            )
            != retrieved_count
            or sum(
                int(period["esearch_requests"]) for period in search_periods
            )
            != esearch_requests
        ):
            continue
        reusable[key] = {
            "exposure": exposure,
            "cancer": cancer,
            "pmids": normalized_pmids,
            "reported_count": reported_count,
            "retrieved_count": retrieved_count,
            "unique_pmid_count": unique_pmid_count,
            "cross_period_duplicate_occurrences": duplicate_occurrences,
            "cross_period_duplicate_pmids": duplicate_pmids,
            "cross_period_duplicate_counts": duplicate_counts,
            "esearch_requests": esearch_requests,
            "pmid_sha256": pmid_sha256,
            "search_periods": search_periods,
        }
    return reusable


def discovery_progress_is_reusable(
    packet: Any,
    *,
    start_date: str | None,
    end_date: str,
    exposures: list[str],
    cancer_types: list[str],
    fixed_search_periods: list[dict[str, str]],
    query_fingerprint: str,
) -> bool:
    """Require a complete current-protocol envelope before resuming searches."""
    return bool(
        isinstance(packet, dict)
        and packet.get("schema_version") == DISCOVERY_PROGRESS_SCHEMA_VERSION
        and packet.get("esearch_protocol_version") == ESEARCH_PROTOCOL_VERSION
        and packet.get("publication_date_start") == start_date
        and packet.get("publication_date_end") == end_date
        and packet.get("exposures") == exposures
        and packet.get("cancer_types") == cancer_types
        and packet.get("fixed_search_periods") == fixed_search_periods
        and packet.get("query_fingerprint") == query_fingerprint
        and isinstance(packet.get("completed_queries"), dict)
    )


def discover(
    start_date: str | None,
    end_date: str,
    output_dir: Path,
    requested_exposures: list[str] | None = None,
    rollup_vitamin_k: bool = False,
    catalog: str = "current",
    revision_aware: bool = False,
    revision_file: Path = EXPOSURE_REVISION_FILE,
) -> dict[str, Any]:
    protocol_artifacts = write_protocol_artifacts(output_dir)
    fixed_periods = fixed_pubmed_search_periods(
        date.fromisoformat(start_date or "0001-01-01"), date.fromisoformat(end_date)
    )
    fixed_period_manifest = pubmed_search_period_manifest(fixed_periods)
    period_artifact_path = output_dir / "pubmed_search_periods.json"
    save_json(
        period_artifact_path,
        {
            "schema_version": 1,
            "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
            "requested_start_date": start_date,
            "effective_start_date": start_date or "0001-01-01",
            "requested_end_date": end_date,
            "fixed_period_anchor_year": FIXED_SEARCH_PERIOD_ANCHOR_YEAR,
            "fixed_period_years": FIXED_SEARCH_PERIOD_YEARS,
            "period_count": len(fixed_period_manifest),
            "periods": fixed_period_manifest,
            "recursive_split_rule": (
                "Recursively bisect a fixed period by date whenever PubMed Count "
                f"exceeds {PUBMED_ESEARCH_UID_LIMIT:,}; verify exact unique-PMID "
                "counts at every window and audit any PMID overlap between "
                "adjacent child windows."
            ),
            "cross_period_duplicate_rule": (
                "Verify every fixed period independently, retain raw period-match "
                "totals for audit, then deduplicate PMID overlap across periods "
                "before metadata retrieval and screening. Duplicate occurrences "
                "count appearances after a PMID's first period occurrence."
            ),
        },
    )
    protocol_artifacts["pubmed_search_periods"] = str(period_artifact_path)
    if catalog == "current" and not revision_aware:
        # Keep the long-standing helper seam used by dry-runs and tests.
        all_terms_by_exposure = exposure_terms()
        catalog_entries = {
            name: {"catalog_source": "current"}
            for name in all_terms_by_exposure
        }
        all_exclusions_by_exposure = exposure_excluded_terms()
    else:
        catalog_entries = exposure_catalog(
            catalog,
            revision_aware=revision_aware,
            revision_file=revision_file,
        )
        all_terms_by_exposure = exposure_terms_from_catalog(catalog_entries)
        all_exclusions_by_exposure = exposure_excluded_terms_from_catalog(
            catalog_entries
        )
    terms_by_exposure = filter_exposure_terms(
        all_terms_by_exposure, requested_exposures
    )
    selected_entries = {
        name: catalog_entries[name] for name in terms_by_exposure
    }
    exclusions_by_exposure = {
        name: all_exclusions_by_exposure.get(name, []) for name in terms_by_exposure
    }
    catalog_source_by_exposure = {
        name: str(selected_entries[name].get("catalog_source") or "current")
        for name in terms_by_exposure
    }
    total_contexts = len(terms_by_exposure) * len(CANCER_QUERIES)
    started = time.time()

    search_jobs = build_search_jobs(
        terms_by_exposure, CANCER_QUERIES, exclusions_by_exposure
    )
    fixed_period_executions = len(search_jobs) * len(fixed_period_manifest)
    print(
        f"PubMed ESearch protocol {ESEARCH_PROTOCOL_VERSION}: "
        f"{len(search_jobs):,} exposure-scope queries x "
        f"{len(fixed_period_manifest)} fixed periods = "
        f"{fixed_period_executions:,} minimum period requests before paging, "
        "splitting, or retries.",
        flush=True,
    )
    query_fingerprint = discovery_query_fingerprint(search_jobs)
    progress_path = output_dir / "discovery_progress.json"
    progress_packet = load_json(progress_path, {})
    progress_is_reusable = discovery_progress_is_reusable(
        progress_packet,
        start_date=start_date,
        end_date=end_date,
        exposures=list(terms_by_exposure),
        cancer_types=list(CANCER_QUERIES),
        fixed_search_periods=fixed_period_manifest,
        query_fingerprint=query_fingerprint,
    )
    vocabulary_supersession = validated_vocabulary_supersession(
        output_dir,
        progress_packet.get("vocabulary_supersession")
        if progress_is_reusable
        else None,
        query_fingerprint=query_fingerprint,
    )
    if vocabulary_supersession is not None:
        protocol_artifacts["discovery_vocabulary_supersession"] = str(
            output_dir / vocabulary_supersession["manifest_file"]
        )
    if progress_packet and not progress_is_reusable:
        print(
            "Ignoring incompatible discovery progress and restarting ESearch "
            f"with schema {DISCOVERY_PROGRESS_SCHEMA_VERSION}/protocol "
            f"{ESEARCH_PROTOCOL_VERSION}; legacy single-page results are not reusable.",
            flush=True,
        )
    completed_queries: dict[str, dict[str, Any]] = (
        reusable_discovery_queries(
            progress_packet["completed_queries"],
            search_jobs,
            fixed_period_manifest,
        )
        if progress_is_reusable
        else {}
    )
    if progress_is_reusable:
        discarded_queries = len(progress_packet["completed_queries"]) - len(
            completed_queries
        )
        if discarded_queries:
            print(
                f"Re-running {discarded_queries} malformed or incomplete ESearch "
                "checkpoint entries.",
                flush=True,
            )
    metadata_fetch_progress = (
        progress_packet.get("metadata_fetch")
        if progress_is_reusable
        and isinstance(progress_packet.get("metadata_fetch"), dict)
        else None
    )

    api_key_status = configure_entrez()
    prior_direct_contexts = (
        included_direct_contexts(terms_by_exposure, CANCER_QUERIES)
        if revision_aware
        else set()
    )
    # A revision-aware run is an authoritative all-history replacement.  Do
    # not suppress a PMID merely because an older screening run saved it; seed
    # every prior direct row into the fresh screening universe below instead.
    known_contexts = set() if revision_aware else saved_contexts()
    contexts_by_pmid: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for value in completed_queries.values():
        exposure = str(value.get("exposure") or "")
        cancer = str(value.get("cancer") or "")
        if not exposure or not cancer:
            continue
        for pmid in value.get("pmids", []):
            add_candidate_context(
                contexts_by_pmid,
                known_contexts,
                str(pmid),
                exposure,
                cancer,
                rollup_vitamin_k=rollup_vitamin_k,
            )

    resumed_queries = len(completed_queries)
    pending_jobs = [
        job
        for job in search_jobs
        if discovery_job_key(job[0], job[1]) not in completed_queries
    ]
    queries_this_run = 0
    esearch_requests_this_run = 0

    def save_discovery_progress() -> dict[str, Any]:
        packet: dict[str, Any] = {
            "schema_version": DISCOVERY_PROGRESS_SCHEMA_VERSION,
            "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
            "updated_at": datetime.now().astimezone().isoformat(),
            "publication_date_start": start_date,
            "publication_date_end": end_date,
            "exposures": list(terms_by_exposure),
            "selected_exposures": list(terms_by_exposure),
            "catalog": catalog,
            "catalog_sources": catalog_source_by_exposure,
            "revision_aware": bool(revision_aware),
            "rollup_vitamin_k": bool(rollup_vitamin_k),
            "cancer_types": list(CANCER_QUERIES),
            "fixed_search_periods": fixed_period_manifest,
            "query_fingerprint": query_fingerprint,
            "completed_queries": completed_queries,
        }
        if metadata_fetch_progress is not None:
            packet["metadata_fetch"] = metadata_fetch_progress
        if vocabulary_supersession is not None:
            packet["vocabulary_supersession"] = vocabulary_supersession
        save_json(progress_path, packet)
        return packet

    def run_search(
        job: tuple[str, str, str],
    ) -> tuple[str, str, list[str], int, dict[str, Any]]:
        exposure, cancer, query = job
        found_pmids, request_count, search_audit = entrez_search(
            query, start_date, end_date
        )
        return exposure, cancer, found_pmids, request_count, search_audit

    # The shared limiter spaces all request starts; workers overlap only network
    # latency and cannot burst past keyed or public NCBI limits. Eight workers
    # keep the keyed endpoint busy despite ordinary response latency while the
    # limiter still falls back to public-endpoint spacing when needed.
    try:
        for _, result in bounded_thread_results(
            pending_jobs, run_search, max_workers=8
        ):
            exposure, cancer, found_pmids, request_count, search_audit = result
            canonical_pmids = sorted(set(found_pmids), key=int)
            numeric_audit_fields = (
                "total_period_reported_matches",
                "total_period_retrieved_matches",
                "unique_pmid_count",
                "cross_period_duplicate_occurrences",
            )
            if (
                not isinstance(search_audit, dict)
                or type(request_count) is not int
                or any(
                    type(search_audit.get(field)) is not int
                    for field in numeric_audit_fields
                )
            ):
                raise RuntimeError("ESearch returned a malformed numeric audit")
            completed_entry = {
                "exposure": exposure,
                "cancer": cancer,
                "pmids": canonical_pmids,
                "reported_count": search_audit[
                    "total_period_reported_matches"
                ],
                "retrieved_count": search_audit[
                    "total_period_retrieved_matches"
                ],
                "unique_pmid_count": search_audit["unique_pmid_count"],
                "cross_period_duplicate_occurrences": search_audit[
                    "cross_period_duplicate_occurrences"
                ],
                "cross_period_duplicate_pmids": search_audit.get(
                    "cross_period_duplicate_pmids"
                ),
                "cross_period_duplicate_counts": search_audit.get(
                    "cross_period_duplicate_counts"
                ),
                "esearch_requests": request_count,
                "pmid_sha256": pmid_list_sha256(canonical_pmids),
                "search_periods": search_audit.get("search_periods"),
            }
            job_key = discovery_job_key(exposure, cancer)
            validated_entry = reusable_discovery_queries(
                {job_key: completed_entry},
                [(exposure, cancer, "")],
                fixed_period_manifest,
            ).get(job_key)
            if validated_entry is None:
                raise RuntimeError(
                    "ESearch PMID, fixed-period, duplicate, or request audit did "
                    "not reconcile; refusing to checkpoint the query"
                )
            completed_queries[job_key] = validated_entry
            for pmid in canonical_pmids:
                add_candidate_context(
                    contexts_by_pmid,
                    known_contexts,
                    pmid,
                    exposure,
                    cancer,
                    rollup_vitamin_k=rollup_vitamin_k,
                )
            queries_this_run += 1
            esearch_requests_this_run += request_count
            completed_count = len(completed_queries)
            if queries_this_run % 10 == 0 or completed_count == total_contexts:
                save_discovery_progress()
            if completed_count % 75 == 0 or completed_count == total_contexts:
                print(
                    f"Discovery progress: {completed_count}/{total_contexts} exposure-cancer searches; "
                    f"{len(contexts_by_pmid)} unique unsaved PMIDs",
                    flush=True,
                )
    finally:
        if len(completed_queries) < total_contexts:
            save_discovery_progress()

    for pmid, exposure, cancer in prior_direct_contexts:
        contexts_by_pmid[pmid].add((exposure, cancer))

    redundant_parent_context_omissions = dedupe_parent_search_contexts(
        contexts_by_pmid
    )
    redundant_parent_audit_path = (
        output_dir / "redundant_parent_context_omissions.json"
    )
    save_json(
        redundant_parent_audit_path,
        {
            "schema_version": 1,
            "created_at": datetime.now().astimezone().isoformat(),
            "redundant_parent_contexts_omitted": len(
                redundant_parent_context_omissions
            ),
            "records": redundant_parent_context_omissions,
        },
    )
    protocol_artifacts["redundant_parent_context_omissions"] = str(
        redundant_parent_audit_path
    )
    pmids = sorted(contexts_by_pmid, key=lambda value: int(value))
    esearch_audit_path = output_dir / "esearch_audit.json"
    esearch_request_total = sum(
        int(value.get("esearch_requests") or 0)
        for value in completed_queries.values()
    )
    esearch_match_totals = {
        "total_period_reported_matches": sum(
            value["reported_count"] for value in completed_queries.values()
        ),
        "total_period_retrieved_matches": sum(
            value["retrieved_count"] for value in completed_queries.values()
        ),
        "sum_query_unique_pmids": sum(
            value["unique_pmid_count"] for value in completed_queries.values()
        ),
    }
    queries_with_cross_period_duplicates = sum(
        int(value.get("cross_period_duplicate_occurrences") or 0) > 0
        for value in completed_queries.values()
    )
    cross_period_duplicate_occurrences = sum(
        int(value.get("cross_period_duplicate_occurrences") or 0)
        for value in completed_queries.values()
    )
    cross_period_duplicate_pmids = sorted(
        {
            str(pmid)
            for value in completed_queries.values()
            for pmid in value.get("cross_period_duplicate_pmids", [])
        },
        key=int,
    )
    cross_period_duplicate_summary = {
        "queries_with_duplicates": queries_with_cross_period_duplicates,
        "duplicate_occurrences": cross_period_duplicate_occurrences,
        "duplicate_pmids": cross_period_duplicate_pmids,
    }
    save_json(
        esearch_audit_path,
        {
            "schema_version": 1,
            "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
            "created_at": datetime.now().astimezone().isoformat(),
            "publication_date_start": start_date,
            "publication_date_end": end_date,
            "selected_exposures": list(terms_by_exposure),
            "catalog": catalog,
            "catalog_sources": catalog_source_by_exposure,
            "revision_aware": bool(revision_aware),
            "rollup_vitamin_k": bool(rollup_vitamin_k),
            "fixed_search_periods": fixed_period_manifest,
            "logical_exposure_scope_queries": len(completed_queries),
            "fixed_period_executions_expected": fixed_period_executions,
            "actual_esearch_requests": esearch_request_total,
            "match_totals": esearch_match_totals,
            "cross_period_duplicates": cross_period_duplicate_summary,
            "queries": {
                key: {
                    field: value
                    for field, value in completed.items()
                    if field != "pmids"
                }
                for key, completed in completed_queries.items()
            },
        },
    )
    protocol_artifacts["esearch_audit"] = str(esearch_audit_path)
    # Persist the complete ESearch envelope before metadata begins. EFetch then
    # updates this same packet after every durable PMID batch.
    current_progress_packet = save_discovery_progress()
    articles, fetch_stats = checkpointed_entrez_fetch(
        pmids,
        output_dir,
        current_progress_packet,
        progress_path,
    )
    missing_efetch_pmids = sorted(
        set(pmids).difference(articles), key=int
    )
    if missing_efetch_pmids or fetch_stats.get("missing_pmids"):
        raise RuntimeError(
            "NCBI EFetch omitted requested PMID(s); discovery remains "
            "checkpointed and no candidate packet was written: "
            + ", ".join(missing_efetch_pmids or fetch_stats["missing_pmids"])
        )
    fetch_requests = int(fetch_stats["requests_total"])
    candidate_records = []
    out_of_window = []
    for pmid in pmids:
        record = articles.get(pmid, {"pmid": pmid})
        record["candidate_contexts"] = [
            {
                "exposure": exposure,
                "cancer": cancer,
                "outcome": "Incidence",
                "catalog_source": catalog_source_by_exposure.get(exposure, "current"),
                "direct_search_context": True,
                "included_source_context": (
                    pmid, exposure, cancer
                ) in prior_direct_contexts,
            }
            for exposure, cancer in sorted(contexts_by_pmid[pmid])
        ]
        selected_date = select_in_window_publication_date(record, start_date, end_date)
        has_prior_direct_context = any(
            (pmid, exposure, cancer) in prior_direct_contexts
            for exposure, cancer in contexts_by_pmid[pmid]
        )
        if selected_date is None and not has_prior_direct_context:
            out_of_window.append(record)
            continue
        record["published_date"] = selected_date or (
            record.get("journal_publication_date")
            or record.get("electronic_publication_date")
            or record.get("published_date")
            or "Unknown"
        )
        if selected_date is None and has_prior_direct_context:
            record["prior_direct_context_outside_window"] = True
        candidate_records.append(record)

    packet = {
        "schema_version": 1,
        "created_at": datetime.now().astimezone().isoformat(),
        "publication_date_start": start_date,
        "publication_date_end": end_date,
        "listed_exposures": len(terms_by_exposure),
        "exposures": list(terms_by_exposure),
        "selected_exposures": list(terms_by_exposure),
        "catalog": catalog,
        "catalog_sources": catalog_source_by_exposure,
        "revision_aware": bool(revision_aware),
        "rollup_vitamin_k": bool(rollup_vitamin_k),
        "cancer_types": list(CANCER_QUERIES),
        "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
        "fixed_search_periods": fixed_period_manifest,
        "fixed_period_executions_expected": fixed_period_executions,
        "esearch_match_totals": esearch_match_totals,
        "cross_period_duplicates": cross_period_duplicate_summary,
        "protocol_artifacts": protocol_artifacts,
        "vocabulary_supersession": vocabulary_supersession,
        "saved_contexts_omitted": len(known_contexts),
        "included_direct_contexts_seeded": len(prior_direct_contexts),
        "redundant_parent_contexts_omitted": len(
            redundant_parent_context_omissions
        ),
        "redundant_parent_context_omissions": redundant_parent_context_omissions,
        "ncbi_api_key_status": api_key_status,
        "discovery_resumed_queries": resumed_queries,
        "esearch_executed_this_run": queries_this_run,
        "esearch_requests_this_run": esearch_requests_this_run,
        "efetch_resumed_batches": int(fetch_stats["resumed_batches"]),
        "efetch_executed_this_run": int(
            fetch_stats["executed_batches_this_run"]
        ),
        "efetch_requests_this_run": int(fetch_stats["requests_this_run"]),
        "efetch_missing_pmids": len(fetch_stats["missing_pmids"]),
        "ncbi_requests": {
            "esearch": esearch_request_total,
            "efetch": fetch_requests,
            "total": esearch_request_total + fetch_requests,
        },
        "candidate_pmids": len(candidate_records),
        "candidate_contexts": sum(len(item["candidate_contexts"]) for item in candidate_records),
        "postfetch_out_of_window_omitted": len(out_of_window),
        "elapsed_seconds": round(time.time() - started, 1),
        "articles": candidate_records,
    }
    save_json(output_dir / "candidates.json", packet)
    save_json(
        output_dir / "out_of_window_records.json",
        {"count": len(out_of_window), "records": out_of_window},
    )
    write_run_cost_report(output_dir)
    if progress_path.exists():
        progress_path.unlink()
    cleanup_efetch_checkpoint(output_dir, str(fetch_stats["pmid_fingerprint"]))
    print(json.dumps({key: value for key, value in packet.items() if key != "articles"}, indent=2))
    return packet


POST_DISCOVERY_SCREENING_ARTIFACTS = (
    "first_screen.json",
    "first_screen_progress.json",
    "first_screen_errors.json",
    "second_screen.json",
    "second_screen_progress.json",
    "second_screen_errors.json",
    "full_text_review.json",
    "full_text_review_progress.json",
    "full_text_review_errors.json",
    "full_text_retrieval_failures.json",
    "final_screening.json",
    "exclusions.json",
    "hierarchy_memberships.json",
    "duplicate_sample_effect_audit.json",
    "applied_changes.json",
    "revision_authoritative_rebuild.json",
    "full_text_manual_exclusions.json",
    "final_manual_exclusions.json",
    "poolability_adjudications.json",
)


def existing_post_discovery_screening_artifacts(output_dir: Path) -> list[Path]:
    artifacts = [
        output_dir / name
        for name in POST_DISCOVERY_SCREENING_ARTIFACTS
        if (output_dir / name).exists()
    ]
    full_text_dir = output_dir / "full_text"
    if full_text_dir.exists():
        artifacts.append(full_text_dir)
    return artifacts


def refresh_candidate_metadata(output_dir: Path) -> dict[str, Any]:
    """Refresh cached PubMed metadata without repeating discovery or LLM calls."""
    path = output_dir / "candidates.json"
    packet = load_json(path, {})
    screening_artifacts = existing_post_discovery_screening_artifacts(output_dir)
    if screening_artifacts:
        names = ", ".join(sorted(path.name for path in screening_artifacts))
        raise RuntimeError(
            "Candidate metadata cannot be refreshed after screening has begun "
            f"({names}); create a new discovery generation and perform a full rescreen"
        )
    configure_entrez(
        validate_api_key=packet.get("run_mode") != "included_reclassification"
    )
    articles = list(packet.get("articles", []))
    # A refresh may be correcting an earlier date-selection rule, so include
    # records previously parked as out-of-window rather than losing them.
    prior_out = load_json(output_dir / "out_of_window_records.json", {}).get("records", [])
    by_pmid = {str(item.get("pmid")): item for item in articles + list(prior_out)}
    articles = list(by_pmid.values())
    if not articles:
        raise RuntimeError(f"No candidates found in {path}")
    contexts = {
        str(item.get("pmid")): item.get("candidate_contexts", []) for item in articles
    }
    refreshed, requests = entrez_fetch(sorted(contexts, key=int))
    retained = []
    out_of_window = []
    start_date = packet["publication_date_start"]
    end_date = packet["publication_date_end"]
    for pmid, candidate_contexts in contexts.items():
        record = refreshed.get(pmid, next(item for item in articles if str(item.get("pmid")) == pmid))
        record["candidate_contexts"] = candidate_contexts
        selected_date = select_in_window_publication_date(record, start_date, end_date)
        if selected_date is not None:
            record["published_date"] = selected_date
            retained.append(record)
        else:
            out_of_window.append(record)
    retained.sort(key=lambda item: int(item.get("pmid") or 0))
    packet["articles"] = retained
    packet["candidate_pmids"] = len(retained)
    packet["candidate_contexts"] = sum(len(item.get("candidate_contexts", [])) for item in retained)
    packet["postfetch_out_of_window_omitted"] = len(out_of_window)
    packet["metadata_refreshed_at"] = datetime.now().astimezone().isoformat()
    packet.setdefault("ncbi_requests", {})["metadata_refresh_efetch"] = requests
    packet["ncbi_requests"]["total"] = sum(
        int(value) for key, value in packet["ncbi_requests"].items() if key != "total"
    )
    save_json(path, packet)
    save_json(
        output_dir / "out_of_window_records.json",
        {"count": len(out_of_window), "records": out_of_window},
    )

    valid_pmids = {str(item.get("pmid")) for item in retained}
    article_by_pmid = {str(item.get("pmid")): item for item in retained}
    for filename in ("first_screen.json", "second_screen.json"):
        packet_path = output_dir / filename
        screen = load_json(packet_path, {})
        if not screen:
            continue
        screen["results"] = [
            item for item in screen.get("results", [])
            if str(item.get("pmid") or str(item.get("context_id", "")).split("|", 1)[0]) in valid_pmids
        ]
        if filename == "second_screen.json":
            for item in screen["results"]:
                article = article_by_pmid.get(str(item.get("pmid")), {})
                for key in ("pmcid", "published_date", "title", "authors", "journal", "pubmed_url"):
                    item[key] = article.get(key) or ("" if key != "authors" else [])
        if filename == "first_screen.json":
            screen["source_contexts"] = packet["candidate_contexts"]
            screen["pass"] = sum(item.get("decision") == "PASS" for item in screen["results"])
            screen["fail"] = sum(item.get("decision") == "FAIL" for item in screen["results"])
        else:
            screen["source_first_screen_pass"] = sum(
                item.get("decision") == "PASS"
                for item in load_json(output_dir / "first_screen.json", {}).get("results", [])
            )
            screen["include"] = sum(item.get("eligibility") == "INCLUDE" for item in screen["results"])
            screen["exclude"] = sum(item.get("eligibility") == "EXCLUDE" for item in screen["results"])
            screen["needs_full_text"] = sum(bool(item.get("needs_full_text")) for item in screen["results"])
            screen["pmcid_full_text_candidates"] = sum(
                bool(item.get("needs_full_text")) and bool(item.get("pmcid")) for item in screen["results"]
            )
        save_json(packet_path, screen)
    write_run_cost_report(output_dir)
    print(f"Refreshed {len(retained)} candidate records with {requests} NCBI EFetch calls; omitted {len(out_of_window)} truly out-of-window records.")
    return packet


def context_id(pmid: str, exposure: str, cancer: str) -> str:
    return f"{pmid}|{exposure}|{cancer}"


def screening_job_location(
    stage: str,
    job: Any,
    error: Exception,
    deferred_pass: int,
) -> dict[str, Any]:
    """Describe a failed paid job without storing article text or credentials."""
    batch_number: int | None = None
    pmids: set[str] = set()
    pmcids: set[str] = set()
    cancers: set[str] = set()
    context_ids: set[str] = set()

    if stage in {"first", "second"}:
        batch_number, exposure, article_batch = job
        for article, contexts in article_batch:
            pmid = str(article.get("pmid") or "")
            pmcid = str(article.get("pmcid") or "")
            if pmid:
                pmids.add(pmid)
            if pmcid:
                pmcids.add(pmcid)
            for item in contexts:
                cancer = str(item.get("cancer") or "")
                cancers.add(cancer)
                context_ids.add(
                    context_id(pmid, str(item.get("exposure") or exposure), cancer)
                )
    elif stage == "full_text":
        pmcid, exposure, contexts = job
        if pmcid:
            pmcids.add(str(pmcid))
        for item in contexts:
            pmid = str(item.get("pmid") or "")
            if pmid:
                pmids.add(pmid)
            cancer = str(item.get("cancer") or "")
            cancers.add(cancer)
            cid = str(item.get("context_id") or "")
            if cid:
                context_ids.add(cid)
    else:
        raise ValueError(f"Unknown screening stage: {stage}")

    failed_context_ids = list(getattr(error, "failed_context_ids", ()) or ())
    stable_targets = sorted(failed_context_ids or context_ids)
    batch_id = hashlib.sha256("\n".join(stable_targets).encode("utf-8")).hexdigest()[:16]
    message = re.sub(r"\s+", " ", str(error)).strip()[:1000]
    return {
        "failure_id": f"{stage}-{batch_id}-pass-{deferred_pass}",
        "stage": stage,
        "status": "unresolved",
        "failed_at": datetime.now().astimezone().isoformat(),
        "deferred_pass": deferred_pass,
        "batch_number_this_run": batch_number,
        "exposure": str(exposure),
        "pmids": sorted(pmids),
        "pmcids": sorted(pmcids),
        "cancers": sorted(cancers),
        "context_ids": sorted(context_ids),
        "failed_context_ids": sorted(failed_context_ids),
        "error_type": type(error).__name__,
        "error": message,
    }


def record_screening_failure(
    path: Path,
    stage: str,
    job: Any,
    error: Exception,
    deferred_pass: int,
    *,
    input_digest: str | None = None,
) -> dict[str, Any]:
    """Append one auditable failed-job event and return the current packet."""
    packet = load_json(path, {})
    second_lineage_matches = bool(
        stage != "second"
        or (
            input_digest
            and packet.get("input_digest") == input_digest
            and packet.get("stage_protocol_version")
            == SECOND_SCREEN_STAGE_PROTOCOL_VERSION
            and packet.get("api_style") == SECOND_SCREEN_API_STYLE
            and packet.get("response_schema_digest")
            == second_screen_response_schema_digest()
        )
    )
    if (
        packet.get("schema_version") != 1
        or packet.get("protocol_version") != SCREENING_PROTOCOL_VERSION
        or packet.get("stage") != stage
        or not second_lineage_matches
    ):
        packet = {
            "schema_version": 1,
            "protocol_version": SCREENING_PROTOCOL_VERSION,
            "stage": stage,
            "failures": [],
        }
        if stage == "second":
            if not input_digest:
                raise ValueError("Second-screen failure audit requires input lineage")
            packet.update(
                {
                    "stage_protocol_version": SECOND_SCREEN_STAGE_PROTOCOL_VERSION,
                    "api_style": SECOND_SCREEN_API_STYLE,
                    "structured_output_version": (
                        SECOND_SCREEN_STRUCTURED_OUTPUT_VERSION
                    ),
                    "input_digest": input_digest,
                    "response_schema_digest": second_screen_response_schema_digest(),
                }
            )
    packet.setdefault("failures", []).append(
        screening_job_location(stage, job, error, deferred_pass)
    )
    packet["updated_at"] = datetime.now().astimezone().isoformat()
    packet["unresolved_count"] = sum(
        item.get("status") == "unresolved" for item in packet["failures"]
    )
    save_json(path, packet)
    return packet


def resolve_screening_failures(
    path: Path,
    stage: str,
    results_by_context: Mapping[str, Any],
    *,
    input_digest: str | None = None,
) -> dict[str, Any]:
    """Mark prior failure events resolved once all affected contexts are saved."""
    packet = load_json(path, {})
    second_lineage_matches = bool(
        stage != "second"
        or (
            input_digest
            and packet.get("input_digest") == input_digest
            and packet.get("stage_protocol_version")
            == SECOND_SCREEN_STAGE_PROTOCOL_VERSION
            and packet.get("api_style") == SECOND_SCREEN_API_STYLE
            and packet.get("response_schema_digest")
            == second_screen_response_schema_digest()
        )
    )
    if (
        packet.get("stage") != stage
        or not isinstance(packet.get("failures"), list)
        or not second_lineage_matches
    ):
        empty = {
            "schema_version": 1,
            "protocol_version": SCREENING_PROTOCOL_VERSION,
            "stage": stage,
            "failures": [],
            "unresolved_count": 0,
        }
        if stage == "second":
            if not input_digest:
                raise ValueError("Second-screen failure audit requires input lineage")
            empty.update(
                {
                    "stage_protocol_version": SECOND_SCREEN_STAGE_PROTOCOL_VERSION,
                    "api_style": SECOND_SCREEN_API_STYLE,
                    "structured_output_version": (
                        SECOND_SCREEN_STRUCTURED_OUTPUT_VERSION
                    ),
                    "input_digest": input_digest,
                    "response_schema_digest": second_screen_response_schema_digest(),
                }
            )
        return empty
    changed = False
    resolved_at = datetime.now().astimezone().isoformat()
    for item in packet["failures"]:
        if item.get("status") != "unresolved":
            continue
        targets = item.get("failed_context_ids") or item.get("context_ids") or []
        if targets and all(str(cid) in results_by_context for cid in targets):
            item["status"] = "resolved"
            item["resolved_at"] = resolved_at
            changed = True
    unresolved_count = sum(
        item.get("status") == "unresolved" for item in packet["failures"]
    )
    if changed or packet.get("unresolved_count") != unresolved_count:
        packet["updated_at"] = resolved_at
        packet["unresolved_count"] = unresolved_count
        save_json(path, packet)
    return packet


def exposure_homogeneous_batches(
    article_context_pairs: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    batch_size: int,
) -> list[tuple[str, list[tuple[dict[str, Any], list[dict[str, Any]]]]]]:
    """Group model calls by exposure for exact cost attribution."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    grouped: dict[str, list[tuple[dict[str, Any], list[dict[str, Any]]]]] = (
        defaultdict(list)
    )
    for article, contexts in article_context_pairs:
        contexts_by_exposure: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for context in contexts:
            contexts_by_exposure[str(context["exposure"])].append(context)
        for exposure, exposure_contexts in contexts_by_exposure.items():
            grouped[exposure].append((article, exposure_contexts))

    catalog_order = {
        exposure: index for index, exposure in enumerate(exposure_terms())
    }
    batches = []
    for exposure in sorted(
        grouped,
        key=lambda value: (catalog_order.get(value, len(catalog_order)), value.casefold()),
    ):
        articles = grouped[exposure]
        batches.extend(
            (exposure, articles[offset : offset + batch_size])
            for offset in range(0, len(articles), batch_size)
        )
    return batches


def first_screen(
    output_dir: Path,
    batch_size: int = FIRST_SCREEN_DEFAULT_BATCH_SIZE,
    force: bool = False,
) -> dict[str, Any]:
    output_path = output_dir / "first_screen.json"
    progress_path = output_dir / "first_screen_progress.json"
    failure_path = output_dir / "first_screen_errors.json"
    load_runtime_environment()
    model_name = configured_screening_model("first")
    candidates = load_json(output_dir / "candidates.json", {})
    candidates_sha256 = artifact_sha256(output_dir / "candidates.json")
    canonical_candidates = candidate_context_map(candidates)
    input_digest = stage_input_digest(
        "first", model_name, {"candidates_sha256": candidates_sha256}
    )
    articles = candidates.get("articles", [])
    if not articles:
        existing_empty = {} if force else load_json(output_path, {})
        if existing_empty:
            if (
                existing_empty.get("input_digest") != input_digest
                or existing_empty.get("source_candidates_sha256")
                != candidates_sha256
            ):
                raise RuntimeError(
                    "Stale empty first-screen packet belongs to another generation"
                )
            validate_first_screen_packet(candidates, existing_empty)
            write_run_cost_report(output_dir)
            return existing_empty
        packet = {
            "schema_version": 1,
            "protocol_version": SCREENING_PROTOCOL_VERSION,
            "model": model_name,
            "input_digest": input_digest,
            "source_candidates_sha256": candidates_sha256,
            "created_at": datetime.now().astimezone().isoformat(),
            "source_candidates": 0,
            "source_contexts": 0,
            "pass": 0,
            "fail": 0,
            "usage": empty_stage_usage("first"),
            "results": [],
        }
        seal_stage_packet(
            packet,
            stage="first",
            results=[],
            expected_context_ids=(),
        )
        save_json(output_path, packet)
        write_run_cost_report(output_dir)
        print("No unsaved PubMed candidates were found; first screen is empty.")
        return packet

    expected_context_ids = set(canonical_candidates)
    existing_packet = {} if force else load_json(output_path, {})
    existing_lineage_matches = bool(
        existing_packet
        and existing_packet.get("input_digest") == input_digest
        and existing_packet.get("source_candidates_sha256") == candidates_sha256
    )
    if existing_lineage_matches:
        if not screen_packet_is_reusable(existing_packet, "first"):
            raise RuntimeError("Current-generation first-screen packet is invalid")
        validate_first_screen_packet(
            candidates,
            existing_packet,
            allow_legacy_active_r1=True,
        )
    if not existing_lineage_matches:
        if existing_packet:
            raise RuntimeError(
                "Stale first-screen packet belongs to a different discovery "
                "generation; use a new output directory or explicit --force"
            )
        existing_packet = {}
    existing_results = {
        item["context_id"]: item for item in existing_packet.get("results", [])
        if item.get("context_id") in expected_context_ids
    }
    if existing_packet and set(existing_results) == expected_context_ids:
        write_run_cost_report(output_dir)
        print(f"Using complete existing first-screen packet: {output_path}")
        return existing_packet

    progress_packet = {} if force else load_json(progress_path, {})
    progress_lineage_matches = bool(
        progress_packet
        and progress_packet.get("input_digest") == input_digest
        and progress_packet.get("source_candidates_sha256") == candidates_sha256
    )
    if progress_lineage_matches:
        if not screen_packet_is_reusable(progress_packet, "first"):
            raise RuntimeError("Current-generation first-screen progress is invalid")
        validate_first_screen_packet(
            candidates,
            progress_packet,
            progress=True,
            allow_legacy_active_r1=True,
        )
    else:
        if progress_packet:
            raise RuntimeError(
                "Stale first-screen progress belongs to a different discovery "
                "generation; use a new output directory or explicit --force"
            )
        progress_packet = {}
    usage = reconcile_usage_from_ledger(
        progress_packet.get("usage")
        or existing_packet.get("usage")
        or empty_stage_usage("first")
    )
    progress = dict(existing_results)
    progress.update(progress_packet.get("results_by_context", {}))
    pending_articles: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    no_abstract_results: dict[str, dict[str, Any]] = {}
    for article in articles:
        pmid = str(article.get("pmid") or "")
        pending_contexts = [
            item
            for item in article.get("candidate_contexts", [])
            if context_id(pmid, item["exposure"], item["cancer"]) not in progress
        ]
        if pending_contexts and not str(article.get("abstract") or "").strip():
            for item in pending_contexts:
                cid = context_id(pmid, item["exposure"], item["cancer"])
                no_abstract_results[cid] = {
                    "context_id": cid,
                    "exposure": item["exposure"],
                    "cancer": item["cancer"],
                    "outcome": "Incidence",
                    "catalog_source": item.get("catalog_source") or "current",
                    "direct_search_context": True,
                    "reclassification_roles": item.get(
                        "reclassification_roles"
                    ) or [],
                    "approved_target_for_sources": item.get(
                        "approved_target_for_sources"
                    ) or [],
                    "classification_instruction": item.get(
                        "classification_instruction"
                    ) or "",
                    "decision": "FAIL",
                    "exclusion_code": "S1-NO-ABSTRACT",
                    "reason": (
                        f"PubMed supplied no abstract for {item['exposure']} and "
                        f"incident {item['cancer']}, so this context was stopped "
                        "before the first model screen."
                    ),
                }
        elif pending_contexts:
            pending_articles.append((article, pending_contexts))
    batches = exposure_homogeneous_batches(pending_articles, batch_size)

    def screen_batch(
        batch_number: int,
        exposure: str,
        batch: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    ) -> list[dict[str, Any]]:
        compact_articles = []
        expected: dict[str, dict[str, str]] = {}
        deterministic_review: dict[str, bool] = {}
        for article, article_contexts in batch:
            pmid = str(article.get("pmid") or "")
            article_contexts = [
                item
                for item in article_contexts
                if context_id(pmid, item["exposure"], item["cancer"])
                not in results_by_context
            ]
            if not article_contexts:
                continue
            publication_types = [
                str(value) for value in article.get("publication_types", [])
            ]
            review_title = bool(
                REVIEW_TITLE_PATTERN.search(str(article.get("title") or ""))
                or any(
                    value.strip().casefold()
                    in {"review", "systematic review", "meta-analysis"}
                    for value in publication_types
                )
            )
            contexts = []
            for item in article_contexts:
                cid = context_id(pmid, item["exposure"], item["cancer"])
                context = {
                    "context_id": cid,
                    "exposure": item["exposure"],
                    "cancer": item["cancer"],
                    "outcome": "Incidence",
                    "catalog_source": item.get("catalog_source") or "current",
                    "direct_search_context": True,
                    "reclassification_roles": item.get(
                        "reclassification_roles"
                    ) or [],
                    "approved_target_for_sources": item.get(
                        "approved_target_for_sources"
                    ) or [],
                    "classification_instruction": item.get(
                        "classification_instruction"
                    ) or "",
                }
                contexts.append(context)
                expected[cid] = context
                deterministic_review[cid] = review_title
            compact_articles.append(
                {
                    "pmid": pmid,
                    "title": article.get("title", ""),
                    "abstract": str(article.get("abstract", ""))[:9000],
                    "mesh": article.get("mesh", []),
                    "contexts": contexts,
                }
            )

        if not expected:
            return []
        prompt = FIRST_SCREEN_INSTRUCTIONS + RECLASSIFICATION_ROLE_INSTRUCTIONS + "\n\nARTICLES:\n" + json.dumps(
            compact_articles, ensure_ascii=False, separators=(",", ":")
        )
        returned: dict[str, dict[str, Any]] = {}
        validation_error = "model response was invalid"
        for validation_attempt in range(2):
            payload = cornell_json_call(
                client,
                model,
                FIRST_SCREEN_SYSTEM,
                prompt,
                usage,
                exposure=exposure,
                stage="first",
            )
            try:
                raw_results = exact_model_results(payload, expected)
            except ValueError as exc:
                validation_error = str(exc)
                continue
            attempt_returned = {}
            for item in raw_results:
                cid = str(item.get("context_id") or "")
                if cid in expected:
                    decision = str(item.get("decision") or "").strip().upper()
                    exclusion_code = str(item.get("exclusion_code") or "").strip().upper()
                    reason = re.sub(r"\s+", " ", str(item.get("reason") or "")).strip()
                    if deterministic_review[cid]:
                        decision = "FAIL"
                        exclusion_code = "S1-REVIEW"
                        reason = "The title identifies this article as a review or meta-analysis rather than an original study."
                    elif decision not in {"PASS", "FAIL"}:
                        continue
                    elif decision == "FAIL" and exclusion_code not in FIRST_SCREEN_EXCLUSION_CODES:
                        continue
                    if decision == "FAIL":
                        try:
                            reason = context_specific_exclusion_reason(
                                reason,
                                expected[cid]["exposure"],
                                expected[cid]["cancer"],
                            )
                        except ValueError:
                            continue
                    elif not reason:
                        continue
                    attempt_returned[cid] = {
                        **expected[cid],
                        "decision": "FAIL" if decision == "FAIL" else "PASS",
                        "exclusion_code": exclusion_code if decision == "FAIL" else None,
                        "reason": reason,
                    }
            missing = set(expected) - set(attempt_returned)
            if not missing:
                return list(attempt_returned.values())
            validation_error = f"normalized response omitted {sorted(missing)}"
            returned = {}
        raise ScreeningBatchError(
            f"First-screen batch {batch_number} failed exact response validation: {validation_error}",
            set(expected) - set(returned),
            returned.values(),
        )

    results_by_context: dict[str, dict[str, Any]] = dict(progress)
    results_by_context.update(no_abstract_results)

    def checkpoint_first_screen() -> dict[str, Any]:
        failure_audit = resolve_screening_failures(
            failure_path, "first", results_by_context
        )
        progress_payload = {
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "model": model_name,
                "input_digest": input_digest,
                "source_candidates_sha256": candidates_sha256,
                "updated_at": datetime.now().astimezone().isoformat(),
                "usage": snapshot_usage(usage),
                "results_by_context": results_by_context,
                "failure_log": failure_path.name,
                "unresolved_failures": failure_audit.get("unresolved_count", 0),
            }
        seal_stage_packet(
            progress_payload,
            stage="first",
            results=list(results_by_context.values()),
            expected_context_ids=expected_context_ids,
            progress=True,
        )
        save_json(progress_path, progress_payload)
        return failure_audit

    if no_abstract_results:
        checkpoint_first_screen()
        write_run_cost_report(output_dir)
    client: OpenAI | None = None
    model = model_name
    if batches:
        client, model = configure_cornell("first")
    completed = 0
    screen_jobs = [
        (index, exposure, batch)
        for index, (exposure, batch) in enumerate(batches, start=1)
    ]

    def run_first_screen_job(
        job: tuple[
            int,
            str,
            list[tuple[dict[str, Any], list[dict[str, Any]]]],
        ],
    ) -> list[dict[str, Any]]:
        return screen_batch(*job)

    def record_first_screen_failure(
        job: Any, error: Exception, deferred_pass: int
    ) -> None:
        for item in getattr(error, "partial_results", ()):
            results_by_context[item["context_id"]] = item
        failure_audit = record_screening_failure(
            failure_path, "first", job, error, deferred_pass
        )
        progress_payload = {
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "model": model_name,
                "input_digest": input_digest,
                "source_candidates_sha256": candidates_sha256,
                "updated_at": datetime.now().astimezone().isoformat(),
                "usage": snapshot_usage(usage),
                "results_by_context": results_by_context,
                "failure_log": failure_path.name,
                "unresolved_failures": failure_audit.get("unresolved_count", 0),
            }
        seal_stage_packet(
            progress_payload,
            stage="first",
            results=list(results_by_context.values()),
            expected_context_ids=expected_context_ids,
            progress=True,
        )
        save_json(progress_path, progress_payload)
        write_run_cost_report(output_dir)
        location = failure_audit["failures"][-1]
        print(
            "First-screen batch deferred: "
            f"exposure={location['exposure']!r}; "
            f"PMIDs={','.join(location['pmids']) or 'unknown'}; "
            f"failed_contexts={len(location['failed_context_ids']) or len(location['context_ids'])}; "
            f"error={location['error_type']}: {location['error']}",
            flush=True,
        )

    for _, batch_results in deferred_screening_results(
        screen_jobs,
        run_first_screen_job,
        max_workers=3,
        label="First screen",
        on_failure=record_first_screen_failure,
    ):
        for item in batch_results:
            results_by_context[item["context_id"]] = item
        completed += 1
        checkpoint_first_screen()
        write_run_cost_report(output_dir)
        if completed % 10 == 0 or completed == len(batches):
            print(
                f"First-screen progress: {completed}/{len(batches)} batches; "
                f"{len(results_by_context)} contexts; cost=${usage['calculated_cost_usd']:.6f}",
                flush=True,
            )

    results = list(results_by_context.values())
    results.sort(key=lambda item: item["context_id"])
    packet = {
        "schema_version": 1,
        "protocol_version": SCREENING_PROTOCOL_VERSION,
        "model": model_name,
        "input_digest": input_digest,
        "source_candidates_sha256": candidates_sha256,
        "created_at": datetime.now().astimezone().isoformat(),
        "source_candidates": len(articles),
        "source_contexts": sum(len(article.get("candidate_contexts", [])) for article in articles),
        "pass": sum(item["decision"] == "PASS" for item in results),
        "fail": sum(item["decision"] == "FAIL" for item in results),
        "usage": snapshot_usage(usage),
        "failure_log": failure_path.name,
        "deferred_failure_events": len(
            load_json(failure_path, {}).get("failures", [])
        ),
        "unresolved_failures": 0,
        "results": results,
    }
    seal_stage_packet(
        packet,
        stage="first",
        results=results,
        expected_context_ids=expected_context_ids,
    )
    validate_first_screen_packet(candidates, packet)
    save_json(output_path, packet)
    if progress_path.exists():
        progress_path.unlink()
    write_run_cost_report(output_dir)
    print(json.dumps({key: value for key, value in packet.items() if key != "results"}, indent=2))
    return packet


EXCLUSION_CODES = {
    "S2-REVIEW",
    "S2-NONPRIMARY",
    "S2-ANIMAL",
    "S2-EXPOSURE-MISMATCH",
    "S2-COMPOUND",
    "S2-CANCER-MISMATCH",
    "S2-WRONG-OUTCOME",
    "S2-POSTDIAGNOSIS",
    "S2-BENIGN-ONLY",
    "S2-GENETIC-FOCUS",
    "S2-DIAGNOSTIC-MECHANISTIC",
    "S2-NO-TARGET-ESTIMATE",
    "S2-DUPLICATE",
}


def normalize_full_text_exclusion(item: Mapping[str, Any], context: Mapping[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Normalize one exact code alias without changing the model's decision."""
    reported = item.get("exclusion_code")
    code = str(reported or "").strip().upper() or None
    metadata: dict[str, Any] = {}
    # The primary R3 prompt names the approved S2 vocabulary by reference.
    # Accept only this observed, semantically identical label in an explicitly
    # configured campaign. Historical generations retain their strict parser.
    if _SCREENING_PROFILE and code == "S2-WRONG-EXPOSURE":
        code = "S2-EXPOSURE-MISMATCH"
        metadata = {
            "exclusion_code_reported": reported,
            "exclusion_code_normalization": {
                "rule": "primary-r3-exact-exposure-code-alias-v1",
                "reported": reported,
                "canonical": code,
            },
        }
    if code not in EXCLUSION_CODES:
        raise ValueError(f"Invalid full-text exclusion code: {code!r}")
    reason = context_specific_exclusion_reason(
        item.get("reason"), context["exposure"], context["cancer"]
    )
    return code, reason, metadata


def _write_immutable_full_text_audit(path: Path, packet: Mapping[str, Any]) -> Path:
    if path.exists():
        if load_json(path, None) != packet:
            raise RuntimeError(f"Immutable full-text response audit changed: {path.name}")
    else:
        save_json(path, packet)
    return path


def persist_full_text_response_audit(
    output_dir: Path, payload: Any, *, input_digest: str, model: str,
    exposure: str, pmcid: str, usage: Mapping[str, Any], prompt: str,
    source_manifest: Mapping[str, Any], expected_context_ids: Iterable[str],
) -> Path | None:
    """Preserve a parsed paid response before any scientific normalization."""
    if not screening_request_parameters("full_text"):
        return None
    binding = {
        "input_digest": input_digest, "model": model, "exposure": exposure,
        "pmcid": pmcid, "usage_call_ordinal": usage.get("calls", 0),
        "payload_sha256": digest_json(payload),
    }
    audit_id = digest_json(binding)
    packet = {
        "schema_version": 1, "kind": "primary_r3_parsed_response",
        "audit_id": audit_id, **binding,
        "request_parameters": screening_request_parameters("full_text"),
        "prompt_contract_digest": prompt_contract_digest("full_text"),
        "request_prompt_sha256": digest_json(prompt),
        "system_prompt_sha256": digest_json(FULL_TEXT_SYSTEM),
        "source_manifest_sha256": digest_json(source_manifest),
        "pmc_source_receipt_sha256": source_manifest[pmcid]["receipt_sha256"],
        "expected_context_ids_digest": digest_strings(expected_context_ids),
        "payload": payload,
    }
    packet["receipt_digest"] = digest_json(packet)
    return _write_immutable_full_text_audit(
        output_dir / "full_text_response_audit" / f"{audit_id}.response.json", packet
    )


def persist_full_text_validation_audit(
    response_path: Path | None, *, errors: list[dict[str, Any]],
    normalized_context_ids: Iterable[str], group_accepted: bool,
) -> None:
    """Keep normalization failures separate from immutable model payloads."""
    if response_path is None:
        return
    packet = {
        "schema_version": 1, "kind": "primary_r3_response_validation",
        "response_audit": response_path.name,
        "response_audit_sha256": artifact_sha256(response_path),
        "group_accepted": group_accepted,
        "normalized_context_ids": sorted(normalized_context_ids),
        "errors": errors,
    }
    packet["receipt_digest"] = digest_json(packet)
    _write_immutable_full_text_audit(
        response_path.with_name(response_path.name.replace(".response.json", ".validation.json")), packet
    )


def merge_full_text_estimate(
    r2_extraction: Mapping[str, Any], item: Mapping[str, Any], *,
    reaffirmed: bool, response_audit: Path | None,
) -> tuple[dict[str, Any], str, bool, dict[str, Any]]:
    """Keep a complete new R3 bundle when its exact-reaffirmation claim fails."""
    raw = item.get("extraction")
    try:
        extraction, source = merge_r3_estimate_bundle(
            r2_extraction,
            raw if reaffirmed else normalize_effective_extraction(raw, item),
            reaffirms_r2_estimate=reaffirmed,
            claimed_r2_identity_digest=item.get("r2_estimate_identity_digest"),
        )
        return extraction, source, reaffirmed, {}
    except ValueError as exc:
        # A spoofed digest, malformed estimate, missing identity member, or any
        # other failure retains the existing strict rejection. No R2 member is
        # carried into the independent replacement bundle below.
        if (not screening_request_parameters("full_text") or not reaffirmed
                or str(exc) != "R3 changed an estimate it claimed to reaffirm"
                or response_audit is None or not response_audit.is_file()
                or not isinstance(raw, Mapping)
                or not set(ESTIMATE_IDENTITY_FIELDS).union({"needs_inversion"}).issubset(raw)):
            raise
        independent, source = merge_r3_estimate_bundle(
            r2_extraction, raw, reaffirms_r2_estimate=False,
            claimed_r2_identity_digest=item.get("r2_estimate_identity_digest"),
        )
        if source != "r3_new_estimate":
            raise exc
        from scripts.screening_contract import estimate_identity
        r2_identity = estimate_identity(r2_extraction)
        r3_identity = estimate_identity(normalize_and_apply_inversion(raw))
        return independent, source, False, {
            "r3_reaffirmation_reported": True,
            "r3_estimate_normalization": {
                "rule": "profile-r3-complete-standalone-after-reaffirmation-mismatch-v1",
                "reported_reaffirms_r2_estimate": True,
                "effective_reaffirms_r2_estimate": False,
                "identity_mismatch_fields": [field for field in ESTIMATE_IDENTITY_FIELDS
                                             if r2_identity[field] != r3_identity[field]],
            },
            "r3_response_audit": response_audit.name,
            "r3_response_audit_sha256": artifact_sha256(response_audit),
        }

JBI_TOTALS = {"cohort": 11, "case_control": 10, "cross_sectional": 8, "rct": 13}


def normalise_jbi(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, dict) else {}
    checklist_type = str(raw.get("checklist_type") or "cross_sectional").lower()
    if checklist_type not in JBI_TOTALS:
        checklist_type = "cross_sectional"
    total = JBI_TOTALS[checklist_type]
    supplied = raw.get("answers") if isinstance(raw.get("answers"), dict) else {}
    answers = {}
    for index in range(1, total + 1):
        answer = str(supplied.get(f"q{index}") or "Unclear").strip().lower()
        answers[f"q{index}"] = {
            "yes": "Yes",
            "no": "No",
            "na": "NA",
            "n/a": "NA",
            "unclear": "Unclear",
        }.get(answer, "Unclear")
    # Keep the complete checklist denominator. Sparse abstract reporting must
    # not become Good merely because the model labels unreported items NA.
    score = round(
        100 * sum(answer == "Yes" for answer in answers.values()) / total,
        1,
    )
    grade = "Good" if score > 80 else "Moderate" if score >= 51 else "Fair"
    return {
        "checklist_type": checklist_type,
        "answers": answers,
        "score_percent": score,
        "grade": grade,
    }


def discard_unsafe_quantitative_bundle(extraction: Any) -> dict[str, Any]:
    """Return a canonical, deliberately non-poolable extraction.

    This fallback is used only after a Sol row's eligibility, reason, and
    non-quantitative flags have passed validation but its estimate bundle has
    failed the strict quantitative contract.  Estimate identity and uncertainty
    are atomic: retaining a plausible-looking subset could silently combine
    statistics from different contrasts.  Keep only safe study descriptors and
    supporting text, then let the deterministic missing-field gate route the
    context to full text when a PMCID is available.
    """
    raw = extraction if isinstance(extraction, Mapping) else {}

    def clean_text(field: str) -> str | None:
        value = raw.get(field)
        if value is None:
            return None
        text = re.sub(r"\s+", " ", str(value)).strip()
        return text or None

    measurement = str(
        raw.get("exposure_measurement_type") or "unclear"
    ).strip()
    if measurement not in {
        "dietary_intake",
        "human_biospecimen",
        "unclear",
    }:
        measurement = "unclear"
    supporting_text = re.sub(
        r"\s+", " ", str(raw.get("supporting_text") or "")
    ).strip()
    safe = {
        "effect_size": None,
        "effect_type": None,
        "ci_lower": None,
        "ci_upper": None,
        "p_value": None,
        "p_value_provenance": None,
        "ci_provenance": None,
        "comparison_type": None,
        "comparison_direction": None,
        "comparison_group": None,
        "reference_group": None,
        "unit": None,
        "scale": None,
        "adjusted_model": None,
        "subgroup": None,
        "stratum": None,
        "total_n": None,
        "cases": None,
        "design": clean_text("design"),
        "timing": clean_text("timing"),
        "continent": clean_text("continent"),
        "exposure_measurement_type": measurement,
        "needs_inversion": False,
        "supporting_text": supporting_text,
    }
    return normalize_and_apply_inversion(safe)


def has_poolable_effect_and_uncertainty(extraction: Any) -> bool:
    """Require a coherent ratio interval after completion."""
    return not important_missing_fields(extraction)


def is_poolable(extraction: Any, jbi: Any) -> bool:
    """Apply the deterministic Moderate-or-Good poolability policy."""
    grade = (jbi or {}).get("grade") if isinstance(jbi, dict) else None
    return grade in POOLABLE_JBI_GRADES and has_poolable_effect_and_uncertainty(
        extraction
    )


def expected_full_text_contexts(
    second_packet: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    return {
        str(item.get("context_id") or ""): item
        for item in second_packet.get("results", [])
        if isinstance(item, Mapping)
        and item.get("eligibility") == "INCLUDE"
        and item.get("needs_full_text") is True
        and bool(item.get("pmcid"))
    }


def full_text_source_requirements(
    contexts: Iterable[Mapping[str, Any]],
) -> dict[str, str]:
    requirements: dict[str, str] = {}
    for item in contexts:
        pmcid = str(item.get("pmcid") or "").upper()
        pmid = str(item.get("pmid") or "")
        if not pmcid or not pmid:
            raise RuntimeError("PMC-gated context lacks PMCID or PMID")
        prior = requirements.get(pmcid)
        if prior is not None and prior != pmid:
            raise RuntimeError(
                f"PMCID {pmcid} is ambiguously bound to PMIDs {prior} and {pmid}"
            )
        requirements[pmcid] = pmid
    return requirements


def full_text_source_identities(
    candidates_packet: Mapping[str, Any],
    contexts: Iterable[Mapping[str, Any]],
) -> dict[str, dict[str, str]]:
    """Bind each PMCID to immutable PubMed title/DOI metadata for PDF checks."""
    articles = {
        str(item.get("pmid") or ""): item
        for item in candidates_packet.get("articles", [])
        if isinstance(item, Mapping) and item.get("pmid")
    }
    identities: dict[str, dict[str, str]] = {}
    for context in contexts:
        pmcid = str(context.get("pmcid") or "").upper()
        pmid = str(context.get("pmid") or "")
        candidate = articles.get(pmid)
        if not pmcid or not pmid or not isinstance(candidate, Mapping):
            raise RuntimeError("PMC-gated context lacks candidate identity metadata")
        identity = {
            "pmid": pmid,
            "title": one_line(candidate.get("title") or context.get("title")),
            "doi": one_line(candidate.get("doi")),
        }
        prior = identities.get(pmcid)
        if prior is not None and prior != identity:
            raise RuntimeError(f"PMCID {pmcid} has ambiguous title/DOI identity")
        identities[pmcid] = identity
    return identities


def validate_full_text_screen_packet(
    second_packet: Mapping[str, Any],
    packet: Mapping[str, Any],
    *,
    progress: bool = False,
) -> dict[str, dict[str, Any]]:
    if packet.get("prompt_contract_digest") != prompt_contract_digest("full_text"):
        from scripts import monthly_evidence_update_pre_policy_20260905 as legacy
        if packet.get("prompt_contract_digest") == legacy.prompt_contract_digest("full_text"):
            return legacy.validate_full_text_screen_packet(second_packet, packet, progress=progress)
    if not screen_packet_is_reusable(dict(packet), "full_text"):
        raise RuntimeError("Full-text packet has invalid protocol/model usage")
    all_expected = expected_full_text_contexts(second_packet)
    source_deferrals = packet_source_deferrals(second_packet, packet)
    expected = {
        context_id: item
        for context_id, item in all_expected.items()
        if context_id not in source_deferrals
    }
    results = _stage_results(packet, progress=progress)
    by_context: dict[str, dict[str, Any]] = {}
    source_manifest = packet.get("source_manifest")
    if not isinstance(source_manifest, Mapping):
        raise RuntimeError("Full-text packet lacks a source manifest")
    expected_source_pmcids = {
        str(item.get("pmcid") or "").upper() for item in expected.values()
    }
    if set(source_manifest) != expected_source_pmcids:
        raise RuntimeError("Full-text source manifest has the wrong exact PMCID set")
    for item in results:
        cid = str(item.get("context_id") or "")
        if cid in by_context or cid not in expected:
            raise RuntimeError("Full-text packet has duplicate/unknown contexts")
        source = expected[cid]
        _require_exact_metadata(
            item,
            source,
            (
                "context_id",
                "pmid",
                "pmcid",
                "published_date",
                "title",
                "authors",
                "journal",
                "pubmed_url",
                "exposure",
                "cancer",
                "outcome",
                "catalog_source",
                "direct_search_context",
                "reclassification_roles",
                "approved_target_for_sources",
                "classification_instruction",
            ),
            stage="full_text",
        )
        _validate_reason(item, "full_text")
        pmcid = str(item.get("pmcid") or "").upper()
        receipt = source_manifest.get(pmcid)
        if isinstance(receipt, Mapping) and receipt.get("status") == pdf_only_policy.STATUS:
            pdf_only_policy.validate_exclusion_result(item, source, receipt)
            by_context[cid] = item
            continue
        if not isinstance(receipt, Mapping) or receipt.get("status") != "full_text":
            raise RuntimeError("Full-text result lacks a verified source receipt")
        if item.get("pmc_source_status") != "full_text" or (
            item.get("pmc_source_receipt_sha256") != receipt.get("receipt_sha256")
        ):
            raise RuntimeError("Full-text result is not bound to its PMC receipt")
        status = item.get("full_text_status")
        if status not in {"INCLUDE_META", "ELIGIBLE_NOT_POOLABLE", "EXCLUDE"}:
            raise RuntimeError("Full-text status is invalid")
        if status == "EXCLUDE":
            if item.get("exclusion_code") not in EXCLUSION_CODES:
                raise RuntimeError("Full-text exclusion code is invalid")
            if item.get("extraction") is not None or item.get("jbi") is not None:
                raise RuntimeError("Full-text EXCLUDE must have null extraction/JBI")
        else:
            if item.get("exclusion_code") is not None:
                raise RuntimeError("Eligible full-text result has an exclusion code")
            mutable = dict(item)
            _canonicalize_include_extraction(mutable, "full_text")
            if item.get("jbi") != normalise_jbi(item.get("jbi")):
                raise RuntimeError("Full-text JBI is not canonical")
            missing = important_missing_fields(
                item.get("extraction"),
                sealed_required_n=packet.get("prompt_contract_digest") == _REQUIRED_N_CONTRACTS["full_text"],
                sealed_p_required_n=packet.get("prompt_contract_digest") == _P_REQUIRED_N_CONTRACTS["full_text"],
            )
            expected_status = (
                "INCLUDE_META"
                if not missing and item["jbi"].get("grade") in POOLABLE_JBI_GRADES
                else "ELIGIBLE_NOT_POOLABLE"
            )
            if status != expected_status:
                raise RuntimeError("Full-text status is stale relative to poolability")
            if item.get("r2_estimate_identity_digest") != estimate_identity_digest(
                source.get("extraction") or {}
            ):
                raise RuntimeError("Full-text result has stale R2 estimate identity")
            if type(item.get("reaffirms_r2_estimate")) is not bool:
                raise RuntimeError("Full-text reaffirmation flag must be a JSON boolean")
            if item.get("r3_estimate_source") not in {
                "r2_no_r3_estimate",
                "r3_exact_reaffirmation",
                "r3_new_estimate",
            }:
                raise RuntimeError("Full-text estimate source is invalid")
        by_context[cid] = item
    _validate_packet_seal(
        packet,
        stage="full_text",
        results=results,
        expected_context_ids=set(expected),
        progress=progress,
    )
    if not progress:
        expected_pmcids = expected_source_pmcids
        expected_groups = {
            (
                str(item.get("pmcid") or "").upper(),
                str(item.get("exposure") or ""),
            )
            for item in expected.values()
            if source_manifest[str(item.get("pmcid") or "").upper()].get("status") != pdf_only_policy.STATUS
        }
        if packet.get("pmc_articles", 0) != len(expected_pmcids):
            raise RuntimeError("Full-text PMC article count is invalid")
        if packet.get("llm_review_groups", 0) != len(expected_groups):
            raise RuntimeError("Full-text review-group count is invalid")
    return by_context


def prepare_second_screen_responses_migration(
    output_dir: Path,
) -> dict[str, Any]:
    """Archive incompatible R2 state without loading credentials or calling APIs."""
    candidates_path = output_dir / "candidates.json"
    first_path = output_dir / "first_screen.json"
    candidates_sha256 = artifact_sha256(candidates_path)
    first_sha256 = artifact_sha256(first_path)
    candidates = load_json(candidates_path, {})
    first_packet = load_json(first_path, {})
    expected_first_input = stage_input_digest(
        "first",
        configured_screening_model("first"),
        {"candidates_sha256": candidates_sha256},
    )
    if (
        first_packet.get("input_digest") != expected_first_input
        or first_packet.get("source_candidates_sha256") != candidates_sha256
    ):
        raise RuntimeError(
            "First-screen packet is not bound to the current candidates artifact"
        )
    validate_first_screen_packet(
        candidates,
        first_packet,
        allow_legacy_active_r1=True,
    )
    input_digest = stage_input_digest(
        "second",
        configured_screening_model("second"),
        {
            "candidates_sha256": candidates_sha256,
            "first_screen_sha256": first_sha256,
        },
    )
    migration = archive_stale_second_screen_generation(
        output_dir,
        current_input_digest=input_digest,
        force=True,
    )
    packet = {
        "schema_version": 1,
        "prepared_at": datetime.now().astimezone().isoformat(),
        "network_calls": 0,
        "credentials_loaded": False,
        "r1_preserved": True,
        "first_screen_sha256": first_sha256,
        "new_second_screen_lineage": {
            "protocol_version": SCREENING_PROTOCOL_VERSION,
            "stage_protocol_version": SECOND_SCREEN_STAGE_PROTOCOL_VERSION,
            "model": configured_screening_model("second"),
            "api_style": SECOND_SCREEN_API_STYLE,
            "structured_output_version": SECOND_SCREEN_STRUCTURED_OUTPUT_VERSION,
            "response_schema_digest": second_screen_response_schema_digest(),
            "input_digest": input_digest,
        },
        "legacy_generation_archived": migration is not None,
        "migration": migration,
    }
    save_json(output_dir / "second_screen_responses_migration_preparation.json", packet)
    print(json.dumps(packet, indent=2))
    return packet


def second_screen(output_dir: Path, batch_size: int = 8, force: bool = False) -> dict[str, Any]:
    output_path = output_dir / "second_screen.json"
    progress_path = output_dir / "second_screen_progress.json"
    failure_path = output_dir / "second_screen_errors.json"
    load_runtime_environment()
    model_name = configured_screening_model("second")
    candidates = load_json(output_dir / "candidates.json", {})
    first_packet = load_json(output_dir / "first_screen.json", {})
    candidates_sha256 = artifact_sha256(output_dir / "candidates.json")
    first_sha256 = artifact_sha256(output_dir / "first_screen.json")
    expected_first_input = stage_input_digest(
        "first",
        configured_screening_model("first"),
        {"candidates_sha256": candidates_sha256},
    )
    if (
        first_packet.get("input_digest") != expected_first_input
        or first_packet.get("source_candidates_sha256") != candidates_sha256
    ):
        raise RuntimeError(
            "First-screen packet is not bound to the current candidates artifact"
        )
    first_by_context = validate_first_screen_packet(
        candidates,
        first_packet,
        allow_legacy_active_r1=True,
    )
    input_digest = stage_input_digest(
        "second",
        model_name,
        {
            "candidates_sha256": candidates_sha256,
            "first_screen_sha256": first_sha256,
        },
    )
    archive_stale_second_screen_generation(
        output_dir,
        current_input_digest=input_digest,
        force=force,
    )
    passing = {
        cid: item
        for cid, item in first_by_context.items()
        if item.get("decision") == "PASS"
    }
    if not passing:
        existing_empty = {} if force else load_json(output_path, {})
        if existing_empty:
            if (
                existing_empty.get("input_digest") != input_digest
                or existing_empty.get("source_candidates_sha256")
                != candidates_sha256
                or existing_empty.get("source_first_screen_sha256")
                != first_sha256
            ):
                raise RuntimeError(
                    "Stale empty second-screen packet belongs to another generation"
                )
            validate_second_screen_packet(
                candidates, first_packet, existing_empty
            )
            write_run_cost_report(output_dir)
            return existing_empty
        packet = {
            "schema_version": 1,
            "protocol_version": SCREENING_PROTOCOL_VERSION,
            "model": model_name,
            "input_digest": input_digest,
            "source_candidates_sha256": candidates_sha256,
            "source_first_screen_sha256": first_sha256,
            "created_at": datetime.now().astimezone().isoformat(),
            "source_first_screen_pass": 0,
            "include": 0,
            "exclude": 0,
            "needs_full_text": 0,
            "pmcid_full_text_candidates": 0,
            "usage": empty_stage_usage("second"),
            "results": [],
        }
        seal_stage_packet(
            packet,
            stage="second",
            results=[],
            expected_context_ids=(),
        )
        validate_second_screen_packet(candidates, first_packet, packet)
        save_json(output_path, packet)
        write_run_cost_report(output_dir)
        print("No contexts passed the first screen; second screen is empty.")
        return packet

    expected_context_ids = set(passing)
    existing_packet = {} if force else load_json(output_path, {})
    existing_lineage_matches = bool(
        existing_packet
        and existing_packet.get("input_digest") == input_digest
        and existing_packet.get("source_candidates_sha256") == candidates_sha256
        and existing_packet.get("source_first_screen_sha256") == first_sha256
    )
    if existing_lineage_matches:
        if not screen_packet_is_reusable(existing_packet, "second"):
            raise RuntimeError("Current-generation second-screen packet is invalid")
        validate_second_screen_packet(candidates, first_packet, existing_packet)
    else:
        if existing_packet:
            raise RuntimeError(
                "Stale second-screen packet belongs to a different input "
                "generation; use a new output directory or explicit --force"
            )
        existing_packet = {}
    existing_results = {
        item["context_id"]: item for item in existing_packet.get("results", [])
        if item.get("context_id") in expected_context_ids
    }
    if existing_packet and set(existing_results) == expected_context_ids:
        write_run_cost_report(output_dir)
        print(f"Using complete existing second-screen packet: {output_path}")
        return existing_packet

    articles_by_pmid = {str(article.get("pmid")): article for article in candidates.get("articles", [])}
    contexts_by_pmid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in passing.values():
        pmid = item["context_id"].split("|", 1)[0]
        contexts_by_pmid[pmid].append(item)

    client, model = configure_cornell("second")
    progress_packet = {} if force else load_json(progress_path, {})
    progress_lineage_matches = bool(
        progress_packet
        and progress_packet.get("input_digest") == input_digest
        and progress_packet.get("source_candidates_sha256") == candidates_sha256
        and progress_packet.get("source_first_screen_sha256") == first_sha256
    )
    if progress_lineage_matches:
        if not screen_packet_is_reusable(progress_packet, "second"):
            raise RuntimeError("Current-generation second-screen progress is invalid")
        validate_second_screen_packet(
            candidates,
            first_packet,
            progress_packet,
            progress=True,
        )
    else:
        if progress_packet:
            raise RuntimeError(
                "Stale second-screen progress belongs to a different input "
                "generation; use a new output directory or explicit --force"
            )
        progress_packet = {}
    usage = reconcile_usage_from_ledger(
        progress_packet.get("usage")
        or existing_packet.get("usage")
        or empty_stage_usage("second")
    )
    progress = dict(existing_results)
    progress.update(progress_packet.get("results_by_context", {}))
    pending_articles = []
    for pmid, contexts in contexts_by_pmid.items():
        pending_contexts = [item for item in contexts if item["context_id"] not in progress]
        if pending_contexts:
            pending_articles.append((articles_by_pmid[pmid], pending_contexts))
    batches = exposure_homogeneous_batches(pending_articles, batch_size)

    def screen_batch(
        batch_number: int,
        exposure: str,
        batch: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    ) -> list[dict[str, Any]]:
        compact_articles = []
        expected: dict[str, dict[str, Any]] = {}
        deterministic_mr: dict[str, bool] = {}
        deterministic_genetic_focus: dict[str, bool] = {}
        deterministic_benign_only: dict[str, bool] = {}
        for article, contexts in batch:
            contexts = [
                context
                for context in contexts
                if context["context_id"] not in results_by_context
            ]
            if not contexts:
                continue
            compact_contexts = []
            title = str(article.get("title") or "")
            for context in contexts:
                cid = context["context_id"]
                deterministic_mr[cid] = bool(
                    MENDELIAN_RANDOMIZATION_PATTERN.search(title)
                )
                deterministic_genetic_focus[cid] = bool(
                    GENETIC_FOCUS_TITLE_PATTERN.search(title)
                )
                deterministic_benign_only[cid] = is_benign_digestive_adenoma_title(
                    title
                )
                expected[cid] = {
                    "context_id": cid,
                    "pmid": str(article.get("pmid") or ""),
                    "pmcid": article.get("pmcid") or "",
                    "published_date": article.get("published_date") or "Unknown",
                    "title": article.get("title") or "",
                    "authors": article.get("authors") or [],
                    "journal": article.get("journal") or "",
                    "pubmed_url": article.get("pubmed_url") or "",
                    "exposure": context["exposure"],
                    "cancer": context["cancer"],
                    "outcome": "Incidence",
                    "catalog_source": context.get("catalog_source") or "current",
                    "direct_search_context": True,
                    "first_screen_reason": context.get("reason") or "",
                    "reclassification_roles": context.get(
                        "reclassification_roles"
                    ) or [],
                    "approved_target_for_sources": context.get(
                        "approved_target_for_sources"
                    ) or [],
                    "classification_instruction": context.get(
                        "classification_instruction"
                    ) or "",
                }
                compact_contexts.append(
                    {
                        "context_id": cid,
                        "exposure": context["exposure"],
                        "cancer": context["cancer"],
                        "outcome": "Incidence",
                        "reclassification_roles": context.get(
                            "reclassification_roles"
                        ) or [],
                        "approved_target_for_sources": context.get(
                            "approved_target_for_sources"
                        ) or [],
                        "classification_instruction": context.get(
                            "classification_instruction"
                        ) or "",
                    }
                )
            compact_articles.append(
                {
                    "pmid": article.get("pmid"),
                    "pmcid": article.get("pmcid"),
                    "published_date": article.get("published_date"),
                    "title": article.get("title"),
                    "abstract": str(article.get("abstract") or "")[:12000],
                    "mesh": article.get("mesh", []),
                    "contexts": compact_contexts,
                }
            )

        if not expected:
            return []
        prompt = SECOND_SCREEN_INSTRUCTIONS + RECLASSIFICATION_ROLE_INSTRUCTIONS + "\n\nARTICLES:\n" + json.dumps(
            compact_articles, ensure_ascii=False, separators=(",", ":")
        )
        missing: set[str] = set(expected)
        returned: dict[str, dict[str, Any]] = {}
        validation_error = "model response was invalid"
        for validation_attempt in range(2):
            payload = cornell_json_call(
                client,
                model,
                SECOND_SCREEN_SYSTEM,
                prompt,
                usage,
                exposure=exposure,
                stage="second",
            )
            try:
                raw_results = exact_model_results(payload, expected)
            except ValueError as exc:
                validation_error = str(exc)
                continue
            attempt_returned = {}
            invalid_reasons: dict[str, str] = {}
            for item in raw_results:
                cid = str(item.get("context_id") or "")
                eligibility = str(item.get("eligibility") or "").strip().upper()
                exclusion_code = str(item.get("exclusion_code") or "").strip().upper() or None
                try:
                    model_mr = strict_bool(
                        item.get("is_mendelian_randomization"),
                        "is_mendelian_randomization",
                    )
                except ValueError as exc:
                    invalid_reasons[cid] = str(exc)
                    continue
                is_mr = deterministic_mr[cid] or model_mr
                if is_mr or deterministic_genetic_focus[cid]:
                    eligibility = "EXCLUDE"
                    exclusion_code = "S2-GENETIC-FOCUS"
                elif deterministic_benign_only[cid]:
                    eligibility = "EXCLUDE"
                    exclusion_code = "S2-BENIGN-ONLY"
                if eligibility not in {"INCLUDE", "EXCLUDE"}:
                    invalid_reasons[cid] = f"invalid eligibility {eligibility!r}"
                    continue
                if eligibility == "EXCLUDE" and exclusion_code not in EXCLUSION_CODES:
                    invalid_reasons[cid] = (
                        f"invalid exclusion_code {exclusion_code!r}"
                    )
                    continue
                extraction = item.get("extraction") if eligibility == "INCLUDE" else None
                jbi = normalise_jbi(item.get("jbi")) if eligibility == "INCLUDE" else None
                quantitative_bundle_discarded = False
                quantitative_bundle_validation_error: str | None = None
                if eligibility == "INCLUDE":
                    try:
                        abstract_sufficient = strict_bool(
                            item.get("abstract_sufficient_for_meta"),
                            "abstract_sufficient_for_meta",
                        )
                        classification_ambiguous = strict_bool(
                            item.get("exposure_classification_ambiguous"),
                            "exposure_classification_ambiguous",
                        )
                    except ValueError as exc:
                        invalid_reasons[cid] = str(exc)
                        continue
                    try:
                        extraction = normalize_effective_extraction(extraction, item)
                    except ValueError as exc:
                        quantitative_bundle_discarded = True
                        quantitative_bundle_validation_error = str(exc)
                        extraction = discard_unsafe_quantitative_bundle(extraction)
                        # An invalid estimate can never be abstract-sufficient;
                        # Wald will no-op on the empty bundle and the missing-
                        # field gate will require R3 when full text is available.
                        abstract_sufficient = False
                else:
                    abstract_sufficient = False
                    classification_ambiguous = False
                reason = re.sub(r"\s+", " ", str(item.get("reason") or "")).strip()
                if is_mr:
                    reason = "Mendelian-randomization or other genetic-proxy evidence is excluded from nutritional-exposure screening."
                elif deterministic_genetic_focus[cid]:
                    reason = "The title identifies a genotype, gene-exposure, family-history, or hereditary-focus analysis."
                elif deterministic_benign_only[cid]:
                    reason = (
                        "The title identifies a nonmalignant digestive adenoma or "
                        "adenomatous-polyp outcome without cancer or carcinoma."
                    )
                if eligibility == "EXCLUDE":
                    try:
                        reason = context_specific_exclusion_reason(
                            reason,
                            expected[cid]["exposure"],
                            expected[cid]["cancer"],
                        )
                    except ValueError as exc:
                        invalid_reasons[cid] = str(exc)
                        continue
                elif not reason:
                    invalid_reasons[cid] = "included context lacks a reason"
                    continue
                wald_ci_added = False
                wald_p_added = False
                if eligibility == "INCLUDE" and isinstance(extraction, dict):
                    wald_item = {"extraction": extraction}
                    wald_ci_added = add_wald_confidence_interval(wald_item)
                    wald_p_added = add_wald_p_value(wald_item)
                    extraction["estimate_identity_digest"] = (
                        estimate_identity_digest(extraction)
                    )
                    extraction["estimate_bundle_digest"] = (
                        estimate_bundle_digest(extraction)
                    )
                quantitative_complete_after_wald = bool(
                    eligibility == "INCLUDE"
                    and not important_missing_fields(extraction)
                )
                abstract_sufficient_after_wald = bool(
                    abstract_sufficient
                    or (wald_ci_added and quantitative_complete_after_wald)
                )
                missing_fields = list(item.get("missing_quantitative_fields") or [])
                if eligibility == "INCLUDE":
                    missing_fields = important_missing_fields(extraction)
                attempt_returned[cid] = {
                    **expected[cid],
                    "eligibility": eligibility,
                    "exclusion_code": exclusion_code if eligibility == "EXCLUDE" else None,
                    "reason": reason,
                    "is_mendelian_randomization": is_mr,
                    "abstract_sufficient_for_meta": abstract_sufficient_after_wald,
                    "abstract_sufficient_before_wald": abstract_sufficient,
                    "exposure_classification_ambiguous": classification_ambiguous,
                    "wald_confidence_interval_added_after_second_screen": wald_ci_added,
                    "wald_p_value_added_after_second_screen": wald_p_added,
                    "missing_quantitative_fields": missing_fields,
                    "needs_full_text": requires_full_text(
                        eligibility,
                        extraction,
                        jbi,
                        abstract_sufficient_after_wald,
                        classification_ambiguous,
                    ),
                    "extraction": extraction,
                    "jbi": jbi,
                }
                if quantitative_bundle_discarded:
                    attempt_returned[cid][
                        "quantitative_bundle_discarded_after_validation"
                    ] = True
                    attempt_returned[cid][
                        "quantitative_bundle_validation_error"
                    ] = quantitative_bundle_validation_error
            missing = set(expected) - set(attempt_returned)
            if not missing:
                return list(attempt_returned.values())
            validation_details = {
                cid: invalid_reasons.get(cid, "model row absent after normalization")
                for cid in sorted(missing)
            }
            validation_error = (
                f"normalized response omitted {sorted(missing)}; "
                "per-context validation="
                + json.dumps(validation_details, sort_keys=True)
            )
            returned = {}
        raise ScreeningBatchError(
            f"Second-screen batch {batch_number} failed exact response validation: {validation_error}",
            missing,
            returned.values(),
        )

    results_by_context: dict[str, dict[str, Any]] = dict(progress)

    def checkpoint_second_screen() -> dict[str, Any]:
        failure_audit = resolve_screening_failures(
            failure_path,
            "second",
            results_by_context,
            input_digest=input_digest,
        )
        progress_payload = {
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "model": model_name,
                "input_digest": input_digest,
                "source_candidates_sha256": candidates_sha256,
                "source_first_screen_sha256": first_sha256,
                "updated_at": datetime.now().astimezone().isoformat(),
                "usage": snapshot_usage(usage),
                "results_by_context": results_by_context,
                "failure_log": failure_path.name,
                "unresolved_failures": failure_audit.get("unresolved_count", 0),
            }
        seal_stage_packet(
            progress_payload,
            stage="second",
            results=list(results_by_context.values()),
            expected_context_ids=expected_context_ids,
            progress=True,
        )
        save_json(progress_path, progress_payload)
        return failure_audit

    completed = 0
    screen_jobs = [
        (index, exposure, batch)
        for index, (exposure, batch) in enumerate(batches, start=1)
    ]

    def run_second_screen_job(
        job: tuple[
            int,
            str,
            list[tuple[dict[str, Any], list[dict[str, Any]]]],
        ],
    ) -> list[dict[str, Any]]:
        return screen_batch(*job)

    def record_second_screen_failure(
        job: Any, error: Exception, deferred_pass: int
    ) -> None:
        for item in getattr(error, "partial_results", ()):
            results_by_context[item["context_id"]] = item
        failure_audit = record_screening_failure(
            failure_path,
            "second",
            job,
            error,
            deferred_pass,
            input_digest=input_digest,
        )
        progress_payload = {
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "model": model_name,
                "input_digest": input_digest,
                "source_candidates_sha256": candidates_sha256,
                "source_first_screen_sha256": first_sha256,
                "updated_at": datetime.now().astimezone().isoformat(),
                "usage": snapshot_usage(usage),
                "results_by_context": results_by_context,
                "failure_log": failure_path.name,
                "unresolved_failures": failure_audit.get("unresolved_count", 0),
            }
        seal_stage_packet(
            progress_payload,
            stage="second",
            results=list(results_by_context.values()),
            expected_context_ids=expected_context_ids,
            progress=True,
        )
        save_json(progress_path, progress_payload)
        write_run_cost_report(output_dir)
        location = failure_audit["failures"][-1]
        print(
            "Second-screen batch deferred: "
            f"exposure={location['exposure']!r}; "
            f"PMIDs={','.join(location['pmids']) or 'unknown'}; "
            f"failed_contexts={len(location['failed_context_ids']) or len(location['context_ids'])}; "
            f"error={location['error_type']}: {location['error']}",
            flush=True,
        )

    for _, batch_results in deferred_screening_results(
        screen_jobs,
        run_second_screen_job,
        max_workers=3,
        label="Second screen",
        on_failure=record_second_screen_failure,
    ):
        for item in batch_results:
            results_by_context[item["context_id"]] = item
        completed += 1
        checkpoint_second_screen()
        write_run_cost_report(output_dir)
        if completed % 5 == 0 or completed == len(batches):
            print(
                f"Second-screen progress: {completed}/{len(batches)} batches; "
                f"{len(results_by_context)} contexts; cost=${usage['calculated_cost_usd']:.6f}",
                flush=True,
            )

    results = sorted(results_by_context.values(), key=lambda item: item["context_id"])
    packet = {
        "schema_version": 1,
        "protocol_version": SCREENING_PROTOCOL_VERSION,
        "model": model_name,
        "input_digest": input_digest,
        "source_candidates_sha256": candidates_sha256,
        "source_first_screen_sha256": first_sha256,
        "created_at": datetime.now().astimezone().isoformat(),
        "source_first_screen_pass": len(passing),
        "include": sum(item["eligibility"] == "INCLUDE" for item in results),
        "exclude": sum(item["eligibility"] == "EXCLUDE" for item in results),
        "needs_full_text": sum(item.get("needs_full_text", False) for item in results),
        "pmcid_full_text_candidates": sum(
            item.get("needs_full_text", False) and bool(item.get("pmcid")) for item in results
        ),
        "usage": snapshot_usage(usage),
        "failure_log": failure_path.name,
        "deferred_failure_events": len(
            load_json(failure_path, {}).get("failures", [])
        ),
        "unresolved_failures": 0,
        "results": results,
    }
    seal_stage_packet(
        packet,
        stage="second",
        results=results,
        expected_context_ids=expected_context_ids,
    )
    validate_second_screen_packet(candidates, first_packet, packet)
    save_json(output_path, packet)
    if progress_path.exists():
        progress_path.unlink()
    write_run_cost_report(output_dir)
    print(json.dumps({key: value for key, value in packet.items() if key != "results"}, indent=2))
    return packet


def one_line(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def write_reports(output_dir: Path, report_dir: Path) -> dict[str, Any]:
    candidates = load_json(output_dir / "candidates.json", {})
    first_packet = load_json(output_dir / "first_screen.json", {})
    second_packet = load_json(output_dir / "second_screen.json", {})
    if not candidates or not first_packet or not second_packet:
        raise RuntimeError("Candidate, first-screen, and second-screen packets are required")

    articles = candidates.get("articles", [])
    article_by_pmid = {str(article.get("pmid")): article for article in articles}
    first_failures = [item for item in first_packet.get("results", []) if item.get("decision") == "FAIL"]
    second_exclusions = [
        item for item in second_packet.get("results", []) if item.get("eligibility") == "EXCLUDE"
    ]
    included = [item for item in second_packet.get("results", []) if item.get("eligibility") == "INCLUDE"]

    exclusions = []
    for item in first_failures:
        pmid = item["context_id"].split("|", 1)[0]
        article = article_by_pmid.get(pmid, {})
        exclusions.append(
            {
                "pmid": pmid,
                "published_date": article.get("published_date") or "Unknown",
                "title": article.get("title") or "",
                "exposure": item.get("exposure"),
                "cancer": item.get("cancer"),
                "screen_layer": "first",
                "exclusion_code": item.get("exclusion_code") or "S1-NOT-DIRECT",
                "reason": item.get("reason") or "Not a direct exposure-cancer incidence match.",
            }
        )
    for item in second_exclusions:
        exclusions.append(
            {
                "pmid": item.get("pmid"),
                "published_date": item.get("published_date") or "Unknown",
                "title": item.get("title") or "",
                "exposure": item.get("exposure"),
                "cancer": item.get("cancer"),
                "screen_layer": "second",
                "exclusion_code": item.get("exclusion_code"),
                "reason": item.get("reason") or "Excluded by the detailed screen.",
            }
        )
    exclusions.sort(key=lambda item: (str(item["pmid"]), str(item["exposure"]), str(item["cancer"])))
    save_json(output_dir / "exclusions.json", {"count": len(exclusions), "records": exclusions})

    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / "newStudies.txt"
    candidate_path = report_dir / "newCandidatePMIDs.txt"
    exclusion_path = report_dir / "newStudyExclusions.txt"

    contexts_by_pmid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in included:
        contexts_by_pmid[str(item["pmid"])].append(item)

    report_lines = [
        "MetaGut new-study report",
        "========================",
        f"Publication-date search window: {candidates.get('publication_date_start')} through {candidates.get('publication_date_end')}",
        f"Digestive cancer scopes: {CANCER_SCOPE_SUMMARY}",
        "Outcome: Incidence",
        f"Listed exposures searched: {candidates.get('listed_exposures')}",
        f"Previously saved PMID/exposure/cancer contexts omitted: {candidates.get('saved_contexts_omitted')}",
        f"Unsaved candidate PMIDs indexed: {candidates.get('candidate_pmids')}",
        f"First-screen passing contexts: {first_packet.get('pass')}",
        f"Second-screen eligible contexts: {len(included)}",
        f"Second-screen eligible unique PMIDs: {len(contexts_by_pmid)}",
        f"Eligible contexts needing full text: {sum(item.get('needs_full_text', False) for item in included)}",
        f"Eligible contexts with PMCID: {sum(bool(item.get('pmcid')) for item in included)}",
        "",
        "IMPORTANT STATUS",
        "----------------",
        "This file was written after both relevance screens and before any PMC full-text retrieval, saved-result mutation, or plot/workbook regeneration.",
        "Missing effect sizes or p-values were not used as exclusion reasons.",
        "",
        "PRELIMINARILY ELIGIBLE NEW STUDIES",
        "-----------------------------------",
    ]
    for pmid in sorted(contexts_by_pmid, key=int):
        contexts = contexts_by_pmid[pmid]
        first = contexts[0]
        report_lines.extend(
            [
                "",
                f"PMID: {pmid}",
                f"Published date: {first.get('published_date') or 'Unknown'}",
                f"PMCID: {first.get('pmcid') or 'None found'}",
                f"Title: {one_line(first.get('title')) or 'Not available from PubMedArticle XML'}",
                f"Authors: {', '.join(first.get('authors') or []) or 'Not available'}",
                f"Journal: {one_line(first.get('journal')) or 'Not available'}",
                f"PubMed: {first.get('pubmed_url') or ''}",
            ]
        )
        for context in contexts:
            report_lines.extend(
                [
                    f"  Context: {context.get('exposure')} | {context.get('cancer')} | Incidence",
                    f"  Second-screen reason: {one_line(context.get('reason'))}",
                    f"  Abstract sufficient for meta-analysis: {'Yes' if context.get('abstract_sufficient_for_meta') else 'No'}",
                    f"  Preliminary JBI: {context.get('jbi', {}).get('grade')} ({context.get('jbi', {}).get('score_percent')}%)",
                    f"  Mendelian randomization: {'Yes' if context.get('is_mendelian_randomization') else 'No'}",
                    f"  Full text required: {'Yes' if context.get('needs_full_text') else 'No'}",
                    f"  Missing quantitative fields: {', '.join(map(str, context.get('missing_quantitative_fields') or [])) or 'None'}",
                ]
            )

    report_lines.extend(
        [
            "",
            "AUDIT FILES",
            "-----------",
            f"All unsaved candidate PMIDs: {candidate_path.name}",
            f"All first- and second-screen exclusions: {exclusion_path.name}",
            f"Machine-readable audit packet: {output_dir}",
        ]
    )
    report_path.write_text("\n".join(report_lines) + "\n", encoding="utf-8")

    candidate_lines = [
        "Unsaved PubMed candidates before relevance screening",
        "====================================================",
        "PMID | Published date | Candidate contexts | Title",
    ]
    for article in sorted(articles, key=lambda item: int(item.get("pmid") or 0)):
        contexts = "; ".join(
            f"{item['exposure']} / {item['cancer']} / Incidence"
            for item in article.get("candidate_contexts", [])
        )
        candidate_lines.append(
            f"{article.get('pmid')} | {article.get('published_date') or 'Unknown'} | {contexts} | {one_line(article.get('title'))}"
        )
    candidate_path.write_text("\n".join(candidate_lines) + "\n", encoding="utf-8")

    exclusion_lines = [
        "MetaGut new-study exclusion ledger",
        "====================================",
        "PMID | Published date | Screen | Code | Exposure | Cancer | Reason",
    ]
    exclusion_lines.extend(
        f"{item['pmid']} | {item['published_date']} | {item['screen_layer']} | {item['exclusion_code']} | "
        f"{item['exposure']} | {item['cancer']} | {one_line(item['reason'])}"
        for item in exclusions
    )
    exclusion_path.write_text("\n".join(exclusion_lines) + "\n", encoding="utf-8")

    summary = {
        "new_studies_report": str(report_path),
        "candidate_pmids_report": str(candidate_path),
        "exclusion_report": str(exclusion_path),
        "eligible_contexts": len(included),
        "eligible_pmids": len(contexts_by_pmid),
        "exclusion_contexts": len(exclusions),
    }
    print(json.dumps(summary, indent=2))
    return summary


def jats_to_text(xml_bytes: bytes) -> str:
    """Retired unbound parser retained only for an explicit fail-closed error."""
    raise RuntimeError(
        "JATS extraction requires expected PMCID/PMID and a verification receipt; "
        "use validate_and_extract_jats or persist_verified_pmc_source"
    )


def persist_verified_pmc_source(
    full_text_dir: Path,
    *,
    pmcid: str,
    pmid: str,
    xml_bytes: bytes,
) -> dict[str, Any]:
    """Atomically publish XML, direct-body text, then its verification receipt."""
    normalized_pmcid = str(pmcid).upper()
    if isinstance(xml_bytes, str):
        xml_bytes = xml_bytes.encode("utf-8")
    if not isinstance(xml_bytes, bytes):
        raise ValueError("PMC XML response must be bytes or UTF-8 text")
    text, receipt = validate_and_extract_jats(
        xml_bytes,
        expected_pmcid=normalized_pmcid,
        expected_pmid=str(pmid),
        minimum_characters=PMC_MINIMUM_TEXT_CHARACTERS,
    )
    full_text_dir.mkdir(parents=True, exist_ok=True)
    xml_path = full_text_dir / f"{normalized_pmcid}.xml"
    text_path = full_text_dir / f"{normalized_pmcid}.txt"
    receipt_path = full_text_dir / f"{normalized_pmcid}.receipt.json"
    xml_tmp = xml_path.with_suffix(xml_path.suffix + ".tmp")
    text_tmp = text_path.with_suffix(text_path.suffix + ".tmp")
    receipt_tmp = receipt_path.with_suffix(receipt_path.suffix + ".tmp")
    xml_tmp.write_bytes(xml_bytes)
    text_tmp.write_text(text + "\n", encoding="utf-8")
    receipt_tmp.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    xml_tmp.replace(xml_path)
    text_tmp.replace(text_path)
    # Receipt last: a crash can leave an incomplete untrusted pair, never a
    # receipt that validates bytes which were not durably published.
    receipt_tmp.replace(receipt_path)
    return receipt


def persist_verified_pmc_html_source(
    full_text_dir: Path,
    *,
    pmcid: str,
    pmid: str,
    html_bytes: bytes,
) -> dict[str, Any]:
    """Atomically publish canonical PMC HTML, extracted text, then its receipt."""
    normalized_pmcid = str(pmcid).upper()
    if isinstance(html_bytes, str):
        html_bytes = html_bytes.encode("utf-8")
    if not isinstance(html_bytes, bytes):
        raise ValueError("PMC HTML response must be bytes or UTF-8 text")
    text, receipt = validate_and_extract_pmc_html(
        html_bytes,
        expected_pmcid=normalized_pmcid,
        expected_pmid=str(pmid),
        minimum_characters=PMC_MINIMUM_TEXT_CHARACTERS,
    )
    full_text_dir.mkdir(parents=True, exist_ok=True)
    html_path = full_text_dir / f"{normalized_pmcid}.html"
    text_path = full_text_dir / f"{normalized_pmcid}.txt"
    receipt_path = full_text_dir / f"{normalized_pmcid}.receipt.json"
    html_tmp = html_path.with_suffix(html_path.suffix + ".tmp")
    text_tmp = text_path.with_suffix(text_path.suffix + ".tmp")
    receipt_tmp = receipt_path.with_suffix(receipt_path.suffix + ".tmp")
    html_tmp.write_bytes(html_bytes)
    text_tmp.write_text(text + "\n", encoding="utf-8")
    receipt_tmp.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    html_tmp.replace(html_path)
    text_tmp.replace(text_path)
    receipt_tmp.replace(receipt_path)
    return receipt


def persist_verified_pmc_pdf_source(
    full_text_dir: Path,
    *,
    pmcid: str,
    pmid: str,
    title: str,
    doi: str,
    source_html_bytes: bytes,
    pdf_bytes: bytes,
) -> dict[str, Any]:
    """Atomically publish an official PMC-linked PDF, text, and receipt."""
    normalized_pmcid = str(pmcid).upper()
    text, receipt = validate_and_extract_pmc_pdf(
        source_html_bytes,
        pdf_bytes,
        expected_pmcid=normalized_pmcid,
        expected_pmid=str(pmid),
        expected_title=str(title),
        expected_doi=str(doi),
    )
    full_text_dir.mkdir(parents=True, exist_ok=True)
    source_path = full_text_dir / f"{normalized_pmcid}.source.html"
    pdf_path = full_text_dir / f"{normalized_pmcid}.pdf"
    text_path = full_text_dir / f"{normalized_pmcid}.txt"
    receipt_path = full_text_dir / f"{normalized_pmcid}.receipt.json"
    artifacts = (
        (source_path, source_html_bytes),
        (pdf_path, pdf_bytes),
        (text_path, (text + "\n").encode("utf-8")),
        (
            receipt_path,
            json.dumps(receipt, ensure_ascii=False, indent=2).encode("utf-8"),
        ),
    )
    temporary_paths = []
    for path, material in artifacts:
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_bytes(material)
        temporary_paths.append((temporary, path))
    # Publish the receipt last so a crash can leave only an untrusted partial set.
    for temporary, path in temporary_paths[:-1]:
        temporary.replace(path)
    temporary_paths[-1][0].replace(temporary_paths[-1][1])
    return receipt


class PmcSourceFetchError(RuntimeError):
    """Network-source failure carrying the exact number of attempted requests."""

    def __init__(self, message: str, request_count: int) -> None:
        self.request_count = int(request_count)
        super().__init__(message)


def fetch_pmc_full_text(pmcid: str) -> tuple[bytes, int]:
    """Fetch one complete PMC response and report every attempted request."""
    last_error: Exception | None = None
    request_count = 0
    public_retry_after_key_rejection = False
    # Four ordinary attempts plus one reserved slot for the sole public retry
    # that may follow a keyed HTTP 400.
    for attempt in range(5):
        attempted_api_key = str(Entrez.api_key or "") or None
        try:
            NCBI_RATE_LIMITER.wait()
            request_count += 1
            ncbi_resilience.wait_for_cooldown()
            attempted_api_key = ncbi_resilience.request_key(Entrez)
            with Entrez.efetch(api_key=attempted_api_key, db="pmc", id=pmcid, retmode="xml") as handle:
                return handle.read(), request_count
        except Exception as exc:  # pragma: no cover - network retry path
            last_error = exc
            if reject_invalid_ncbi_api_key(exc, attempted_api_key):
                public_retry_after_key_rejection = True
                continue
            if public_retry_after_key_rejection:
                break
            if not _retryable_ncbi_request_failure(exc) or attempt >= 3:
                break
            time.sleep(2 ** attempt)
    raise PmcSourceFetchError(
        f"PMC EFetch failed after {request_count} request(s) for {pmcid}: "
        f"{last_error}",
        request_count,
    )


def fetch_pmc_html_full_text(pmcid: str) -> tuple[bytes, int]:
    """Fetch one canonical official PMC HTML article with explicit retries."""
    normalized_pmcid = str(pmcid).upper()
    url = f"https://pmc.ncbi.nlm.nih.gov/articles/{normalized_pmcid}/"
    headers = {
        "Accept": "text/html,application/xhtml+xml",
        "User-Agent": (
            "MetaGutEvidenceScreen/1.0 "
            f"({Entrez.email or 'contact unavailable'})"
        ),
    }
    last_error: Exception | None = None
    request_count = 0
    for attempt in range(4):
        try:
            NCBI_RATE_LIMITER.wait()
            request_count += 1
            response = httpx.get(
                url,
                headers=headers,
                timeout=httpx.Timeout(60.0),
                follow_redirects=False,
            )
            response.raise_for_status()
            content_type = str(response.headers.get("content-type") or "").casefold()
            if "text/html" not in content_type:
                raise RuntimeError(
                    f"PMC HTML returned unexpected content type {content_type!r}"
                )
            return response.content, request_count
        except Exception as exc:  # pragma: no cover - network retry path
            last_error = exc
            if not _retryable_ncbi_request_failure(exc):
                break
            if attempt < 3:
                time.sleep(2 ** attempt)
    raise PmcSourceFetchError(
        f"PMC HTML fetch failed after {request_count} request(s) for {pmcid}: "
        f"{last_error}",
        request_count,
    )


FULL_TEXT_MANUAL_EXCLUSIONS_FILENAME = "full_text_manual_exclusions.json"
FINAL_MANUAL_EXCLUSIONS_FILENAME = "final_manual_exclusions.json"
POOLABILITY_ADJUDICATIONS_FILENAME = "poolability_adjudications.json"
FULL_TEXT_SOURCE_DEFERRALS_FILENAME = (
    "full_text_source_unavailable_deferrals.json"
)


def load_full_text_source_deferrals(
    output_dir: Path,
    second_packet: Mapping[str, Any],
    second_sha256: str,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Load the one explicitly authorized, non-scientific source deferral."""
    path = output_dir / FULL_TEXT_SOURCE_DEFERRALS_FILENAME
    if not path.is_file():
        return {}, {}
    packet = load_json(path, {})
    allowed_packet_fields = {
        "schema_version",
        "authorization_scope",
        "source_second_screen_sha256",
        "created_at",
        "source_audit_artifact",
        "source_audit_artifact_sha256",
        "source_audit_sha256",
        "source_gate",
        "authoritative_routes",
        "records",
        "record_context_ids_digest",
        "records_digest",
        "policy",
        "packet_digest",
    }
    if set(packet) != allowed_packet_fields or packet.get("schema_version") != 1:
        raise RuntimeError("Full-text source-deferral ledger schema is invalid")
    if packet.get("authorization_scope") != (
        "narrow_fail_closed_source_unavailable_deferral_for_exact_"
        "PMC12917217_contexts"
    ):
        raise RuntimeError("Full-text source-deferral authorization is out of scope")
    if packet.get("source_second_screen_sha256") != second_sha256:
        raise RuntimeError("Full-text source deferral is not bound to exact Sol R2")
    if packet.get("packet_digest") != digest_json(
        {key: value for key, value in packet.items() if key != "packet_digest"}
    ):
        raise RuntimeError("Full-text source-deferral packet digest is invalid")

    audit_name = str(packet.get("source_audit_artifact") or "")
    if audit_name != "pmc12917217_embargo_audit.json":
        raise RuntimeError("Full-text source-deferral audit path is invalid")
    audit_path = output_dir / audit_name
    if not audit_path.is_file() or artifact_sha256(audit_path) != packet.get(
        "source_audit_artifact_sha256"
    ):
        raise RuntimeError("Full-text source-deferral audit artifact is stale")
    audit = load_json(audit_path, {})
    if (
        audit.get("audit_type") != "exact_authoritative_embargo_source_audit"
        or audit.get("source_second_screen_sha256") != second_sha256
        or audit.get("pmcid") != "PMC12917217"
        or audit.get("pmid") != "41391639"
        or audit.get("release_date") != "2026-12-12"
        or audit.get("r3_source_status")
        != "irrecoverable_before_pmc_embargo_release"
        or audit.get("luna_calls_for_record") != 0
        or audit.get("audit_sha256") != packet.get("source_audit_sha256")
        or audit.get("audit_sha256")
        != digest_json(
            {key: value for key, value in audit.items() if key != "audit_sha256"}
        )
    ):
        raise RuntimeError("Full-text source-deferral audit identity is invalid")

    all_expected = expected_full_text_contexts(second_packet)
    exact_context_ids = {
        "41391639|Plant-based diet|Colorectal cancer",
        "41391639|Plant-based diet|Pancreatic cancer",
    }
    records = packet.get("records")
    if not isinstance(records, list) or len(records) != 2:
        raise RuntimeError("Full-text source deferral must contain exactly two records")
    if packet.get("records_digest") != digest_json(records):
        raise RuntimeError("Full-text source-deferral record digest is invalid")
    record_fields = {
        "context_id",
        "pmid",
        "pmcid",
        "exposure",
        "cancer",
        "outcome",
        "status",
        "reason_code",
        "reason",
        "release_date",
        "resume_not_before",
        "resumable",
        "scientific_decision",
        "model_decision",
        "screening_model",
        "model_calls",
        "included_in_scientific_results",
        "included_in_cost_denominator",
        "source_audit_sha256",
    }
    by_context: dict[str, dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, dict) or set(record) != record_fields:
            raise RuntimeError("Full-text source-deferral record schema is invalid")
        context_id = str(record.get("context_id") or "")
        source = all_expected.get(context_id)
        if context_id in by_context or source is None:
            raise RuntimeError("Full-text source deferral has duplicate/unknown context")
        if any(
            record.get(field) != source.get(field)
            for field in ("pmid", "pmcid", "exposure", "cancer", "outcome")
        ):
            raise RuntimeError("Full-text source-deferral metadata differs from Sol R2")
        if (
            record.get("pmid") != "41391639"
            or record.get("pmcid") != "PMC12917217"
            or record.get("status") != "UNRESOLVED_SOURCE_WORK"
            or record.get("reason_code") != "PMC_EMBARGO"
            or not one_line(record.get("reason"))
            or record.get("release_date") != "2026-12-12"
            or record.get("resume_not_before") != "2026-12-12"
            or record.get("resumable") is not True
            or record.get("scientific_decision") is not None
            or record.get("model_decision") is not None
            or record.get("screening_model") is not None
            or record.get("model_calls") != 0
            or record.get("included_in_scientific_results") is not False
            or record.get("included_in_cost_denominator") is not False
            or record.get("source_audit_sha256") != audit.get("audit_sha256")
        ):
            raise RuntimeError("Full-text source deferral violates zero-decision policy")
        by_context[context_id] = dict(record)
    if set(by_context) != exact_context_ids or set(audit.get("contexts") or []) != exact_context_ids:
        raise RuntimeError("Full-text source deferral differs from exact authorization")
    if packet.get("record_context_ids_digest") != digest_strings(by_context):
        raise RuntimeError("Full-text source-deferral context digest is invalid")
    if date.today() >= date.fromisoformat("2026-12-12"):
        raise RuntimeError(
            "PMC12917217 deferral reached its resume date; retry authoritative sources"
        )

    routes = packet.get("authoritative_routes")
    expected_routes = {
        "pmc_canonical",
        "efetch_jats",
        "oai",
        "bioc",
        "oa_service_docs",
        "article_dataset_docs",
        "doi",
        "publisher_linkinghub",
        "publisher",
    }
    if not isinstance(routes, list) or {
        str(item.get("route") or "") for item in routes if isinstance(item, dict)
    } != expected_routes:
        raise RuntimeError("Full-text source deferral lacks authoritative route audit")
    for route in routes:
        if (
            not isinstance(route, dict)
            or set(route) != {"route", "url", "http_status", "result", "body_sha256"}
            or not one_line(route.get("url"))
            or isinstance(route.get("http_status"), bool)
            or not isinstance(route.get("http_status"), int)
            or not one_line(route.get("result"))
            or not re.fullmatch(r"[0-9a-f]{64}", str(route.get("body_sha256") or ""))
        ):
            raise RuntimeError("Full-text authoritative-route receipt is invalid")

    all_pmcids = {
        str(item.get("pmcid") or "").upper() for item in all_expected.values()
    }
    deferred_pmcids = {
        str(item.get("pmcid") or "").upper() for item in by_context.values()
    }
    gate = packet.get("source_gate")
    expected_gate = {
        "required_pmcids": len(all_pmcids),
        "receipt_bound_pmcids": len(all_pmcids - deferred_pmcids),
        "source_unavailable_pmcids": len(deferred_pmcids),
        "required_contexts": len(all_expected),
        "screenable_contexts": len(all_expected) - len(by_context),
        "deferred_contexts": len(by_context),
    }
    if gate != expected_gate:
        raise RuntimeError("Full-text source-deferral gate accounting is invalid")
    return packet, by_context


def full_text_deferral_binding(
    ledger: Mapping[str, Any],
    records: Mapping[str, Mapping[str, Any]],
    *,
    ledger_sha256: str | None,
) -> dict[str, Any]:
    if not records:
        return {}
    ordered = [dict(records[key]) for key in sorted(records)]
    return {
        "source_deferral_ledger": FULL_TEXT_SOURCE_DEFERRALS_FILENAME,
        "source_deferral_ledger_sha256": str(ledger_sha256 or ""),
        "source_unavailable_deferrals": ordered,
        "source_unavailable_context_ids_digest": digest_strings(records),
        "source_unavailable_records_digest": digest_json(ordered),
        "all_gated_contexts": int(ledger["source_gate"]["required_contexts"]),
        "screenable_contexts": int(ledger["source_gate"]["screenable_contexts"]),
        "source_unavailable_contexts": len(records),
    }


def packet_source_deferrals(
    second_packet: Mapping[str, Any],
    packet: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Validate the sealed packet's non-scientific source-deferral binding."""
    records = packet.get("source_unavailable_deferrals")
    if records is None:
        return {}
    if not isinstance(records, list):
        raise RuntimeError("Full-text packet source deferrals must be a list")
    all_expected = expected_full_text_contexts(second_packet)
    by_context: dict[str, dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, dict):
            raise RuntimeError("Full-text packet source-deferral record is invalid")
        context_id = str(record.get("context_id") or "")
        source = all_expected.get(context_id)
        if context_id in by_context or source is None:
            raise RuntimeError("Full-text packet source deferral is duplicate/unknown")
        if any(
            record.get(field) != source.get(field)
            for field in ("pmid", "pmcid", "exposure", "cancer", "outcome")
        ):
            raise RuntimeError("Full-text packet source-deferral metadata is invalid")
        if (
            record.get("status") != "UNRESOLVED_SOURCE_WORK"
            or record.get("model_calls") != 0
            or record.get("scientific_decision") is not None
            or record.get("model_decision") is not None
            or record.get("included_in_scientific_results") is not False
            or record.get("included_in_cost_denominator") is not False
        ):
            raise RuntimeError("Full-text packet source deferral has a decision/cost")
        by_context[context_id] = dict(record)
    if set(by_context) != {
        "41391639|Plant-based diet|Colorectal cancer",
        "41391639|Plant-based diet|Pancreatic cancer",
    }:
        raise RuntimeError("Full-text packet deferral differs from exact authorization")
    if (
        packet.get("source_deferral_ledger")
        != FULL_TEXT_SOURCE_DEFERRALS_FILENAME
        or not re.fullmatch(
            r"[0-9a-f]{64}",
            str(packet.get("source_deferral_ledger_sha256") or ""),
        )
        or packet.get("source_unavailable_context_ids_digest")
        != digest_strings(by_context)
        or packet.get("source_unavailable_records_digest")
        != digest_json([by_context[key] for key in sorted(by_context)])
        or packet.get("all_gated_contexts") != len(all_expected)
        or packet.get("screenable_contexts") != len(all_expected) - len(by_context)
        or packet.get("source_unavailable_contexts") != len(by_context)
    ):
        raise RuntimeError("Full-text packet source-deferral binding is invalid")
    return by_context


def full_text_input_material(
    second_sha256: str,
    source_manifest: Mapping[str, Any],
    deferral_binding: Mapping[str, Any],
) -> dict[str, Any]:
    material: dict[str, Any] = {
        "second_screen_sha256": second_sha256,
        "source_manifest": source_manifest,
    }
    if deferral_binding:
        material.update(
            {
                "source_deferral_ledger_sha256": deferral_binding[
                    "source_deferral_ledger_sha256"
                ],
                "source_unavailable_context_ids_digest": deferral_binding[
                    "source_unavailable_context_ids_digest"
                ],
                "source_unavailable_records_digest": deferral_binding[
                    "source_unavailable_records_digest"
                ],
            }
        )
    return material


def _load_manual_exclusions(
    path: Path,
    contexts: list[dict[str, Any]],
    label: str,
) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    packet = load_json(path, {})
    if packet.get("schema_version") != 1 or not isinstance(packet.get("exclusions"), list):
        raise ValueError(f"Invalid {label} exclusion packet: {path}")
    expected = {str(item.get("context_id") or "") for item in contexts}
    exclusions: dict[str, dict[str, str]] = {}
    for item in packet["exclusions"]:
        if not isinstance(item, dict):
            raise ValueError("Manual full-text exclusions must be objects")
        context_id = str(item.get("context_id") or "")
        exclusion_code = str(item.get("exclusion_code") or "").strip().upper()
        reason = one_line(item.get("reason"))
        if context_id not in expected:
            raise ValueError(f"Manual full-text exclusion has unknown context: {context_id!r}")
        if context_id in exclusions:
            raise ValueError(f"Duplicate manual full-text exclusion: {context_id}")
        if exclusion_code not in EXCLUSION_CODES:
            raise ValueError(
                f"Invalid manual full-text exclusion code for {context_id}: {exclusion_code!r}"
            )
        if not reason:
            raise ValueError(f"Manual full-text exclusion lacks a reason: {context_id}")
        recorded_at = one_line(
            item.get("recorded_at") or packet.get("recorded_at")
        )
        if not recorded_at:
            raise ValueError(
                f"Manual {label} exclusion lacks recorded_at: {context_id}"
            )
        exclusions[context_id] = {
            "exclusion_code": exclusion_code,
            "reason": reason,
            "recorded_at": recorded_at,
        }
    return exclusions


def load_manual_full_text_exclusions(
    output_dir: Path,
    contexts: list[dict[str, Any]],
) -> dict[str, dict[str, str]]:
    """Load audited, run-specific full-text exclusions without hard-coded PMIDs."""
    return _load_manual_exclusions(
        output_dir / FULL_TEXT_MANUAL_EXCLUSIONS_FILENAME,
        contexts,
        "manual full-text",
    )


def load_manual_final_exclusions(
    output_dir: Path,
    contexts: list[dict[str, Any]],
) -> dict[str, dict[str, str]]:
    """Load audited final exclusions such as selected duplicate publications."""
    return _load_manual_exclusions(
        output_dir / FINAL_MANUAL_EXCLUSIONS_FILENAME,
        contexts,
        "manual final",
    )


def load_poolability_adjudications(
    output_dir: Path,
    contexts: list[dict[str, Any]],
) -> dict[str, dict[str, str]]:
    """Load audited non-quality barriers that must remain non-poolable."""
    path = output_dir / POOLABILITY_ADJUDICATIONS_FILENAME
    if not path.exists():
        return {}
    packet = load_json(path, {})
    if packet.get("schema_version") != 1:
        raise RuntimeError(f"Invalid poolability adjudication schema in {path}")
    recorded_at = str(packet.get("recorded_at") or "").strip()
    if not recorded_at:
        raise RuntimeError(f"Poolability adjudications require recorded_at in {path}")
    allowed = {str(item.get("context_id") or "") for item in contexts}
    adjudications: dict[str, dict[str, str]] = {}
    for entry in packet.get("adjudications", []):
        context_id = str(entry.get("context_id") or "").strip()
        reason = one_line(entry.get("reason"))
        if context_id not in allowed:
            raise RuntimeError(
                f"Unknown poolability-adjudication context {context_id!r} in {path}"
            )
        if context_id in adjudications:
            raise RuntimeError(
                f"Duplicate poolability-adjudication context {context_id!r} in {path}"
            )
        if not reason:
            raise RuntimeError(
                f"Poolability adjudication {context_id!r} requires a reason"
            )
        adjudications[context_id] = {
            "reason": reason,
            "recorded_at": recorded_at,
        }
    return adjudications


def full_text_review(output_dir: Path, force: bool = False) -> dict[str, Any]:
    output_path = output_dir / "full_text_review.json"
    progress_path = output_dir / "full_text_review_progress.json"
    failure_path = output_dir / "full_text_review_errors.json"
    load_runtime_environment()
    model_name = configured_screening_model("full_text")
    existing_packet = {} if force else load_json(output_path, {})
    lineage = validate_abstract_screen_lineage(output_dir)
    second_packet = lineage["second_packet"]
    second_sha256 = lineage["second_screen_sha256"]
    all_contexts = [
        item
        for item in second_packet.get("results", [])
        if item.get("eligibility") == "INCLUDE" and item.get("needs_full_text") and item.get("pmcid")
    ]
    deferral_ledger, source_deferrals = load_full_text_source_deferrals(
        output_dir,
        second_packet,
        second_sha256,
    )
    deferral_binding = full_text_deferral_binding(
        deferral_ledger,
        source_deferrals,
        ledger_sha256=(
            artifact_sha256(output_dir / FULL_TEXT_SOURCE_DEFERRALS_FILENAME)
            if source_deferrals
            else None
        ),
    )
    contexts = [
        item
        for item in all_contexts
        if str(item.get("context_id") or "") not in source_deferrals
    ]
    source_requirements = full_text_source_requirements(contexts)
    candidates = lineage["candidates_packet"]
    source_identities = full_text_source_identities(candidates, contexts)
    manual_exclusions = load_manual_full_text_exclusions(output_dir, contexts)
    expected_context_ids = {str(item.get("context_id") or "") for item in contexts}
    existing_context_ids = {
        str(item.get("context_id") or "")
        for item in existing_packet.get("results", [])
    }
    full_text_dir = output_dir / "full_text"
    cached_sources = full_text_source_manifest(
        full_text_dir,
        source_requirements,
        expected_identities=source_identities,
    )
    cached_source_manifest = cached_sources[1] if cached_sources is not None else None
    cached_input_digest = (
        stage_input_digest(
            "full_text",
            model_name,
            full_text_input_material(
                second_sha256,
                cached_source_manifest,
                deferral_binding,
            ),
        )
        if cached_source_manifest is not None
        else None
    )
    existing_has_verified_luna_reviews = all(
        item.get("pmc_source_status") in {"full_text", pdf_only_policy.STATUS}
        and not item.get("manual_adjudication")
        for item in existing_packet.get("results", [])
    )
    existing_lineage_matches = bool(
        existing_packet
        and cached_input_digest is not None
        and existing_packet.get("input_digest") == cached_input_digest
        and existing_packet.get("source_second_screen_sha256") == second_sha256
        and existing_packet.get("source_manifest") == cached_source_manifest
        and all(
            existing_packet.get(key) == value
            for key, value in deferral_binding.items()
        )
    )
    if existing_lineage_matches:
        if not screen_packet_is_reusable(existing_packet, "full_text"):
            raise RuntimeError("Current-generation full-text packet is invalid")
        validate_full_text_screen_packet(second_packet, existing_packet)
    elif existing_packet:
        raise RuntimeError(
            "Stale full-text packet belongs to a different input/source "
            "generation; use a new output directory or explicit --force"
        )
    if (
        cached_input_digest is not None
        and screen_packet_is_reusable(existing_packet, "full_text")
        and existing_packet.get("input_digest") == cached_input_digest
        and existing_packet.get("source_second_screen_sha256") == second_sha256
        and existing_packet.get("source_manifest") == cached_source_manifest
        and all(
            existing_packet.get(key) == value
            for key, value in deferral_binding.items()
        )
        and existing_context_ids == expected_context_ids
        and not manual_exclusions
        and existing_has_verified_luna_reviews
        and all(
            item.get("status") in {"full_text", pdf_only_policy.STATUS}
            for item in cached_source_manifest.values()
        )
    ):
        write_run_cost_report(output_dir)
        print(f"Using existing full-text review packet: {output_path}")
        return existing_packet
    if not contexts:
        source_manifest: dict[str, dict[str, Any]] = {}
        input_digest = stage_input_digest(
            "full_text",
            model_name,
            full_text_input_material(
                second_sha256,
                source_manifest,
                deferral_binding,
            ),
        )
        packet = {
            "schema_version": 1,
            "protocol_version": SCREENING_PROTOCOL_VERSION,
            "model": model_name,
            "input_digest": input_digest,
            "source_second_screen_sha256": second_sha256,
            "source_manifest": source_manifest,
            **deferral_binding,
            "created_at": datetime.now().astimezone().isoformat(),
            "contexts": 0,
            "results": [],
            "ncbi_requests": 0,
            "usage": empty_stage_usage("full_text"),
        }
        seal_stage_packet(
            packet,
            stage="full_text",
            results=[],
            expected_context_ids=(),
        )
        validate_full_text_screen_packet(second_packet, packet)
        save_json(output_path, packet)
        write_run_cost_report(output_dir)
        return packet

    api_key_status = configure_entrez(
        validate_api_key=(
            candidates.get("run_mode") != "included_reclassification"
        )
    )
    full_text_dir.mkdir(parents=True, exist_ok=True)
    contexts_by_pmcid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in contexts:
        contexts_by_pmcid[str(item["pmcid"]).upper()].append(item)

    ncbi_requests = 0
    fallback_audit_path = output_dir / "pmc_html_fallback_audit.json"
    fallback_audit = load_json(fallback_audit_path, {})
    fallback_records = {
        str(item.get("pmcid") or "").upper(): item
        for item in fallback_audit.get("records", [])
        if isinstance(item, dict) and item.get("pmcid")
    }
    def prepare_one_pmc_source(pmcid: str) -> int:
        existing_verified = None if force else full_text_source_manifest(
            full_text_dir,
            {pmcid: source_requirements[pmcid]},
            expected_identities={pmcid: source_identities[pmcid]},
        )
        if existing_verified is not None:
            receipt = existing_verified[1][pmcid]
            if receipt.get("source_format") != "pmc_pdf":
                return 0  # Complete HTML/JATS always takes precedence.
        # This stage is reached only after the completed-packet reuse gate.
        # A cached PDF never authorizes a new model review. Explicit, exact-
        # identity frozen stubs may establish the zero-call policy exclusion;
        # otherwise retry the official text routes and keep failures unresolved.
        for suffix, source_format in (("source.html", "html"), ("html", "html"),
                                      ("jats_rejected.xml", "xml"), ("xml", "xml")):
            source = full_text_dir / f"{pmcid}.{suffix}"
            if source.is_file() and pdf_only_policy.persist_pdf_only_source(
                full_text_dir, source.read_bytes(), source_format, pmcid=pmcid,
                pmid=source_requirements[pmcid], identity=source_identities[pmcid],
            ) is not None:
                return 0
        source_requests = 0
        try:
            xml_bytes, request_count = fetch_pmc_full_text(pmcid)
            source_requests += request_count
            try:
                persist_verified_pmc_source(
                    full_text_dir,
                    pmcid=pmcid,
                    pmid=source_requirements[pmcid],
                    xml_bytes=xml_bytes,
                )
            except ValueError as exc:
                jats_error = one_line(exc)
                if pdf_only_policy.persist_pdf_only_source(
                    full_text_dir, xml_bytes, "xml", pmcid=pmcid,
                    pmid=source_requirements[pmcid], identity=source_identities[pmcid],
                ) is not None:
                    return source_requests
                if not (
                    "must have exactly one direct body" in jats_error
                    or "direct main-article body is incomplete" in jats_error
                ):
                    raise
                rejected_path = full_text_dir / f"{pmcid}.jats_rejected.xml"
                rejected_tmp = rejected_path.with_suffix(rejected_path.suffix + ".tmp")
                rejected_tmp.write_bytes(xml_bytes)
                rejected_tmp.replace(rejected_path)
                try:
                    html_bytes, html_request_count = fetch_pmc_html_full_text(pmcid)
                except PmcSourceFetchError as html_exc:
                    source_requests += html_exc.request_count
                    raise
                source_requests += html_request_count
                try:
                    receipt = persist_verified_pmc_html_source(
                        full_text_dir,
                        pmcid=pmcid,
                        pmid=source_requirements[pmcid],
                        html_bytes=html_bytes,
                    )
                except ValueError:
                    if pdf_only_policy.persist_pdf_only_source(
                        full_text_dir, html_bytes, "html", pmcid=pmcid,
                        pmid=source_requirements[pmcid], identity=source_identities[pmcid],
                    ) is not None:
                        return source_requests
                    raise
                fallback_records[pmcid] = {
                    "pmcid": pmcid,
                    "pmid": source_requirements[pmcid],
                    "source_format": "pmc_html",
                    "source_url": (
                        f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
                    ),
                    "reason": "official_efetch_jats_lacked_a_complete_direct_body",
                    "jats_validation_error": jats_error,
                    "jats_bytes": len(xml_bytes),
                    "jats_sha256": hashlib.sha256(xml_bytes).hexdigest(),
                    "jats_artifact": rejected_path.name,
                    "html_bytes": len(html_bytes),
                    "html_sha256": hashlib.sha256(html_bytes).hexdigest(),
                    "html_receipt_sha256": receipt["receipt_sha256"],
                    "efetch_requests": request_count,
                    "html_requests": html_request_count,
                    "recorded_at": datetime.now().astimezone().isoformat(),
                }
                save_json(
                    fallback_audit_path,
                    {
                        "schema_version": 1,
                        "policy": (
                            "Use canonical official PMC HTML only when exact-identity "
                            "EFetch JATS lacks a complete direct body; validate one "
                            "substantive non-abstract main article body and bind all "
                            "persisted bytes with a cryptographic receipt."
                        ),
                        "records": [
                            fallback_records[key]
                            for key in sorted(fallback_records)
                        ],
                    },
                )
        except Exception as exc:
            if isinstance(exc, PmcSourceFetchError) and source_requests == 0:
                source_requests += exc.request_count
            wrapped = PmcSourceFetchError(
                f"Official PMC source preparation failed for {pmcid}: "
                f"{type(exc).__name__}: {one_line(exc)}",
                source_requests,
            )
            raise wrapped from exc
        return source_requests

    retrieval_failures: list[dict[str, Any]] = []
    for pmcid in sorted(contexts_by_pmcid):
        try:
            ncbi_requests += prepare_one_pmc_source(pmcid)
        except PmcSourceFetchError as exc:
            ncbi_requests += exc.request_count
            retrieval_failures.append(
                {
                    "pmcid": pmcid,
                    "pmid": source_requirements[pmcid],
                    "context_ids": sorted(
                        str(item["context_id"])
                        for item in contexts_by_pmcid[pmcid]
                    ),
                    "request_attempts_this_run": exc.request_count,
                    "error_type": type(exc.__cause__ or exc).__name__,
                    "error": one_line(exc.__cause__ or exc),
                    "recorded_at": datetime.now().astimezone().isoformat(),
                }
            )
            print(
                f"PMC source deferred: {pmcid}; {one_line(exc)}",
                flush=True,
            )
    if retrieval_failures:
        save_json(
            output_dir / "full_text_retrieval_failures.json",
            {
                "schema_version": 2,
                "recorded_at": datetime.now().astimezone().isoformat(),
                "model": model_name,
                "policy": (
                    "No Luna R3 call begins until every gated context has a "
                    "receipt-bound complete official PMC text or an auditable "
                    "zero-call PDF-only user-policy exclusion."
                ),
                "ncbi_requests_this_run": ncbi_requests,
                "failure_count": len(retrieval_failures),
                "failed_context_count": sum(
                    len(item["context_ids"]) for item in retrieval_failures
                ),
                "failures": retrieval_failures,
            },
        )
        raise RuntimeError(
            "Every PMCID-gated context must receive Luna review of verified full "
            "PMC content; source preparation remains unresolved for "
            + ", ".join(item["pmcid"] for item in retrieval_failures)
        )
    loaded_sources = full_text_source_manifest(
        full_text_dir,
        source_requirements,
        expected_identities=source_identities,
    )
    if loaded_sources is None:
        raise RuntimeError("One or more required PMC text artifacts are missing")
    source_texts, source_manifest = loaded_sources
    source_status = {
        pmcid: str(item["status"])
        for pmcid, item in source_manifest.items()
    }
    for pmcid in sorted(contexts_by_pmcid):
        print(
            f"PMC source ready: {pmcid} "
            f"({len(source_texts[pmcid]):,} characters; {source_status[pmcid]})",
            flush=True,
        )

    retrieval_failures = [
        {
            "pmcid": pmcid,
            "status": status,
            "characters": len(source_texts.get(pmcid, "")),
            "reason": "Verified complete PMC article text was not retrieved.",
        }
        for pmcid, status in source_status.items()
        if status not in {"full_text", pdf_only_policy.STATUS}
    ]
    if retrieval_failures:
        save_json(
            output_dir / "full_text_retrieval_failures.json",
            {
                "schema_version": 1,
                "recorded_at": datetime.now().astimezone().isoformat(),
                "model": model_name,
                "failures": retrieval_failures,
            },
        )
        raise RuntimeError(
            "Every PMCID-gated context must receive Luna review of verified full "
            "PMC content; retrieval failed for "
            + ", ".join(item["pmcid"] for item in retrieval_failures)
        )
    if manual_exclusions:
        raise RuntimeError(
            "Manual full-text exclusion cannot replace the required Luna PMC review"
        )

    input_digest = stage_input_digest(
        "full_text",
        model_name,
        full_text_input_material(
            second_sha256,
            source_manifest,
            deferral_binding,
        ),
    )

    reviewable_contexts = [item for item in contexts
                           if source_status[str(item["pmcid"]).upper()] == "full_text"]
    # A policy-only stage must not configure or invoke the model client.
    client, model = configure_cornell("full_text") if reviewable_contexts else (None, model_name)
    progress_packet = {} if force else load_json(progress_path, {})
    progress_lineage_matches = bool(
        progress_packet
        and progress_packet.get("input_digest") == input_digest
        and progress_packet.get("source_second_screen_sha256") == second_sha256
        and progress_packet.get("source_manifest") == source_manifest
        and all(
            progress_packet.get(key) == value
            for key, value in deferral_binding.items()
        )
    )
    if progress_lineage_matches:
        if not screen_packet_is_reusable(progress_packet, "full_text"):
            raise RuntimeError("Current-generation full-text progress is invalid")
        validate_full_text_screen_packet(
            second_packet,
            progress_packet,
            progress=True,
        )
    else:
        if progress_packet:
            raise RuntimeError(
                "Stale full-text progress belongs to a different input/source "
                "generation; use a new output directory or explicit --force"
            )
        progress_packet = {}
    usage = reconcile_usage_from_ledger(
        progress_packet.get("usage") or empty_stage_usage("full_text")
    )
    results_by_context = {
        context_id: item
        for context_id, item in progress_packet.get(
            "results_by_context", {}
        ).items()
        if context_id in expected_context_ids
    }

    for item in contexts:
        pmcid = str(item["pmcid"]).upper()
        if source_status[pmcid] == pdf_only_policy.STATUS:
            results_by_context[item["context_id"]] = pdf_only_policy.exclusion_result(item, source_manifest[pmcid])

    def checkpoint_full_text() -> dict[str, Any]:
        failure_audit = resolve_screening_failures(
            failure_path, "full_text", results_by_context
        )
        progress_payload = {
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "model": model_name,
                "input_digest": input_digest,
                "source_second_screen_sha256": second_sha256,
                "source_manifest": source_manifest,
                **deferral_binding,
                "updated_at": datetime.now().astimezone().isoformat(),
                "usage": snapshot_usage(usage),
                "results_by_context": results_by_context,
                "failure_log": failure_path.name,
                "unresolved_failures": failure_audit.get("unresolved_count", 0),
            }
        seal_stage_packet(
            progress_payload,
            stage="full_text",
            results=list(results_by_context.values()),
            expected_context_ids=expected_context_ids,
            progress=True,
        )
        save_json(progress_path, progress_payload)
        return failure_audit

    def appraise_article(
        pmcid: str,
        exposure: str,
        article_contexts: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        pending = [item for item in article_contexts if item["context_id"] not in results_by_context]
        if not pending:
            return []
        if source_status[pmcid] != "full_text":
            raise RuntimeError(
                f"Verified complete PMC article text is unavailable for {pmcid}"
            )
        expected = {item["context_id"]: item for item in pending}
        compact_contexts = [
            {
                "context_id": item["context_id"],
                "pmid": item["pmid"],
                "pmcid": item["pmcid"],
                "title": item["title"],
                "exposure": item["exposure"],
                "cancer": item["cancer"],
                "outcome": "Incidence",
                "abstract_screen_reason": item["reason"],
                "reclassification_roles": item.get(
                    "reclassification_roles"
                ) or [],
                "approved_target_for_sources": item.get(
                    "approved_target_for_sources"
                ) or [],
                "classification_instruction": item.get(
                    "classification_instruction"
                ) or "",
                "r2_estimate_identity_digest": estimate_identity_digest(
                    item.get("extraction") or {}
                ),
                "r2_extraction": item.get("extraction") or {},
            }
            for item in pending
        ]
        prompt = (
            FULL_TEXT_INSTRUCTIONS
            + RECLASSIFICATION_ROLE_INSTRUCTIONS
            + "\n\nCONTEXTS:\n"
            + json.dumps(compact_contexts, ensure_ascii=False, separators=(",", ":"))
            + "\n\nFULL ARTICLE TEXT:\n"
            + source_texts[pmcid][:180000]
        )
        missing: set[str] = set(expected)
        returned: dict[str, dict[str, Any]] = {}
        validation_error = "model response was invalid"
        for validation_attempt in range(2):
            payload = cornell_json_call(
                client,
                model,
                FULL_TEXT_SYSTEM,
                prompt,
                usage,
                exposure=exposure,
                stage="full_text",
            )
            response_audit = persist_full_text_response_audit(
                output_dir, payload, input_digest=input_digest, model=model,
                exposure=exposure, pmcid=pmcid, usage=usage, prompt=prompt,
                source_manifest=source_manifest, expected_context_ids=expected,
            )
            validation_errors: list[dict[str, Any]] = []

            def validation_failure(cid: str | None, gate: str, error: ValueError) -> None:
                if response_audit is not None:
                    validation_errors.append({
                        "context_id": cid, "gate": gate,
                        "error_type": type(error).__name__, "error": one_line(error),
                    })
                    print(f"Full-text validation rejected {cid}: {gate}: {one_line(error)}", flush=True)

            try:
                raw_results = exact_model_results(payload, expected)
            except ValueError as exc:
                validation_error = str(exc)
                validation_failure(None, "exact_model_results", exc)
                persist_full_text_validation_audit(
                    response_audit, errors=validation_errors,
                    normalized_context_ids=(), group_accepted=False,
                )
                continue
            attempt_returned = {}
            for item in raw_results:
                cid = str(item.get("context_id") or "")
                status = re.sub(r"[^A-Z]+", "_", str(item.get("status") or "").strip().upper()).strip("_")
                if expected[cid].get("is_mendelian_randomization"):
                    status = "EXCLUDE"
                    item["exclusion_code"] = "S2-GENETIC-FOCUS"
                elif GENETIC_FOCUS_TITLE_PATTERN.search(str(expected[cid].get("title") or "")):
                    status = "EXCLUDE"
                    item["exclusion_code"] = "S2-GENETIC-FOCUS"
                if status not in {"INCLUDE_META", "ELIGIBLE_NOT_POOLABLE", "EXCLUDE"}:
                    print(f"Invalid full-text status for {cid}: {item.get('status')!r}", flush=True)
                    validation_failure(cid, "status", ValueError(f"Invalid full-text status: {item.get('status')!r}"))
                    continue
                exclusion_code = str(item.get("exclusion_code") or "").strip().upper() or None
                exclusion_metadata: dict[str, Any] = {}
                estimate_metadata: dict[str, Any] = {}
                reason = one_line(item.get("reason"))
                if status == "EXCLUDE":
                    try:
                        exclusion_code, reason, exclusion_metadata = normalize_full_text_exclusion(
                            item, expected[cid]
                        )
                    except ValueError as exc:
                        print(f"Invalid full-text exclusion for {cid}: {exc}", flush=True)
                        validation_failure(cid, "exclusion_code_or_reason", exc)
                        continue
                    extraction = None
                    jbi = None
                    reaffirmed = False
                    estimate_source = None
                else:
                    if not reason:
                        validation_failure(cid, "reason", ValueError("Eligible full-text result lacks a reason"))
                        continue
                    try:
                        reaffirmed = strict_bool(
                            item.get("reaffirms_r2_estimate"),
                            "reaffirms_r2_estimate",
                        )
                    except ValueError as exc:
                        validation_failure(cid, "reaffirms_r2_estimate", exc)
                        continue
                    try:
                        extraction, estimate_source, reaffirmed, estimate_metadata = merge_full_text_estimate(
                            expected[cid].get("extraction") or {}, item,
                            reaffirmed=reaffirmed, response_audit=response_audit,
                        )
                    except ValueError as exc:
                        validation_failure(cid, "estimate_bundle", exc)
                        continue
                    extraction = normalize_effective_extraction(extraction, item)
                    jbi = normalise_jbi(item.get("jbi"))
                    wald_item = {"extraction": extraction}
                    add_wald_confidence_interval(wald_item)
                    add_wald_p_value(wald_item)
                    extraction["estimate_identity_digest"] = (
                        estimate_identity_digest(extraction)
                    )
                    extraction["estimate_bundle_digest"] = (
                        estimate_bundle_digest(extraction)
                    )
                    status = (
                        "INCLUDE_META"
                        if is_poolable(extraction, jbi)
                        else "ELIGIBLE_NOT_POOLABLE"
                    )
                attempt_returned[cid] = {
                    **expected[cid],
                    "full_text_status": status,
                    "exclusion_code": exclusion_code if status == "EXCLUDE" else None,
                    "reason": reason,
                    "extraction": extraction,
                    "jbi": jbi,
                    "reaffirms_r2_estimate": reaffirmed,
                    "r2_estimate_identity_digest": estimate_identity_digest(
                        expected[cid].get("extraction") or {}
                    ),
                    "r3_estimate_source": estimate_source,
                    "full_text_characters_reviewed": min(len(source_texts[pmcid]), 180000),
                    "pmc_source_status": source_status[pmcid],
                    "pmc_source_receipt_sha256": source_manifest[pmcid][
                        "receipt_sha256"
                    ],
                    **exclusion_metadata,
                    **estimate_metadata,
                }
            missing = set(expected) - set(attempt_returned)
            persist_full_text_validation_audit(
                response_audit, errors=validation_errors,
                normalized_context_ids=attempt_returned, group_accepted=not missing,
            )
            if not missing:
                return list(attempt_returned.values())
            validation_error = f"normalized response omitted {sorted(missing)}"
            returned = {}
        raise ScreeningBatchError(
            f"Full-text appraisal for {pmcid} failed exact response validation: {validation_error}",
            missing,
            returned.values(),
        )

    completed = 0
    items = []
    all_review_groups = {
        (pmcid, str(context.get("exposure") or ""))
        for pmcid, article_contexts in contexts_by_pmcid.items()
        for context in article_contexts
        if source_status[pmcid] == "full_text"
    }
    for pmcid, article_contexts in sorted(contexts_by_pmcid.items()):
        contexts_by_exposure: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for context in article_contexts:
            contexts_by_exposure[str(context["exposure"])].append(context)
        items.extend(
            (pmcid, exposure, exposure_contexts)
            for exposure, exposure_contexts in sorted(contexts_by_exposure.items())
            if any(
                context["context_id"] not in results_by_context
                for context in exposure_contexts
            )
        )
    # A service outage may require a process-level pause after a durable
    # pass-0 checkpoint.  On resume, finish every never-attempted peer before
    # revisiting groups already represented in the unresolved failure ledger.
    # This reconstructs the original deferred-queue ordering without consuming
    # either bounded retry pass merely because the process was restarted.
    prior_failure_packet = load_json(failure_path, {})
    prior_failed_groups = {
        (str(pmcid).upper(), str(failure.get("exposure") or ""))
        for failure in prior_failure_packet.get("failures", [])
        if failure.get("status") == "unresolved"
        and int(failure.get("deferred_pass", -1)) == 0
        for pmcid in failure.get("pmcids") or []
    }
    if prior_failed_groups:
        items.sort(
            key=lambda job: (
                (str(job[0]).upper(), str(job[1])) in prior_failed_groups,
                str(job[0]).upper(),
                str(job[1]),
            )
        )
        never_attempted = sum(
            (str(job[0]).upper(), str(job[1])) not in prior_failed_groups
            for job in items
        )
        print(
            "Full-text outage resume order: "
            f"{never_attempted} never-attempted pass-0 peer group(s) before "
            f"{len(items) - never_attempted} previously deferred group(s).",
            flush=True,
        )
    # Full texts are expensive calls; sequential processing guarantees that each
    # completed result and its usage are checkpointed before the next call.
    def run_full_text_job(
        job: tuple[str, str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        return appraise_article(*job)

    def record_full_text_failure(
        job: Any, error: Exception, deferred_pass: int
    ) -> None:
        for item in getattr(error, "partial_results", ()):
            results_by_context[item["context_id"]] = item
        failure_audit = record_screening_failure(
            failure_path, "full_text", job, error, deferred_pass
        )
        progress_payload = {
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "model": model_name,
                "input_digest": input_digest,
                "source_second_screen_sha256": second_sha256,
                "source_manifest": source_manifest,
                **deferral_binding,
                "updated_at": datetime.now().astimezone().isoformat(),
                "usage": snapshot_usage(usage),
                "results_by_context": results_by_context,
                "failure_log": failure_path.name,
                "unresolved_failures": failure_audit.get("unresolved_count", 0),
            }
        seal_stage_packet(
            progress_payload,
            stage="full_text",
            results=list(results_by_context.values()),
            expected_context_ids=expected_context_ids,
            progress=True,
        )
        save_json(progress_path, progress_payload)
        write_run_cost_report(output_dir)
        location = failure_audit["failures"][-1]
        print(
            "Full-text review deferred: "
            f"exposure={location['exposure']!r}; "
            f"PMCIDs={','.join(location['pmcids']) or 'unknown'}; "
            f"failed_contexts={len(location['failed_context_ids']) or len(location['context_ids'])}; "
            f"error={location['error_type']}: {location['error']}",
            flush=True,
        )

    for _, group_results in deferred_screening_results(
        items,
        run_full_text_job,
        max_workers=1,
        label="Full-text review",
        on_failure=record_full_text_failure,
    ):
        for item in group_results:
            results_by_context[item["context_id"]] = item
        completed += 1
        checkpoint_full_text()
        write_run_cost_report(output_dir)
        print(
            f"Full-text progress: {completed}/{len(items)} exposure-specific review groups; "
            f"{len(results_by_context)} contexts; cost=${usage['calculated_cost_usd']:.6f}",
            flush=True,
        )

    results = sorted(results_by_context.values(), key=lambda item: item["context_id"])
    status_counts = defaultdict(int)
    for item in results:
        status_counts[item["full_text_status"]] += 1
    packet = {
        "schema_version": 1,
        "protocol_version": SCREENING_PROTOCOL_VERSION,
        "model": model_name,
        "input_digest": input_digest,
        "source_second_screen_sha256": second_sha256,
        "source_manifest": source_manifest,
        **deferral_binding,
        "created_at": datetime.now().astimezone().isoformat(),
        "ncbi_api_key_status": api_key_status,
        "ncbi_requests": ncbi_requests,
        "pmc_articles": len(contexts_by_pmcid),
        "llm_review_groups": len(all_review_groups),
        "contexts": len(results),
        "status_counts": dict(status_counts),
        "usage": snapshot_usage(usage),
        "failure_log": failure_path.name,
        "deferred_failure_events": len(
            load_json(failure_path, {}).get("failures", [])
        ),
        "unresolved_failures": 0,
        "results": results,
    }
    seal_stage_packet(
        packet,
        stage="full_text",
        results=results,
        expected_context_ids=expected_context_ids,
    )
    validate_full_text_screen_packet(second_packet, packet)
    save_json(output_path, packet)
    if progress_path.exists():
        progress_path.unlink()
    write_run_cost_report(output_dir)
    print(json.dumps({key: value for key, value in packet.items() if key != "results"}, indent=2))
    return packet


# Keep context-specific decisions in the generated audit packet, not in source.
FULL_TEXT_PROTOCOL_OVERRIDES: dict[str, dict[str, Any]] = {}

WALD_RATIO_EFFECT_TYPES = frozenset({"OR", "RR", "IRR", "HR"})
WALD_95_Z = NormalDist().inv_cdf(0.975)
WALD_CONFIDENCE_INTERVAL_METHOD = (
    "95% Wald CI from effect and two-sided p value on the log scale"
)
WALD_P_VALUE_METHOD = "two-sided Wald test from effect and 95% CI on the log scale"
NON_WALD_INTERVAL_PATTERN = re.compile(
    r"\b(?:profile(?: likelihood)?|bootstrap|exact|bayes(?:ian)?|credible|"
    r"posterior|likelihood[- ]ratio)\b",
    re.IGNORECASE,
)
WALD_COMPATIBLE_INTERVAL_METHODS = frozenset(
    {
        "wald",
        "wald confidence interval",
        "log wald",
        "log scale wald",
        "normal approximation",
        "asymptotic normal",
    }
)


def _verified_target_p_value(extraction: dict[str, Any]) -> bool:
    """Use the same Wald provenance gate as saved and full-text estimates."""
    from scripts.wald_interval import exact_target_p
    return exact_target_p(extraction) is not None


def _confidence_level_is_95(value: Any) -> bool:
    try:
        numeric = float(str(value).strip().rstrip("%"))
    except (TypeError, ValueError):
        return False
    return math.isclose(
        numeric if numeric > 1 else numeric * 100,
        95.0,
        rel_tol=0.0,
        abs_tol=1e-9,
    )


def _verified_wald_compatible_ci(extraction: dict[str, Any]) -> bool:
    """Require an explicit same-target, two-sided 95% Wald-compatible CI."""
    provenance = extraction.get("ci_provenance")
    if not isinstance(provenance, dict):
        return False
    method = re.sub(
        r"[^a-z0-9]+", " ", str(provenance.get("method") or "").casefold()
    ).strip()
    descriptive = " ".join(
        str(value or "")
        for value in (
            provenance.get("method"),
            provenance.get("kind"),
            provenance.get("supporting_text"),
        )
    )
    return bool(
        _confidence_level_is_95(provenance.get("level"))
        and provenance.get("two_sided") is True
        and provenance.get("same_estimate") is True
        and provenance.get("same_model") is True
        and provenance.get("same_stratum") is True
        and method in WALD_COMPATIBLE_INTERVAL_METHODS
        and not NON_WALD_INTERVAL_PATTERN.search(descriptive)
    )


def wald_ratio_ci_from_effect_p(
    effect_size: Any,
    p_value: Any,
    effect_type: Any,
) -> tuple[float, float] | None:
    """Derive a 95% Wald CI for a ratio effect from a two-sided p value."""
    if str(effect_type or "").strip().upper() not in WALD_RATIO_EFFECT_TYPES:
        return None
    from scripts.wald_interval import ratio_interval
    return ratio_interval(effect_size, p_value)


def add_wald_confidence_interval(item: dict[str, Any]) -> bool:
    """Fill a wholly missing 95% CI from a ratio effect and two-sided p value."""
    extraction = item.get("extraction")
    if not isinstance(extraction, dict):
        return False
    from scripts.p_value_guard import attach_context, retract_trend_ci
    attach_context(extraction, item)
    retract_trend_ci(extraction, item)
    if extraction.get("ci_lower") is not None or extraction.get("ci_upper") is not None:
        return False
    if not _verified_target_p_value(extraction):
        return False
    interval = wald_ratio_ci_from_effect_p(
        extraction.get("effect_size"),
        extraction.get("p_value"),
        extraction.get("effect_type"),
    )
    if interval is None:
        return False
    extraction["ci_lower"], extraction["ci_upper"] = interval
    extraction["ci_method"] = WALD_CONFIDENCE_INTERVAL_METHOD
    extraction["ci_imputed"] = True
    extraction["ci_source_p_value"] = extraction.get("p_value")
    extraction["ci_wald_source_estimate_identity_digest"] = (
        estimate_identity_digest(extraction)
    )
    extraction["estimate_identity_digest"] = estimate_identity_digest(extraction)
    extraction["estimate_bundle_digest"] = estimate_bundle_digest(extraction)
    return True


def wald_p_value_from_ratio_ci(
    effect_size: Any,
    ci_lower: Any,
    ci_upper: Any,
    effect_type: Any,
) -> float | None:
    """Derive a two-sided Wald p-value for a ratio estimate and its 95% CI."""
    if str(effect_type or "").strip().upper() not in WALD_RATIO_EFFECT_TYPES:
        return None
    try:
        effect = float(effect_size)
        lower = float(ci_lower)
        upper = float(ci_upper)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(value) and value > 0 for value in (effect, lower, upper)):
        return None
    if not lower < upper or not lower <= effect <= upper:
        return None
    standard_error = (math.log(upper) - math.log(lower)) / (2.0 * WALD_95_Z)
    if not math.isfinite(standard_error) or standard_error <= 0:
        return None
    z_score = abs(math.log(effect)) / standard_error
    return math.erfc(z_score / math.sqrt(2.0))


def add_wald_p_value(item: dict[str, Any]) -> bool:
    """Fill one missing p-value in a finalized result and retain provenance."""
    extraction = item.get("extraction")
    if not isinstance(extraction, dict):
        return False
    existing = extraction.get("p_value")
    if existing is not None and str(existing).strip().casefold() not in {
        "",
        "na",
        "n/a",
        "nr",
        "not reported",
    }:
        return False
    if not _verified_wald_compatible_ci(extraction):
        return False
    p_value = wald_p_value_from_ratio_ci(
        extraction.get("effect_size"),
        extraction.get("ci_lower"),
        extraction.get("ci_upper"),
        extraction.get("effect_type"),
    )
    if p_value is None:
        return False
    extraction["p_value"] = p_value
    extraction["p_value_method"] = WALD_P_VALUE_METHOD
    extraction["p_value_wald_source_estimate_identity_digest"] = (
        estimate_identity_digest(extraction)
    )
    extraction["estimate_identity_digest"] = estimate_identity_digest(extraction)
    extraction["estimate_bundle_digest"] = estimate_bundle_digest(extraction)
    return True


def validate_wald_derivation_binding(extraction: Mapping[str, Any]) -> bool:
    """Reject Wald values detached from the exact atomic estimate identity."""
    identity_digest = estimate_identity_digest(extraction)
    if extraction.get("ci_method") == WALD_CONFIDENCE_INTERVAL_METHOD:
        if (
            extraction.get("ci_wald_source_estimate_identity_digest")
            != identity_digest
        ):
            return False
        interval = wald_ratio_ci_from_effect_p(
            extraction.get("effect_size"),
            extraction.get("ci_source_p_value"),
            extraction.get("effect_type"),
        )
        if interval is None:
            return False
        try:
            if not (
                math.isclose(
                    float(extraction.get("ci_lower")),
                    interval[0],
                    rel_tol=1e-12,
                    abs_tol=0.0,
                )
                and math.isclose(
                    float(extraction.get("ci_upper")),
                    interval[1],
                    rel_tol=1e-12,
                    abs_tol=0.0,
                )
            ):
                return False
        except (TypeError, ValueError):
            return False
    if extraction.get("p_value_method") == WALD_P_VALUE_METHOD:
        if (
            extraction.get("p_value_wald_source_estimate_identity_digest")
            != identity_digest
        ):
            return False
        expected = wald_p_value_from_ratio_ci(
            extraction.get("effect_size"),
            extraction.get("ci_lower"),
            extraction.get("ci_upper"),
            extraction.get("effect_type"),
        )
        try:
            if expected is None or not math.isclose(
                float(extraction.get("p_value")),
                expected,
                rel_tol=1e-12,
                abs_tol=0.0,
            ):
                return False
        except (TypeError, ValueError):
            return False
    return True


def duplicate_sample_effect_groups(
    results: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Find cross-PMID exact sample/effect matches within one exposure/disease."""
    grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for item in results:
        if item.get("full_text_status") == "EXCLUDE":
            continue
        extraction = item.get("extraction") or {}
        total_n = extraction.get("total_n")
        effect_size = extraction.get("effect_size")
        if (
            not isinstance(total_n, (int, float))
            or isinstance(total_n, bool)
            or not isinstance(effect_size, (int, float))
            or isinstance(effect_size, bool)
            or not math.isfinite(float(total_n))
            or not math.isfinite(float(effect_size))
        ):
            continue
        key = (item.get("exposure"), item.get("cancer"), total_n, effect_size)
        grouped[key].append(item)

    duplicates = []
    for (exposure, cancer, total_n, effect_size), items in grouped.items():
        pmids = sorted(
            {str(item.get("pmid") or "") for item in items if item.get("pmid")},
            key=lambda value: (not value.isdigit(), int(value) if value.isdigit() else value),
        )
        if len(pmids) < 2:
            continue
        studies = [
            {
                "pmid": str(item.get("pmid") or ""),
                "title": one_line(item.get("title")),
                "full_text_status": item.get("full_text_status"),
                "effect_type": extraction.get("effect_type"),
                "ci_lower": extraction.get("ci_lower"),
                "ci_upper": extraction.get("ci_upper"),
            }
            for item in items
            for extraction in [item.get("extraction") or {}]
        ]
        studies.sort(key=lambda item: (not item["pmid"].isdigit(), int(item["pmid"]) if item["pmid"].isdigit() else item["pmid"]))
        duplicates.append(
            {
                "exposure": exposure,
                "cancer": cancer,
                "total_n": total_n,
                "effect_size": effect_size,
                "pmids": pmids,
                "studies": studies,
            }
        )
    duplicates.sort(
        key=lambda item: (
            str(item["exposure"]),
            str(item["cancer"]),
            float(item["total_n"]),
            float(item["effect_size"]),
        )
    )
    return duplicates


def write_duplicate_sample_effect_audit(
    output_dir: Path,
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    groups = duplicate_sample_effect_groups(results)
    packet = {
        "schema_version": 1,
        "created_at": datetime.now().astimezone().isoformat(),
        "scope": "All finalized non-excluded MetaGut contexts with non-null total sample and effect size",
        "match_definition": "Exact exposure, disease, total sample size, and effect size across at least two distinct PMIDs",
        "duplicate_groups": len(groups),
        "records": sum(len(group["studies"]) for group in groups),
        "groups": groups,
    }
    save_json(output_dir / "duplicate_sample_effect_audit.json", packet)
    lines = [
        "# MetaGut exact sample/effect duplicate audit",
        "",
        packet["scope"] + ".",
        "",
        f"Duplicate groups: {packet['duplicate_groups']}",
        "",
        "| Exposure | Disease | Sample size | Effect size | PMIDs |",
        "|---|---|---:|---:|---|",
    ]
    for group in groups:
        lines.append(
            f"| {group['exposure']} | {group['cancer']} | {group['total_n']} | "
            f"{group['effect_size']} | {', '.join(group['pmids'])} |"
        )
    (output_dir / "duplicate_sample_effect_audit.md").write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )
    return packet


def effect_record_id(item: Mapping[str, Any]) -> str:
    extraction = item.get("extraction") if isinstance(item, Mapping) else {}
    extraction = extraction if isinstance(extraction, Mapping) else {}
    payload = {
        "pmid": str(item.get("pmid") or ""),
        "direct_exposure": str(item.get("exposure") or ""),
        "cancer": str(item.get("cancer") or ""),
        "comparison_type": extraction.get("comparison_type"),
        "effect_type": extraction.get("effect_type"),
        "effect_size": extraction.get("effect_size"),
        "design": extraction.get("design"),
    }
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:24]


def annotate_hierarchy_memberships(
    results: list[dict[str, Any]],
    output_dir: Path,
    *,
    write: bool = True,
) -> dict[str, Any]:
    """Attach parent memberships after direct screening; never create model contexts."""
    hierarchy = exposure_hierarchy()
    records: list[dict[str, Any]] = []
    for item in results:
        direct = str(item.get("exposure") or "")
        item["direct_exposure"] = direct
        item["effect_record_id"] = effect_record_id(item)
        ancestors = (
            hierarchy_ancestors(direct, hierarchy)
            if item.get("full_text_status") != "EXCLUDE"
            else []
        )
        item["inherited_exposure_memberships"] = ancestors
        item["hierarchy_applied_after_direct_screening"] = True
        if ancestors:
            records.append(
                {
                    "context_id": item.get("context_id"),
                    "pmid": str(item.get("pmid") or ""),
                    "effect_record_id": item["effect_record_id"],
                    "direct_exposure": direct,
                    "inherited_exposures": ancestors,
                    "cancer": item.get("cancer"),
                    "pool_in_parent_meta_analysis": False,
                }
            )
    packet = {
        "schema_version": 2,
        "semantic_contract_version": SEMANTIC_CONTRACT_VERSION,
        "created_at": datetime.now().astimezone().isoformat(),
        "rule": "Hierarchy is applied after direct screening without parent model contexts",
        "projection_policy": {
            "ui_visible": True,
            "pool_in_parent_meta_analysis": False,
            "inherit_parent_headline": False,
        },
        "source_results_digest": digest_json(results),
        "records_digest": digest_json(records),
        "records": records,
    }
    packet["packet_digest"] = digest_json(packet)
    if write:
        save_json(output_dir / "hierarchy_memberships.json", packet)
    return packet


def expected_exclusion_records(
    final_results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_context = {
        str(item.get("context_id")): item
        for item in final_results
        if item.get("full_text_status") == "EXCLUDE"
    }
    records = []
    for cid, item in sorted(by_context.items()):
        exposure = item.get("exposure")
        cancer = item.get("cancer")
        reason = context_specific_exclusion_reason(
            item.get("reason"), exposure, cancer
        )
        records.append(
            {
                "context_id": cid,
                "pmid": str(item.get("pmid") or cid.split("|", 1)[0]),
                "pmcid": item.get("pmcid") or "",
                "exposure": exposure,
                "cancer": cancer,
                "outcome": item.get("outcome") or "Incidence",
                "catalog_source": item.get("catalog_source") or "current",
                "screen_layer": item.get("screen_layer"),
                "model": item.get("source_model"),
                "exclusion_code": item.get("exclusion_code"),
                "reason": reason,
                "disposition": "EXCLUDED_FROM_CONTEXT",
                "candidate_metadata_digest": item.get(
                    "candidate_metadata_digest"
                ),
                "source_stage_result_digest": item.get(
                    "source_stage_result_digest"
                ),
                "manual_adjudication": bool(item.get("manual_adjudication")),
                "manual_adjudication_source": item.get(
                    "manual_adjudication_source"
                ),
                "manual_adjudication_recorded_at": item.get(
                    "manual_adjudication_recorded_at"
                ),
            }
        )
    return records


def write_exclusion_ledger(
    output_dir: Path,
    final_results: list[dict[str, Any]],
) -> dict[str, Any]:
    """Persist one sealed terminal exclusion for every rejected context."""
    records = expected_exclusion_records(final_results)
    excluded_ids = {str(item.get("context_id")) for item in records}
    packet = {
        "schema_version": 2,
        "semantic_contract_version": SEMANTIC_CONTRACT_VERSION,
        "created_at": datetime.now().astimezone().isoformat(),
        "count": len(records),
        "excluded_context_ids_digest": digest_strings(excluded_ids),
        "source_final_results_digest": digest_json(final_results),
        "records_digest": digest_json(records),
        "records": records,
    }
    packet["packet_digest"] = digest_json(packet)
    save_json(output_dir / "exclusions.json", packet)
    return packet


def _legacy_finalize_evidence(output_dir: Path, report_dir: Path) -> dict[str, Any]:
    """Combine abstract and PMC decisions into one final, auditable disposition."""
    raise RuntimeError(
        "The legacy overlay finalizer is retired; use deterministic finalize_evidence"
    )
    candidates = load_json(output_dir / "candidates.json", {})
    second = load_json(output_dir / "second_screen.json", {})
    full_text = load_json(output_dir / "full_text_review.json", {})
    if not second:
        raise RuntimeError("Second-screen results are required before finalization")
    full_by_context = {
        item["context_id"]: item for item in full_text.get("results", [])
    }
    eligible_second_results = [
        item for item in second.get("results", []) if item.get("eligibility") == "INCLUDE"
    ]
    manual_final_exclusions = load_manual_final_exclusions(
        output_dir,
        eligible_second_results,
    )
    poolability_adjudications = load_poolability_adjudications(
        output_dir,
        eligible_second_results,
    )
    final_results = []
    for source_item in eligible_second_results:
        item = dict(source_item)
        if isinstance(item.get("extraction"), dict):
            item["extraction"] = dict(item["extraction"])
        abstract_wald_ci_added = add_wald_confidence_interval(item)
        context = item["context_id"]
        if context in full_by_context:
            final = dict(full_by_context[context])
            if isinstance(final.get("extraction"), dict):
                final["extraction"] = dict(final["extraction"])
            add_wald_confidence_interval(final)
            # Full-text packets may have been created before a PubMed metadata
            # refresh. Always carry forward the reconciled second-screen fields.
            for key in ("pmcid", "published_date", "title", "authors", "journal", "pubmed_url"):
                final[key] = item.get(key)
            if (
                final.get("full_text_status") == "ELIGIBLE_NOT_POOLABLE"
                and (final.get("jbi") or {}).get("grade") in POOLABLE_JBI_GRADES
                and final.get("pmc_source_status") == "full_text"
                and is_poolable(final.get("extraction"), final.get("jbi"))
            ):
                final.update(
                    {
                        "full_text_status": "INCLUDE_META",
                        "exclusion_code": None,
                        "reason": (
                            "The full text provides a usable ratio estimate and "
                            "uncertainty with a Moderate-or-Good JBI grade, which meets the "
                            "current poolability policy."
                        ),
                        "poolability_reclassified": True,
                        "poolability_policy": "Moderate-or-Good JBI",
                    }
                )
            elif (
                final.get("full_text_status") == "INCLUDE_META"
                and not is_poolable(final.get("extraction"), final.get("jbi"))
            ):
                final.update(
                    {
                        "full_text_status": "ELIGIBLE_NOT_POOLABLE",
                        "exclusion_code": None,
                        "reason": (
                            "The study is eligible, but its extracted result is not a "
                            "single usable ratio estimate with coherent 95% uncertainty "
                            "and a Moderate-or-Good JBI grade."
                        ),
                        "poolability_reclassified": True,
                        "poolability_policy": "Moderate-or-Good JBI",
                    }
                )
        elif item.get("is_mendelian_randomization"):
            final = {
                **item,
                "full_text_status": "EXCLUDE",
                "exclusion_code": "S2-GENETIC-FOCUS",
                "reason": "Mendelian-randomization and genetic-proxy evidence is excluded from nutritional-exposure screening.",
            }
        elif (
            item.get("abstract_sufficient_for_meta")
            or (abstract_wald_ci_added and not important_missing_fields(item.get("extraction")))
        ) and is_poolable(
            item.get("extraction"), item.get("jbi")
        ):
            final = {
                **item,
                "full_text_status": "INCLUDE_META",
                "exclusion_code": None,
                "reason": (
                    "The abstract provides a usable ratio estimate and uncertainty "
                    "with a Moderate-or-Good JBI grade."
                ),
                "abstract_sufficient_after_wald_ci": abstract_wald_ci_added,
            }
        else:
            final = {
                **item,
                "full_text_status": "ELIGIBLE_NOT_POOLABLE",
                "exclusion_code": None,
                "reason": (
                    "The study remains relevant, but no complete poolable quantitative "
                    "extraction with a Moderate-or-Good JBI grade could be verified from "
                    "the available abstract and accessible full text."
                ),
            }
        if context in FULL_TEXT_PROTOCOL_OVERRIDES:
            final.update(FULL_TEXT_PROTOCOL_OVERRIDES[context])
        if context in poolability_adjudications:
            adjudication = poolability_adjudications[context]
            final.update(
                {
                    "full_text_status": "ELIGIBLE_NOT_POOLABLE",
                    "exclusion_code": None,
                    "reason": adjudication["reason"],
                    "manual_poolability_adjudication": True,
                    "manual_poolability_adjudication_source": (
                        POOLABILITY_ADJUDICATIONS_FILENAME
                    ),
                    "manual_poolability_adjudication_recorded_at": adjudication[
                        "recorded_at"
                    ],
                }
            )
        if context in manual_final_exclusions:
            adjudication = manual_final_exclusions[context]
            final.update(
                {
                    "full_text_status": "EXCLUDE",
                    "exclusion_code": adjudication["exclusion_code"],
                    "reason": adjudication["reason"],
                    "manual_adjudication": True,
                    "manual_adjudication_source": FINAL_MANUAL_EXCLUSIONS_FILENAME,
                    "manual_adjudication_recorded_at": adjudication["recorded_at"],
                }
            )
        final_results.append(final)

    final_results.sort(key=lambda value: value["context_id"])
    hierarchy_packet = annotate_hierarchy_memberships(final_results, output_dir)
    exclusion_packet = write_exclusion_ledger(output_dir, final_results)
    wald_confidence_intervals_computed = sum(
        (item.get("extraction") or {}).get("ci_method")
        == WALD_CONFIDENCE_INTERVAL_METHOD
        for item in final_results
        if item.get("full_text_status") != "EXCLUDE"
    )
    wald_p_values_computed = sum(
        add_wald_p_value(item)
        for item in final_results
        if item.get("full_text_status") != "EXCLUDE"
    )
    counts = defaultdict(int)
    for item in final_results:
        counts[item["full_text_status"]] += 1
    packet = {
        "schema_version": 1,
        "canonical_track": "chatgpt",
        "protocol_version": SCREENING_PROTOCOL_VERSION,
        "screening_models": {
            stage: configured_screening_model(stage)
            for stage in ("first", "second", "full_text")
        },
        "screening_input_digests": {
            stage: (
                hashlib.sha256(
                    (output_dir / filename).read_bytes()
                ).hexdigest()
                if (output_dir / filename).exists()
                else None
            )
            for stage, filename in (
                ("first", "first_screen.json"),
                ("second", "second_screen.json"),
                ("full_text", "full_text_review.json"),
            )
        },
        "created_at": datetime.now().astimezone().isoformat(),
        "publication_date_start": candidates.get("publication_date_start"),
        "publication_date_end": candidates.get("publication_date_end"),
        "counts": dict(counts),
        "wald_confidence_intervals_computed": wald_confidence_intervals_computed,
        "wald_confidence_interval_method": WALD_CONFIDENCE_INTERVAL_METHOD,
        "wald_p_values_computed": wald_p_values_computed,
        "wald_p_value_method": WALD_P_VALUE_METHOD,
        "manual_final_exclusions": len(manual_final_exclusions),
        "manual_poolability_adjudications": len(poolability_adjudications),
        "hierarchy_memberships": len(hierarchy_packet["records"]),
        "terminal_exclusions": exclusion_packet["count"],
        "poolability_policy": {
            "jbi_grades": sorted(POOLABLE_JBI_GRADES),
            "effect_types": sorted(POOLABLE_RATIO_EFFECT_TYPES),
            "requires_coherent_effect_and_95_ci": True,
        },
        "results": final_results,
    }
    save_json(output_dir / "final_screening.json", packet)
    duplicate_audit = write_duplicate_sample_effect_audit(output_dir, final_results)
    packet["duplicate_sample_effect_groups"] = duplicate_audit["duplicate_groups"]
    save_json(output_dir / "final_screening.json", packet)
    write_final_reports(output_dir, report_dir, packet)
    return packet


FINAL_PACKET_SCHEMA_VERSION = 2
FINAL_SEMANTIC_CONTRACT = "candidate-r1-r2-wald-r3-reconstruction-v2"


def _candidate_final_metadata(candidate: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: json.loads(json.dumps(candidate.get(key), ensure_ascii=False))
        for key in (
            "context_id",
            "pmid",
            "pmcid",
            "published_date",
            "title",
            "authors",
            "journal",
            "pubmed_url",
            "exposure",
            "cancer",
            "outcome",
            "catalog_source",
            "direct_search_context",
            "reclassification_roles",
            "approved_target_for_sources",
            "classification_instruction",
        )
    }


def _optional_artifact_sha256(path: Path) -> str | None:
    return artifact_sha256(path) if path.is_file() else None


def final_source_artifacts(output_dir: Path) -> dict[str, str | None]:
    names = {
        "candidates": "candidates.json",
        "first": "first_screen.json",
        "second": "second_screen.json",
        "full_text": "full_text_review.json",
        "manual_final_exclusions": FINAL_MANUAL_EXCLUSIONS_FILENAME,
        "poolability_adjudications": POOLABILITY_ADJUDICATIONS_FILENAME,
    }
    return {
        key: _optional_artifact_sha256(output_dir / filename)
        for key, filename in names.items()
    }


def validate_full_text_lineage_and_sources(
    output_dir: Path,
    second_packet: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    path = output_dir / "full_text_review.json"
    if not path.is_file():
        raise RuntimeError("A sealed full-text stage packet is required")
    packet = load_json(path, {})
    second_sha = artifact_sha256(output_dir / "second_screen.json")
    if packet.get("source_second_screen_sha256") != second_sha:
        raise RuntimeError("Full-text packet is not bound to the exact Sol artifact")
    source_deferrals = packet_source_deferrals(second_packet, packet)
    if source_deferrals:
        raise RuntimeError(
            "Final scientific results cannot be sealed while authorized "
            "source-unavailable R3 contexts remain unresolved; resume "
            + ", ".join(sorted(source_deferrals))
        )
    expected = expected_full_text_contexts(second_packet)
    requirements = full_text_source_requirements(expected.values())
    candidates_packet = load_json(output_dir / "candidates.json", {})
    identities = full_text_source_identities(
        candidates_packet, expected.values()
    )
    loaded = full_text_source_manifest(
        output_dir / "full_text",
        requirements,
        expected_identities=identities,
    )
    if loaded is None:
        raise RuntimeError("Complete receipt-bound PMC sources are missing")
    _, source_manifest = loaded
    if packet.get("source_manifest") != source_manifest:
        raise RuntimeError("Full-text source manifest is stale or tampered")
    expected_input = stage_input_digest(
        "full_text",
        configured_screening_model("full_text"),
        {
            "second_screen_sha256": second_sha,
            "source_manifest": source_manifest,
        },
    )
    if packet.get("input_digest") != expected_input:
        raise RuntimeError("Full-text input digest is invalid")
    by_context = validate_full_text_screen_packet(second_packet, packet)
    return packet, by_context


def _source_provenance(
    row: dict[str, Any],
    *,
    candidate: Mapping[str, Any],
    source: Mapping[str, Any],
    layer: str,
) -> dict[str, Any]:
    row["screen_layer"] = layer
    row["source_stage"] = layer
    row["source_model"] = (None if source.get("decision_origin") == "user_source_format_policy"
                           else configured_screening_model("full_text" if layer == "full_text" else layer))
    row["candidate_metadata_digest"] = digest_json(
        _candidate_final_metadata(candidate)
    )
    row["source_stage_result_digest"] = digest_json(source)
    row["semantic_contract_version"] = SEMANTIC_CONTRACT_VERSION
    return row


def reconstruct_final_results(
    output_dir: Path,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Replay every final disposition from immutable source-stage artifacts."""
    lineage = validate_abstract_screen_lineage(output_dir)
    candidates = lineage["candidates_packet"]
    first = lineage["first_packet"]
    second = lineage["second_packet"]
    candidate_map = candidate_context_map(candidates)
    first_map = validate_first_screen_packet(
        candidates,
        first,
        allow_legacy_active_r1=True,
    )
    second_map = validate_second_screen_packet(candidates, first, second)
    full_packet, full_map = validate_full_text_lineage_and_sources(
        output_dir, second
    )
    eligible_second = [
        item for item in second_map.values() if item.get("eligibility") == "INCLUDE"
    ]
    manual_exclusions = load_manual_final_exclusions(output_dir, eligible_second)
    poolability_adjudications = load_poolability_adjudications(
        output_dir, eligible_second
    )

    results: list[dict[str, Any]] = []
    for cid in sorted(candidate_map):
        candidate = candidate_map[cid]
        metadata = _candidate_final_metadata(candidate)
        first_item = first_map[cid]
        if first_item.get("decision") == "FAIL":
            row = {
                **metadata,
                "decision": "FAIL",
                "eligibility": "EXCLUDE",
                "full_text_status": "EXCLUDE",
                "exclusion_code": first_item.get("exclusion_code"),
                "reason": first_item.get("reason"),
                "extraction": None,
                "jbi": None,
                "poolable": False,
                "wald_confidence_interval_added_after_second_screen": False,
                "wald_p_value_added_after_second_screen": False,
            }
            _source_provenance(
                row,
                candidate=candidate,
                source=first_item,
                layer="first",
            )
        else:
            second_item = second_map.get(cid)
            if second_item is None:
                raise RuntimeError(f"R1 PASS context lacks exact R2 result: {cid}")
            if second_item.get("eligibility") == "EXCLUDE":
                row = {
                    **metadata,
                    "decision": "PASS",
                    "eligibility": "EXCLUDE",
                    "full_text_status": "EXCLUDE",
                    "exclusion_code": second_item.get("exclusion_code"),
                    "reason": second_item.get("reason"),
                    "extraction": None,
                    "jbi": None,
                    "poolable": False,
                }
                _source_provenance(
                    row,
                    candidate=candidate,
                    source=second_item,
                    layer="second",
                )
            elif second_item.get("needs_full_text") is True and second_item.get("pmcid"):
                full_item = full_map.get(cid)
                if full_item is None:
                    raise RuntimeError(
                        f"PMCID-gated context lacks exact Luna-R3 result: {cid}"
                    )
                row = {**full_item}
                row["poolable"] = row.get("full_text_status") == "INCLUDE_META"
                _source_provenance(
                    row,
                    candidate=candidate,
                    source=full_item,
                    layer="full_text",
                )
            else:
                row = {**second_item}
                if isinstance(row.get("extraction"), dict):
                    row["extraction"] = dict(row["extraction"])
                poolable = bool(
                    second_item.get("needs_full_text") is False
                    and is_poolable(row.get("extraction"), row.get("jbi"))
                )
                if second_item.get("needs_full_text") and not second_item.get("pmcid"):
                    reason = (
                        "The study is eligible, but the deterministic third-round gate "
                        "was triggered and no PMCID complete source was available; it "
                        "therefore remains unpooled."
                    )
                elif poolable:
                    reason = (
                        "The abstract supplies one internally consistent, direction-"
                        "normalized ratio estimate with usable uncertainty and a "
                        "Moderate-or-Good JBI grade."
                    )
                else:
                    reason = (
                        "The study is eligible, but its sealed abstract extraction is "
                        "not poolable under the quantitative and JBI contract."
                    )
                row.update(
                    {
                        "full_text_status": (
                            "INCLUDE_META" if poolable else "ELIGIBLE_NOT_POOLABLE"
                        ),
                        "exclusion_code": None,
                        "reason": reason,
                        "poolable": poolable,
                    }
                )
                _source_provenance(
                    row,
                    candidate=candidate,
                    source=second_item,
                    layer="second",
                )

        if cid in poolability_adjudications and row["full_text_status"] != "EXCLUDE":
            adjudication = poolability_adjudications[cid]
            row.update(
                {
                    "full_text_status": "ELIGIBLE_NOT_POOLABLE",
                    "poolable": False,
                    "exclusion_code": None,
                    "reason": adjudication["reason"],
                    "manual_poolability_adjudication": True,
                    "manual_poolability_adjudication_source": POOLABILITY_ADJUDICATIONS_FILENAME,
                    "manual_poolability_adjudication_recorded_at": adjudication[
                        "recorded_at"
                    ],
                }
            )
        if cid in manual_exclusions and row["full_text_status"] != "EXCLUDE":
            adjudication = manual_exclusions[cid]
            row.update(
                {
                    "full_text_status": "EXCLUDE",
                    "poolable": False,
                    "exclusion_code": adjudication["exclusion_code"],
                    "reason": adjudication["reason"],
                    "screen_layer": "final_manual",
                    "manual_adjudication": True,
                    "manual_adjudication_source": FINAL_MANUAL_EXCLUSIONS_FILENAME,
                    "manual_adjudication_recorded_at": adjudication["recorded_at"],
                }
            )
        results.append(row)

    annotate_hierarchy_memberships(results, output_dir, write=False)
    for row in results:
        unsigned = {
            key: value for key, value in row.items() if key != "sealed_result_digest"
        }
        row["sealed_result_digest"] = digest_json(unsigned)
    results.sort(key=lambda item: item["context_id"])
    return results, {
        "candidates": candidates,
        "first": first,
        "second": second,
        "full_text": full_packet,
        "manual_final_exclusions": manual_exclusions,
        "poolability_adjudications": poolability_adjudications,
    }


def seal_final_packet(packet: dict[str, Any]) -> dict[str, Any]:
    results = packet.get("results")
    if not isinstance(results, list):
        raise RuntimeError("Final packet lacks results")
    context_ids = [str(item.get("context_id") or "") for item in results]
    if not context_ids or len(context_ids) != len(set(context_ids)):
        if context_ids:
            raise RuntimeError("Final packet has duplicate/blank contexts")
    packet["schema_version"] = FINAL_PACKET_SCHEMA_VERSION
    packet["semantic_contract_version"] = SEMANTIC_CONTRACT_VERSION
    packet["final_semantic_contract"] = FINAL_SEMANTIC_CONTRACT
    packet["expected_context_ids_digest"] = digest_strings(context_ids)
    packet["results_digest"] = digest_json(results)
    packet["packet_digest"] = digest_json(
        {key: value for key, value in packet.items() if key != "packet_digest"}
    )
    return packet


def _validate_derived_final_artifacts(
    output_dir: Path, final_results: list[dict[str, Any]]
) -> None:
    hierarchy = load_json(output_dir / "hierarchy_memberships.json", {})
    if set(hierarchy) != {
        "schema_version",
        "semantic_contract_version",
        "created_at",
        "rule",
        "projection_policy",
        "source_results_digest",
        "records_digest",
        "records",
        "packet_digest",
    }:
        raise RuntimeError("Hierarchy projection packet has unsupported fields")
    if not one_line(hierarchy.get("created_at")):
        raise RuntimeError("Hierarchy projection packet lacks created_at")
    expected_copy = json.loads(json.dumps(final_results, ensure_ascii=False))
    expected_hierarchy = annotate_hierarchy_memberships(
        expected_copy, output_dir, write=False
    )
    for field in (
        "schema_version",
        "semantic_contract_version",
        "rule",
        "projection_policy",
    ):
        if hierarchy.get(field) != expected_hierarchy.get(field):
            raise RuntimeError(
                f"Hierarchy projection field {field!r} is invalid"
            )
    if hierarchy.get("records") != expected_hierarchy.get("records"):
        raise RuntimeError("Hierarchy projection ledger is not reconstructed exactly")
    if hierarchy.get("source_results_digest") != digest_json(final_results):
        raise RuntimeError("Hierarchy projection ledger has stale final lineage")
    if hierarchy.get("records_digest") != digest_json(hierarchy.get("records")):
        raise RuntimeError("Hierarchy projection record digest is invalid")
    if hierarchy.get("packet_digest") != digest_json(
        {key: value for key, value in hierarchy.items() if key != "packet_digest"}
    ):
        raise RuntimeError("Hierarchy projection packet digest is invalid")

    exclusions = load_json(output_dir / "exclusions.json", {})
    if set(exclusions) != {
        "schema_version",
        "semantic_contract_version",
        "created_at",
        "count",
        "excluded_context_ids_digest",
        "source_final_results_digest",
        "records_digest",
        "records",
        "packet_digest",
    }:
        raise RuntimeError("Exclusion packet has unsupported fields")
    if not one_line(exclusions.get("created_at")):
        raise RuntimeError("Exclusion packet lacks created_at")
    if exclusions.get("schema_version") != 2 or exclusions.get(
        "semantic_contract_version"
    ) != SEMANTIC_CONTRACT_VERSION:
        raise RuntimeError("Exclusion ledger contract is invalid")
    expected_records = expected_exclusion_records(final_results)
    expected_excluded_ids = {
        str(item.get("context_id"))
        for item in final_results
        if item.get("full_text_status") == "EXCLUDE"
    }
    if exclusions.get("count") != len(exclusions.get("records", [])):
        raise RuntimeError("Exclusion ledger count is invalid")
    if exclusions.get("records") != expected_records:
        raise RuntimeError("Exclusion ledger is not reconstructed exactly")
    if {
        str(item.get("context_id")) for item in exclusions.get("records", [])
    } != expected_excluded_ids:
        raise RuntimeError("Exclusion ledger does not cover the exact excluded set")
    if exclusions.get("excluded_context_ids_digest") != digest_strings(
        expected_excluded_ids
    ):
        raise RuntimeError("Exclusion context-set digest is invalid")
    if exclusions.get("source_final_results_digest") != digest_json(final_results):
        raise RuntimeError("Exclusion ledger has stale final lineage")
    if exclusions.get("records_digest") != digest_json(exclusions.get("records")):
        raise RuntimeError("Exclusion record digest is invalid")
    if exclusions.get("packet_digest") != digest_json(
        {key: value for key, value in exclusions.items() if key != "packet_digest"}
    ):
        raise RuntimeError("Exclusion packet digest is invalid")


def validate_final_screening(output_dir: Path) -> dict[str, Any]:
    final_path = output_dir / "final_screening.json"
    if not final_path.is_file():
        raise RuntimeError("A sealed final_screening.json is required before apply")
    packet = load_json(final_path, {})
    expected_results, sources = reconstruct_final_results(output_dir)
    allowed_keys = {
        "schema_version",
        "semantic_contract_version",
        "final_semantic_contract",
        "canonical_track",
        "protocol_version",
        "screening_models",
        "screening_input_digests",
        "source_artifacts",
        "created_at",
        "publication_date_start",
        "publication_date_end",
        "counts",
        "manual_final_exclusions",
        "manual_poolability_adjudications",
        "hierarchy_memberships",
        "terminal_exclusions",
        "wald_confidence_interval_method",
        "wald_p_value_method",
        "poolability_policy",
        "results",
        "expected_context_ids_digest",
        "results_digest",
        "duplicate_sample_effect_groups",
        "packet_digest",
    }
    if set(packet) != allowed_keys:
        raise RuntimeError("Final packet has missing or unsupported top-level fields")
    if packet.get("schema_version") != FINAL_PACKET_SCHEMA_VERSION or (
        packet.get("semantic_contract_version") != SEMANTIC_CONTRACT_VERSION
    ):
        raise RuntimeError("Final packet contract is stale")
    if packet.get("final_semantic_contract") != FINAL_SEMANTIC_CONTRACT:
        raise RuntimeError("Final semantic contract is invalid")
    expected_models = {
        stage: configured_screening_model(stage)
        for stage in ("first", "second", "full_text")
    }
    expected_stage_hashes = {
        stage: artifact_sha256(output_dir / filename)
        for stage, filename in (
            ("first", "first_screen.json"),
            ("second", "second_screen.json"),
            ("full_text", "full_text_review.json"),
        )
    }
    if packet.get("canonical_track") != "chatgpt" or packet.get(
        "protocol_version"
    ) != SCREENING_PROTOCOL_VERSION:
        raise RuntimeError("Final track/protocol is invalid")
    if packet.get("screening_models") != expected_models or packet.get(
        "screening_input_digests"
    ) != expected_stage_hashes:
        raise RuntimeError("Final screening model/stage lineage is invalid")
    if packet.get("source_artifacts") != final_source_artifacts(output_dir):
        raise RuntimeError("Final packet source-artifact lineage is stale")
    if packet.get("results") != expected_results:
        raise RuntimeError("Final results do not equal deterministic reconstruction")
    expected_ids = set(candidate_context_map(sources["candidates"]))
    if packet.get("expected_context_ids_digest") != digest_strings(expected_ids):
        raise RuntimeError("Final exact-context digest is invalid")
    if packet.get("results_digest") != digest_json(expected_results):
        raise RuntimeError("Final results digest is invalid")
    counts = Counter(item.get("full_text_status") for item in expected_results)
    if packet.get("counts") != dict(counts):
        raise RuntimeError("Final status counts are invalid")
    candidates = sources["candidates"]
    expected_policy = {
        "jbi_grades": sorted(POOLABLE_JBI_GRADES),
        "effect_types": sorted(POOLABLE_RATIO_EFFECT_TYPES),
        "requires_coherent_effect_and_95_ci": True,
        "requires_explicit_direction_and_reference": True,
        "hierarchy_projections_pooled": False,
    }
    hierarchy_preview = annotate_hierarchy_memberships(
        json.loads(json.dumps(expected_results, ensure_ascii=False)),
        output_dir,
        write=False,
    )
    expected_static = {
        "publication_date_start": candidates.get("publication_date_start"),
        "publication_date_end": candidates.get("publication_date_end"),
        "manual_final_exclusions": len(sources["manual_final_exclusions"]),
        "manual_poolability_adjudications": len(
            sources["poolability_adjudications"]
        ),
        "hierarchy_memberships": len(hierarchy_preview["records"]),
        "terminal_exclusions": sum(
            item.get("full_text_status") == "EXCLUDE"
            for item in expected_results
        ),
        "wald_confidence_interval_method": WALD_CONFIDENCE_INTERVAL_METHOD,
        "wald_p_value_method": WALD_P_VALUE_METHOD,
        "poolability_policy": expected_policy,
        "duplicate_sample_effect_groups": len(
            duplicate_sample_effect_groups(expected_results)
        ),
    }
    for field, expected_value in expected_static.items():
        if packet.get(field) != expected_value:
            raise RuntimeError(f"Final field {field!r} is not reconstructed exactly")
    if not one_line(packet.get("created_at")):
        raise RuntimeError("Final packet lacks created_at")
    for item in expected_results:
        digest = item.get("sealed_result_digest")
        if digest != digest_json(
            {key: value for key, value in item.items() if key != "sealed_result_digest"}
        ):
            raise RuntimeError("Final result-unit digest is invalid")
        if item.get("screen_layer") == "first" and (
            item.get("extraction") is not None or item.get("jbi") is not None
        ):
            raise RuntimeError("R1 FAIL result contains extracted quantitative data")
    if packet.get("packet_digest") != digest_json(
        {key: value for key, value in packet.items() if key != "packet_digest"}
    ):
        raise RuntimeError("Final packet digest is invalid")
    _validate_derived_final_artifacts(output_dir, expected_results)
    return packet


def finalize_evidence(output_dir: Path, report_dir: Path) -> dict[str, Any]:
    """Reconstruct and seal every context before any saved-result mutation."""
    results, sources = reconstruct_final_results(output_dir)
    candidates = sources["candidates"]
    counts = Counter(item.get("full_text_status") for item in results)
    hierarchy_preview = annotate_hierarchy_memberships(
        json.loads(json.dumps(results, ensure_ascii=False)), output_dir, write=False
    )
    terminal_exclusions = sum(
        item.get("full_text_status") == "EXCLUDE" for item in results
    )
    packet = {
        "canonical_track": "chatgpt",
        "protocol_version": SCREENING_PROTOCOL_VERSION,
        "screening_models": {
            stage: configured_screening_model(stage)
            for stage in ("first", "second", "full_text")
        },
        "screening_input_digests": {
            stage: artifact_sha256(output_dir / filename)
            for stage, filename in (
                ("first", "first_screen.json"),
                ("second", "second_screen.json"),
                ("full_text", "full_text_review.json"),
            )
        },
        "source_artifacts": final_source_artifacts(output_dir),
        "created_at": datetime.now().astimezone().isoformat(),
        "publication_date_start": candidates.get("publication_date_start"),
        "publication_date_end": candidates.get("publication_date_end"),
        "counts": dict(counts),
        "manual_final_exclusions": len(sources["manual_final_exclusions"]),
        "manual_poolability_adjudications": len(
            sources["poolability_adjudications"]
        ),
        "hierarchy_memberships": len(hierarchy_preview["records"]),
        "terminal_exclusions": terminal_exclusions,
        "wald_confidence_interval_method": WALD_CONFIDENCE_INTERVAL_METHOD,
        "wald_p_value_method": WALD_P_VALUE_METHOD,
        "poolability_policy": {
            "jbi_grades": sorted(POOLABLE_JBI_GRADES),
            "effect_types": sorted(POOLABLE_RATIO_EFFECT_TYPES),
            "requires_coherent_effect_and_95_ci": True,
            "requires_explicit_direction_and_reference": True,
            "hierarchy_projections_pooled": False,
        },
        "results": results,
    }
    seal_final_packet(packet)
    save_json(output_dir / "final_screening.json", packet)
    annotate_hierarchy_memberships(results, output_dir)
    write_exclusion_ledger(output_dir, results)
    duplicate_audit = write_duplicate_sample_effect_audit(output_dir, results)
    packet["duplicate_sample_effect_groups"] = duplicate_audit["duplicate_groups"]
    # The diagnostic count is itself sealed; derived ledgers bind the unchanged
    # results digest rather than the final file hash, avoiding circular lineage.
    seal_final_packet(packet)
    save_json(output_dir / "final_screening.json", packet)
    write_final_reports(output_dir, report_dir, packet)
    validate_final_screening(output_dir)
    return packet


def write_final_reports(output_dir: Path, report_dir: Path, final_packet: dict[str, Any]) -> None:
    report_dir.mkdir(parents=True, exist_ok=True)
    final_results = final_packet.get("results", [])
    report_path = report_dir / "newStudies.txt"
    preliminary = report_path.read_text(encoding="utf-8") if report_path.exists() else ""
    marker = "\nFINAL DISPOSITION AFTER FULL-TEXT REVIEW\n"
    if marker in preliminary:
        preliminary = preliminary.split(marker, 1)[0].rstrip() + "\n"
    lines = [
        "",
        "FINAL DISPOSITION AFTER FULL-TEXT REVIEW",
        "----------------------------------------",
        "Only INCLUDE_META records were added to the conventional saved meta-analysis.",
        "Mendelian-randomization and other genetic-focus records were excluded.",
        "Missing effect sizes or p-values were not used as exclusion reasons.",
    ]
    for item in final_results:
        extraction = item.get("extraction") or {}
        jbi = item.get("jbi") or {}
        if all(extraction.get(key) is not None for key in ("effect_size", "ci_lower", "ci_upper")):
            estimate_text = (
                f"{extraction.get('effect_type') or 'Effect'} {extraction.get('effect_size')} "
                f"(95% CI {extraction.get('ci_lower')}–{extraction.get('ci_upper')})"
            )
        elif extraction.get("effect_size") is not None:
            estimate_text = f"Incomplete estimate {extraction.get('effect_size')}; no usable confidence interval verified"
        else:
            estimate_text = "No usable estimate verified"
        lines.extend(
            [
                "",
                f"PMID: {item.get('pmid')}",
                f"Context: {item.get('exposure')} | {item.get('cancer')} | Incidence",
                f"Published date: {item.get('published_date') or 'Unknown'}",
                f"PMCID: {item.get('pmcid') or 'None found'}",
                f"Title: {one_line(item.get('title'))}",
                f"Final status: {item.get('full_text_status')}",
                f"Reason: {one_line(item.get('reason'))}",
                f"JBI: {jbi.get('grade') or 'Not applicable'} ({jbi.get('score_percent', 'NA')}%)",
                f"Extracted estimate: {estimate_text}",
            ]
        )
    report_path.write_text(preliminary.rstrip() + "\n" + "\n".join(lines) + "\n", encoding="utf-8")
    # A stable filename makes every dated monthly directory immediately
    # understandable without changing the pre-retrieval newStudies contract.
    (report_dir / "summary.txt").write_text(report_path.read_text(encoding="utf-8"), encoding="utf-8")

    # Add exclusions established only after full-text retrieval to the detailed ledger.
    exclusion_path = report_dir / "newStudyExclusions.txt"
    existing = exclusion_path.read_text(encoding="utf-8") if exclusion_path.exists() else ""
    for item in final_results:
        if item.get("full_text_status") != "EXCLUDE" or item.get(
            "screen_layer"
        ) not in {"full_text", "final_manual"}:
            continue
        layer = str(item.get("screen_layer") or "full_text").replace("_", "-")
        line = (
            f"{item.get('pmid')} | {item.get('published_date') or 'Unknown'} | {layer} | "
            f"{item.get('exclusion_code')} | {item.get('exposure')} | {item.get('cancer')} | "
            f"{one_line(item.get('reason'))}"
        )
        if line not in existing:
            existing = existing.rstrip() + "\n" + line + "\n"
    exclusion_path.write_text(existing, encoding="utf-8")


def json_compatible(value: Any) -> Any:
    """Convert pandas/numpy scalar values returned by meta_analysis to JSON."""
    if isinstance(value, dict):
        return {str(key): json_compatible(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_compatible(item) for item in value]
    if hasattr(value, "item"):
        try:
            value = value.item()
        except Exception:
            pass
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return None
    return value


def study_row(item: dict[str, Any]) -> dict[str, Any]:
    extraction = item.get("extraction") or {}
    jbi = item.get("jbi") or {}
    authors = item.get("authors") or []
    first_author = authors[0] if authors else "Unknown"
    year_match = re.search(r"\b(19|20)\d{2}\b", str(item.get("published_date") or ""))
    effect = extraction.get("effect_size")
    lower = extraction.get("ci_lower")
    upper = extraction.get("ci_upper")
    p_value = extraction.get("p_value")
    if extraction.get("p_value_method") == WALD_P_VALUE_METHOD and p_value is not None:
        p_value_text = f"Wald-derived p={float(p_value):.6g} from the reported 95% CI"
    else:
        p_value_text = "" if p_value is None else str(p_value)
    se = (
        round(
            (math.log(float(upper)) - math.log(float(lower)))
            / (2.0 * WALD_95_Z),
            16,
        )
        if lower is not None
        and upper is not None
        and float(lower) > 0
        and float(upper) > float(lower)
        else None
    )
    supporting = one_line(extraction.get("supporting_text"))
    ci_support = (
        f"95% CI {lower}-{upper}"
        if lower is not None and upper is not None
        else ""
    )
    if extraction.get("ci_imputed") is True and extraction.get("ci_source_p_value") is not None:
        ci_support = (
            "Computed from the reported ratio effect and two-sided p value using "
            "a 95% Wald interval on the log scale."
        )
    measurement = dietary.apply_row(extraction, item.get("direct_exposure") or item.get("exposure"))
    row = {
        "Study": f"{first_author} et al. ({year_match.group(0) if year_match else 'Unknown'}) [PMID: {item.get('pmid')}]",
        "PMID": str(item.get("pmid")),
        "Effect Size": effect,
        "Lower CI": lower,
        "Upper CI": upper,
        "Population": "Human study population described in the cited article",
        "Reference": one_line(item.get("title")),
        "Authors": ", ".join(authors),
        "Journal": one_line(item.get("journal")),
        "Year": year_match.group(0) if year_match else "Unknown",
        "Link": item.get("pubmed_url") or f"https://pubmed.ncbi.nlm.nih.gov/{item.get('pmid')}/",
        "Effect Type": extraction.get("effect_type"),
        "SE": se,
        "Sample Size": extraction.get("total_n"),
        "Gender": extraction.get("gender") or extraction.get("sex"),
        "stratum": extraction.get("stratum"),
        "subgroup": extraction.get("subgroup"),
        "adjusted_model": extraction.get("adjusted_model"),
        "comparison_group": extraction.get("comparison_group"),
        "reference_group": extraction.get("reference_group"),
        "cohort_name": extraction.get("cohort_name") or item.get("cohort_name"),
        "publication_date": item.get("published_date") or item.get("publication_date"),
        "ci_method": extraction.get("ci_method"),
        "ci_source_p_value": extraction.get("ci_source_p_value"),
        "P Value": extraction.get("p_value"),
        "p_value_relation": extraction.get("p_value_relation"),
        "independent_population_id": extraction.get("independent_population_id"),
        "total_n_basis": extraction.get("total_n_basis"),
        "cases_basis": extraction.get("cases_basis"),
        "p_value_provenance": extraction.get("p_value_provenance"),
        "ci_imputed": extraction.get("ci_imputed"),
        "invalid_reported_total_n": extraction.get("invalid_reported_total_n"),
        "Cases": extraction.get("cases"),
        "Estimated Cases": extraction.get("estimated_cases"),
        "Estimated Cases Method": extraction.get("estimated_cases_method"),
        "comparison_direction": extraction.get("comparison_direction"),
        "comparison_direction_imputed": bool(extraction.get("comparison_direction_imputed")),
        "comparison_type_imputed": bool(extraction.get("comparison_type_imputed")),
        "reference_category_imputed": bool(extraction.get("reference_category_imputed")),
        "comparison_imputation_method": extraction.get("comparison_imputation_method"),
        "ci_level_imputed": bool(extraction.get("ci_level_imputed")),
        "effect_size_imputed": bool(extraction.get("effect_size_imputed")),
        "effect_adjusted": bool(extraction.get("effect_adjusted")),
        "poolability_policy_version": extraction.get("poolability_policy_version"),
        "policy_derivations": extraction.get("policy_derivations") or [],
        "Design": extraction.get("design"),
        "Timing": extraction.get("timing"),
        "Continent": extraction.get("continent"),
        "Stage": None,
        "Quality %": jbi.get("score_percent"),
        "Quality Score": jbi.get("grade"),
        "comparison_type": extraction.get("comparison_type"),
        "JBI": jbi.get("answers") or {},
        "exposure_measurement_type": measurement.get("exposure_measurement_type", "unclear"),
        "exposure_measurement_supporting_text": extraction.get("exposure_measurement_supporting_text") or supporting,
        "extraction_supporting_text": {
            "sample_size": supporting,
            "effect_size": supporting,
            "effect_direction": "",
            "p_value": p_value_text,
            "confidence_interval": ci_support,
            "outcome_definition": f"Incident {item.get('cancer')}",
            "exposure_definition": one_line(extraction.get("comparison_type")),
        },
        "effect_record_id": item.get("effect_record_id"),
        "direct_exposure": item.get("direct_exposure") or item.get("exposure"),
        "displayed_exposure": item.get("exposure"),
        "hierarchy_inherited": bool(item.get("hierarchy_inherited")),
        "hierarchy_projection_unpooled": bool(item.get("hierarchy_inherited")),
        "included_in_parent_meta_analysis": not bool(
            item.get("hierarchy_inherited")
        ),
        "inherited_exposure_memberships": item.get(
            "inherited_exposure_memberships"
        ) or [],
    }

    # Preserve explicitly reported reference risks, including sex-specific
    # tables. Never turn the study's fraction of cases into an incidence risk.
    for field, value in extraction.items():
        if re.fullmatch(r"(?:(?:men|women|male|female|article)_)?(?:baseline|unexposed|reference(?:_group)?)_"
                        r"(?:risk|incidence)(?:_(?:by_sex|men|women|male|female|group))?(?:_percent)?|baseline_group", field):
            row[field] = value
    row.update({field: measurement[field] for field in dietary.AUDIT_FIELDS if field in measurement})
    return row


def _apply_to_saved_results_nontransactional(output_dir: Path) -> dict[str, Any]:
    """Add final Moderate-or-Good poolable conventional studies and rebuild diagnostics."""
    import pandas as pd

    sys.path.insert(0, str(REPO_ROOT))
    import meta_analysis

    final_packet = validate_final_screening(output_dir)
    included = [
        item for item in final_packet.get("results", [])
        if item.get("full_text_status") == "INCLUDE_META"
    ]
    # Monthly review holds affect application only; raw screening lineage stays intact.
    from automation.monthly_pipeline import filter_application_records
    included = filter_application_records(included, output_dir)

    changes = []
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in included:
        direct = str(item.get("direct_exposure") or item.get("exposure") or "")
        targets = [
            direct,
            *[
                str(value)
                for value in item.get("inherited_exposure_memberships") or []
            ],
        ]
        seen_targets: set[str] = set()
        for target in targets:
            target_key = target.casefold()
            if not target or target_key in seen_targets:
                continue
            seen_targets.add(target_key)
            grouped[(target, item["cancer"])].append(
                {
                    **item,
                    "exposure": target,
                    "direct_exposure": direct,
                    "hierarchy_inherited": target_key != direct.casefold(),
                }
            )

    for (exposure, cancer), items in grouped.items():
        safe_exposure = re.sub(r"[^a-zA-Z0-9]+", "_", exposure.lower()).strip("_")
        safe_cancer = re.sub(r"[^a-zA-Z0-9]+", "_", cancer.lower()).strip("_")
        cache_paths = [
            CACHE_DIR / safe_exposure / f"{safe_cancer}_incidence_true_{suffix}.json"
            for suffix in ("all", "core")
        ]
        existing_path = next((path for path in cache_paths if path.exists()), None)
        # A clean evidence rebuild has no inherited UI cache. Bootstrap both
        # canonical cache variants so finalized, poolable records immediately
        # become available to the read-only application.
        source_cache = load_json(existing_path, {}) if existing_path else {}
        studies = list(source_cache.get("studies", []))
        window_start = final_packet.get("publication_date_start")
        window_end = final_packet.get("publication_date_end")
        recorded_added = {
            str(pmid)
            for update in source_cache.get("monthly_updates", [])
            if update.get("publication_date_start") == window_start
            and update.get("publication_date_end") == window_end
            for pmid in update.get("added_pmids", [])
        }
        index_by_effect = {
            str(study.get("effect_record_id")): index
            for index, study in enumerate(studies)
            if study.get("effect_record_id")
        }
        legacy_direct_by_pmid = {
            str(study.get("PMID")): index
            for index, study in enumerate(studies)
            if not study.get("effect_record_id")
        }
        appended = []
        refreshed = []
        for item in items:
            pmid = str(item.get("pmid"))
            new_row = study_row(item)
            effect_id = str(
                new_row.get("effect_record_id") or f"legacy-pmid:{pmid}"
            )
            if (
                effect_id not in index_by_effect
                and not item.get("hierarchy_inherited")
                and pmid in legacy_direct_by_pmid
            ):
                index = legacy_direct_by_pmid.pop(pmid)
                studies[index] = new_row
                index_by_effect[effect_id] = index
                refreshed.append(pmid)
                continue
            if effect_id in index_by_effect:
                index = index_by_effect[effect_id]
                if studies[index] != new_row:
                    studies[index] = new_row
                    refreshed.append(pmid)
                continue
            studies.append(new_row)
            index_by_effect[effect_id] = len(studies) - 1
            appended.append(pmid)
        has_hierarchy_projections = any(
            bool(study.get("hierarchy_inherited"))
            or bool(study.get("hierarchy_projection_unpooled"))
            or (
                str(study.get("direct_exposure") or exposure).casefold()
                != exposure.casefold()
            )
            for study in studies
        )
        if not appended and not refreshed and not has_hierarchy_projections:
            # Consolidate duplicate audit entries from an interrupted/replayed
            # run without recomputing an unchanged meta-analysis.
            for path in cache_paths:
                cache = load_json(path, dict(source_cache))
                cache["exposure"] = exposure
                cache["cancer"] = cancer
                cache["outcome"] = "Incidence"
                cache["canonical_track"] = "chatgpt"
                cache["screening_protocol_version"] = SCREENING_PROTOCOL_VERSION
                cache["screening_models"] = {
                    stage: configured_screening_model(stage) for stage in SCREENING_MODEL_CONFIG
                }
                other_updates = [
                    update for update in cache.get("monthly_updates", [])
                    if not (
                        update.get("publication_date_start") == window_start
                        and update.get("publication_date_end") == window_end
                    )
                ]
                if recorded_added:
                    other_updates.append(
                        {
                            "publication_date_start": window_start,
                            "publication_date_end": window_end,
                            "added_pmids": sorted(recorded_added),
                        }
                    )
                cache["monthly_updates"] = other_updates
                save_json(path, json_compatible(cache), indent=4, ensure_ascii=True)
            changes.append(
                {
                    "exposure": exposure,
                    "cancer": cancer,
                    "status": "previously_applied" if recorded_added else "already_present",
                    "added_pmids": sorted(recorded_added),
                }
            )
            continue

        direct_studies = [
            study
            for study in studies
            if not bool(study.get("hierarchy_inherited"))
            and not bool(study.get("hierarchy_projection_unpooled"))
            and str(study.get("direct_exposure") or exposure).casefold()
            == exposure.casefold()
        ]
        frame = pd.DataFrame(direct_studies)
        for column in ("Effect Size", "Lower CI", "Upper CI", "SE", "Cases", "Sample Size", "Estimated Cases"):
            if column in frame:
                frame[column] = pd.to_numeric(
                    frame[column].astype(str).str.replace(",", "", regex=False).str.strip(), errors="coerce"
                )
        screening_stats = dict(source_cache.get("screening_stats") or {
            "total_fetched": len(final_packet.get("results", [])),
            "after_prefilter": len(final_packet.get("results", [])),
            "llm_screened_in": sum(
                item.get("full_text_status")
                in {"INCLUDE_META", "ELIGIBLE_NOT_POOLABLE"}
                for item in final_packet.get("results", [])
            ),
            "llm_screened_out": sum(
                item.get("full_text_status") == "EXCLUDE"
                for item in final_packet.get("results", [])
            ),
            "extracted": len(direct_studies),
        })
        screening_stats["extracted"] = len(direct_studies)
        if direct_studies:
            result = meta_analysis.perform_meta_analysis(
                frame,
                cancer,
                exposure,
                outcome="Incidence",
                exclude_meta=True,
                df_all=frame,
                screening_stats=screening_stats,
            )
        else:
            result = {
                "success": True,
                "studies": [],
                "summary_html": (
                    "<p>Child-exposure evidence is displayed for hierarchy "
                    "navigation but is not pooled into this parent exposure. "
                    "No direct parent-exposure estimate is available.</p>"
                ),
                "headline": None,
                "screening_stats": {**screening_stats, "extracted": 0},
                "plot_url": None,
                "funnel_plot_url": None,
                "baujat_plot_url": None,
            }
        if not result.get("success"):
            raise RuntimeError(f"Meta-analysis rebuild failed for {exposure}/{cancer}: {result}")
        for path in cache_paths:
            cache = load_json(path, dict(source_cache))
            for key in (
                "studies", "summary_html", "headline", "screening_stats",
                "plot_url", "funnel_plot_url", "baujat_plot_url",
            ):
                cache[key] = studies if key == "studies" else result.get(key)
            cache["exposure"] = exposure
            cache["cancer"] = cancer
            cache["outcome"] = "Incidence"
            cache["canonical_track"] = "chatgpt"
            cache["screening_protocol_version"] = SCREENING_PROTOCOL_VERSION
            cache["screening_models"] = {
                stage: configured_screening_model(stage) for stage in SCREENING_MODEL_CONFIG
            }
            cache["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            all_added = sorted(recorded_added | set(appended))
            updates = [
                update for update in cache.get("monthly_updates", [])
                if not (
                    update.get("publication_date_start") == window_start
                    and update.get("publication_date_end") == window_end
                )
            ]
            updates.append(
                {
                    "publication_date_start": window_start,
                    "publication_date_end": window_end,
                    "added_pmids": all_added,
                }
            )
            cache["monthly_updates"] = updates
            save_json(path, json_compatible(cache), indent=4, ensure_ascii=True)
        changes.append(
            {
                "exposure": exposure,
                "cancer": cancer,
                "status": "updated",
                "added_pmids": sorted(recorded_added | set(appended)),
                "refreshed_pmids": refreshed,
                "studies_after": len(studies),
                "direct_studies_pooled": len(direct_studies),
                "hierarchy_projections_displayed_unpooled": (
                    len(studies) - len(direct_studies)
                ),
                "headline": result.get("headline"),
            }
        )
    packet = {"created_at": datetime.now().astimezone().isoformat(), "changes": changes}
    save_json(output_dir / "applied_changes.json", json_compatible(packet))
    print(json.dumps(packet, indent=2, default=str))
    return packet


def _restore_atomic_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".rollback.tmp")
    temporary.write_bytes(payload)
    temporary.replace(path)


def apply_to_saved_results(output_dir: Path) -> dict[str, Any]:
    """Validate first, then atomically roll back every touched JSON cache on error."""
    final_packet = validate_final_screening(output_dir)
    targets: set[Path] = {output_dir / "applied_changes.json"}
    for item in final_packet.get("results", []):
        if item.get("full_text_status") != "INCLUDE_META":
            continue
        direct = str(item.get("direct_exposure") or item.get("exposure") or "")
        exposures = [direct, *(item.get("inherited_exposure_memberships") or [])]
        for exposure in exposures:
            targets.update(_canonical_cache_paths(str(exposure), str(item.get("cancer") or "")))
    backups = {
        path: path.read_bytes() if path.is_file() else None
        for path in sorted(targets, key=str)
    }
    try:
        packet = _apply_to_saved_results_nontransactional(output_dir)
        sealed = {
            **packet,
            "schema_version": 2,
            "semantic_contract_version": SEMANTIC_CONTRACT_VERSION,
            "source_final_screening_sha256": artifact_sha256(
                output_dir / "final_screening.json"
            ),
            "source_final_results_digest": final_packet.get("results_digest"),
            "changes_digest": digest_json(packet.get("changes", [])),
        }
        sealed["packet_digest"] = digest_json(sealed)
        save_json(output_dir / "applied_changes.json", json_compatible(sealed))
        return sealed
    except Exception:
        for path, payload in backups.items():
            if payload is None:
                path.unlink(missing_ok=True)
            else:
                _restore_atomic_bytes(path, payload)
        raise


def _canonical_cache_paths(exposure: str, cancer: str) -> list[Path]:
    safe_exposure = re.sub(
        r"[^a-zA-Z0-9]+", "_", exposure.lower()
    ).strip("_")
    safe_cancer = re.sub(
        r"[^a-zA-Z0-9]+", "_", cancer.lower()
    ).strip("_")
    return [
        CACHE_DIR
        / safe_exposure
        / f"{safe_cancer}_incidence_true_{suffix}.json"
        for suffix in ("all", "core")
    ]


def _replace_unsearched_parent_rows(
    path: Path,
    exposure: str,
    cancer: str,
    retained: list[dict[str, Any]],
    removed: list[dict[str, Any]],
    final_packet: dict[str, Any],
) -> None:
    """Preserve parent-direct rows while replacing revised child projections."""
    import pandas as pd

    sys.path.insert(0, str(REPO_ROOT))
    import meta_analysis

    cached = load_json(path, {}) if path.exists() else {}
    if retained:
        frame = pd.DataFrame(retained)
        for column in (
            "Effect Size", "Lower CI", "Upper CI", "SE", "Cases",
            "Sample Size", "Estimated Cases",
        ):
            if column in frame:
                frame[column] = pd.to_numeric(
                    frame[column].astype(str).str.replace(",", "", regex=False).str.strip(),
                    errors="coerce",
                )
        result = meta_analysis.perform_meta_analysis(
            frame,
            cancer,
            exposure,
            outcome="Incidence",
            exclude_meta=True,
            df_all=frame,
            screening_stats=cached.get("screening_stats"),
        )
        if not result.get("success"):
            raise RuntimeError(
                f"Unsearched parent rebuild failed for {exposure}/{cancer}: {result}"
            )
        studies = result.get("studies")
        if not isinstance(studies, list):
            studies = retained
    else:
        studies = []
        result = {
            "summary_html": (
                "<p>No studies remain after revised child memberships were rebuilt.</p>"
            ),
            "headline": None,
            "screening_stats": cached.get("screening_stats") or {},
            "plot_url": None,
            "funnel_plot_url": None,
            "baujat_plot_url": None,
        }
    cached.update(
        {
            "studies": studies,
            "exposure": exposure,
            "cancer": cancer,
            "outcome": "Incidence",
            "canonical_track": "chatgpt",
            "screening_models": dict(final_packet["screening_models"]),
            "screening_input_digests": dict(
                final_packet["screening_input_digests"]
            ),
            "screening_protocol_version": final_packet["protocol_version"],
            "authoritative_child_rollup_revision": {
                "mode": "preserve_unsearched_parent_direct_rows",
                "removed_inherited_rows": removed,
            },
        }
    )
    for key in (
        "summary_html", "headline", "screening_stats", "plot_url",
        "funnel_plot_url", "baujat_plot_url",
    ):
        cached[key] = result.get(key)
    save_json(path, json_compatible(cached), indent=4, ensure_ascii=True)


def _display_repo_path(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _normalised_comparison(value: Any) -> str:
    return re.sub(
        r"[^a-z0-9]+", " ", str(value or "").casefold()
    ).strip()


def _direct_exposure(study: dict[str, Any], fallback: str) -> str:
    return str(
        study.get("direct_exposure")
        or study.get("Direct Exposure")
        or fallback
    ).strip()


def _source_record_id(
    source: str,
    cancer: str,
    study: dict[str, Any],
) -> str:
    explicit = str(study.get("effect_record_id") or "").strip()
    payload = {
        "source": source,
        "cancer": cancer,
        "pmid": str(study.get("PMID") or ""),
        "direct_exposure": _direct_exposure(study, source),
        "effect_record_id": explicit,
        "effect_type": str(study.get("Effect Type") or "").upper(),
        "effect_size": study.get("Effect Size"),
        "ci_lower": study.get("Lower CI"),
        "ci_upper": study.get("Upper CI"),
        "comparison": _normalised_comparison(
            study.get("comparison_type")
            or (study.get("extraction_supporting_text") or {}).get(
                "exposure_definition"
            )
        ),
    }
    material = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def included_reclassification_records() -> list[dict[str, Any]]:
    """Use included source caches only to define the immutable PMID universe."""
    records: dict[str, dict[str, Any]] = {}
    for source in reclassification_targets():
        for cancer in CANCER_QUERIES:
            cache_path = next(
                (
                    path
                    for path in _canonical_cache_paths(source, cancer)
                    if path.exists()
                ),
                None,
            )
            if cache_path is None:
                continue
            cached = load_json(cache_path, {})
            if not isinstance(cached, dict):
                raise ValueError(
                    f"Included cache {cache_path} must be an object"
                )
            legacy_lineage = {
                "screening_protocol_version": cached.get(
                    "screening_protocol_version"
                ),
                "screening_models": cached.get("screening_models"),
                "canonical_track": cached.get("canonical_track"),
            }
            for study in cached.get("studies", []):
                if not isinstance(study, dict):
                    continue
                pmid = str(study.get("PMID") or "").strip()
                if not pmid or pmid.casefold() in {"none", "nan"}:
                    continue
                if (
                    _direct_exposure(study, source).casefold()
                    != source.casefold()
                ):
                    continue
                record_id = _source_record_id(source, cancer, study)
                records[record_id] = {
                    "source_record_id": record_id,
                    "source_exposure": source,
                    "cancer": cancer,
                    "outcome": "Incidence",
                    "pmid": pmid,
                    "source_study": study,
                    "legacy_source_lineage": legacy_lineage,
                }
    return sorted(
        records.values(),
        key=lambda item: (
            item["source_exposure"].casefold(),
            item["cancer"].casefold(),
            not item["pmid"].isdigit(),
            int(item["pmid"])
            if item["pmid"].isdigit()
            else item["pmid"],
            item["source_record_id"],
        ),
    )


def _reclassification_context_metadata(
    exposure: str,
    source_exposures: set[str],
    targets: Mapping[str, list[str]],
) -> dict[str, Any]:
    """Describe binding source/target roles for the screening prompts."""
    target_for = sorted(
        source
        for source in source_exposures
        if exposure in targets.get(source, [])
    )
    roles = []
    if exposure in source_exposures:
        roles.append("source")
    if target_for:
        roles.append("approved_target")
    wording = {
        "Fish oil": (
            "Include this direct Fish oil context only when the article explicitly "
            "uses fish-oil wording for the exposure; DHA/EPA-only wording is not Fish oil."
        ),
        "Omega-3 fatty acids": (
            "Include this direct Omega-3 context only with explicit omega-3/n-3 family "
            "wording; DHA-, EPA-, or other atomic-only wording belongs to the atomic "
            "context and reaches Omega-3 only through post-screen hierarchy roll-up."
        ),
        "Tomato": (
            "Include this direct Tomato context only with explicit tomato wording; "
            "lycopene-only wording is not Tomato."
        ),
        "Lycopene": "Assess explicit lycopene wording as Lycopene, not Tomato.",
        "Eicosapentaenoic acid": (
            "Explicit EPA/eicosapentaenoic-acid wording may support this atomic target "
            "without fish-oil or omega-3 family wording."
        ),
        "Docosahexaenoic acid": (
            "Explicit DHA/docosahexaenoic-acid wording may support this atomic target "
            "without fish-oil or omega-3 family wording."
        ),
    }.get(
        exposure,
        "Require article wording that directly supports this requested atomic exposure.",
    )
    return {
        "reclassification_roles": roles,
        "approved_target_for_sources": target_for,
        "classification_instruction": wording,
    }


def discover_reclassification(
    output_dir: Path,
    force: bool = False,
) -> dict[str, Any]:
    """EFetch included PMIDs and create source/target contexts with ESearch=0."""
    source_records = included_reclassification_records()
    targets = reclassification_targets()
    source_digest = hashlib.sha256(
        json.dumps(
            {"records": source_records, "targets": targets},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    candidate_path = output_dir / "candidates.json"
    existing = load_json(candidate_path, {})
    if (
        not force
        and existing.get("run_mode") == "included_reclassification"
        and existing.get("source_records_digest") == source_digest
        and isinstance(existing.get("articles"), list)
    ):
        return existing

    contexts_by_pmid: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for record in source_records:
        source = record["source_exposure"]
        cancer = record["cancer"]
        contexts_by_pmid[record["pmid"]].add((source, cancer))
        for target in targets[source]:
            contexts_by_pmid[record["pmid"]].add((target, cancer))
    pmids = sorted(
        contexts_by_pmid,
        key=lambda value: (
            not value.isdigit(),
            int(value) if value.isdigit() else value,
        ),
    )
    started = time.time()
    if pmids:
        api_key_status = configure_entrez(validate_api_key=False)
        articles, fetch_requests = entrez_fetch(pmids)
        missing = sorted(set(pmids).difference(articles))
        if missing:
            raise RuntimeError(
                "NCBI EFetch omitted included PMIDs; reclassification stopped: "
                + ", ".join(missing)
            )
    else:
        api_key_status, articles, fetch_requests = "not_required", {}, 0

    combined = exposure_catalog("combined")
    source_by_norm = {
        name.casefold(): str(entry.get("catalog_source") or "current")
        for name, entry in combined.items()
    }
    source_exposures_by_scope: dict[tuple[str, str], set[str]] = defaultdict(set)
    for source_record in source_records:
        source_exposures_by_scope[
            (source_record["pmid"], source_record["cancer"])
        ].add(source_record["source_exposure"])

    candidate_records = []
    for pmid in pmids:
        record = dict(articles[pmid])
        record["published_date"] = (
            record.get("journal_publication_date")
            or record.get("electronic_publication_date")
            or record.get("published_date")
            or "Unknown"
        )
        record["candidate_contexts"] = [
            {
                "exposure": exposure,
                "cancer": cancer,
                "outcome": "Incidence",
                "catalog_source": source_by_norm.get(
                    exposure.casefold(), "current"
                ),
                **_reclassification_context_metadata(
                    exposure,
                    source_exposures_by_scope[(pmid, cancer)],
                    targets,
                ),
            }
            for exposure, cancer in sorted(
                contexts_by_pmid[pmid],
                key=lambda item: (
                    item[0].casefold(), item[1].casefold()
                ),
            )
        ]
        candidate_records.append(record)
    revision_date = str(
        revision_manifest().get("revision_date") or date.today()
    )
    listed = sorted(
        {
            context["exposure"]
            for article in candidate_records
            for context in article["candidate_contexts"]
        },
        key=str.casefold,
    )
    packet = {
        "schema_version": 1,
        "created_at": datetime.now().astimezone().isoformat(),
        "run_mode": "included_reclassification",
        "publication_date_start": None,
        "publication_date_end": revision_date,
        "selected_exposures": listed,
        "catalog": "combined",
        "revision_aware": True,
        "source_records_digest": source_digest,
        "cancer_types": list(CANCER_QUERIES),
        "saved_contexts_omitted": 0,
        "redundant_parent_contexts_omitted": 0,
        "redundant_parent_context_omissions": [],
        "ncbi_api_key_status": api_key_status,
        "ncbi_requests": {
            "esearch": 0,
            "efetch": fetch_requests,
            "total": fetch_requests,
        },
        "candidate_pmids": len(candidate_records),
        "candidate_contexts": sum(
            len(item["candidate_contexts"])
            for item in candidate_records
        ),
        "included_source_effects": len(source_records),
        "elapsed_seconds": round(time.time() - started, 1),
        "reclassification_targets": targets,
        "reclassification_source_records": source_records,
        "articles": candidate_records,
    }
    save_json(candidate_path, packet)
    return packet


def _finite_float(value: Any) -> float | None:
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _close_reported_number(left: Any, right: Any) -> bool:
    first, second = _finite_float(left), _finite_float(right)
    return (
        first is not None
        and second is not None
        and math.isclose(
            first, second, rel_tol=1e-6, abs_tol=1e-8
        )
    )


def _comparison_agrees(left: Any, right: Any) -> bool:
    first = _normalised_comparison(left)
    second = _normalised_comparison(right)
    if not first or not second:
        return False
    if first in second or second in first:
        return True
    first_tokens, second_tokens = set(first.split()), set(second.split())
    return (
        len(first_tokens & second_tokens)
        / max(1, len(first_tokens | second_tokens))
        >= 0.5
    )


def _same_reported_effect(
    source_study: dict[str, Any],
    target_row: dict[str, Any],
) -> bool:
    source_type = str(
        source_study.get("Effect Type") or ""
    ).strip().upper()
    target_type = str(
        target_row.get("Effect Type") or ""
    ).strip().upper()
    if not source_type or source_type != target_type:
        return False
    if not all(
        _close_reported_number(
            source_study.get(field), target_row.get(field)
        )
        for field in ("Effect Size", "Lower CI", "Upper CI")
    ):
        return False
    source_comparison = source_study.get("comparison_type") or (
        source_study.get("extraction_supporting_text") or {}
    ).get("exposure_definition")
    target_comparison = target_row.get("comparison_type") or (
        target_row.get("extraction_supporting_text") or {}
    ).get("exposure_definition")
    return _comparison_agrees(source_comparison, target_comparison)


def _target_effect_is_persisted(
    target: str,
    cancer: str,
    target_item: dict[str, Any],
) -> bool:
    expected = study_row(target_item)
    pmid = str(expected.get("PMID") or "")
    for path in _canonical_cache_paths(target, cancer):
        if not path.exists():
            continue
        for study in load_json(path, {}).get("studies", []):
            if (
                str(study.get("PMID") or "") == pmid
                and _direct_exposure(study, target).casefold()
                == target.casefold()
                and _same_reported_effect(expected, study)
            ):
                return True
    return False


def _validate_reclassification_final_lineage(
    output_dir: Path,
    final_packet: dict[str, Any],
) -> None:
    expected_models = {
        stage: configured_screening_model(stage)
        for stage in ("first", "second", "full_text")
    }
    lineage = validate_abstract_screen_lineage(output_dir)
    second_packet = lineage["second_packet"]
    expected_full_contexts: dict[str, dict[str, Any]] = {}
    included_contexts: set[str] = set()
    for item in second_packet.get("results", []):
        context = str(item.get("context_id") or "")
        if item.get("eligibility") == "INCLUDE":
            included_contexts.add(context)
        # validate_abstract_screen_lineage already verified each INCLUDE gate
        # under the packet's sealed policy, including historical N requirements.
        if item.get("eligibility") != "INCLUDE" and item.get("needs_full_text"):
            raise RuntimeError(
                f"Second-screen full-text gate is stale or tampered for {context}"
            )
        if item.get("needs_full_text") is True and item.get("pmcid"):
            expected_full_contexts[context] = item

    full_path = output_dir / "full_text_review.json"
    full_packet = load_json(full_path, {})
    if not screen_packet_is_reusable(full_packet, "full_text"):
        raise RuntimeError(
            "Reclassification full_text packet has stale model/protocol lineage"
        )
    full_results = full_packet.get("results", [])
    actual_full_contexts = {
        str(item.get("context_id") or ""): item for item in full_results
    }
    if (
        len(actual_full_contexts) != len(full_results)
        or set(actual_full_contexts) != set(expected_full_contexts)
    ):
        raise RuntimeError(
            "Conditional Luna full-text contexts do not match the exact Sol post-Wald gate"
        )
    for context, item in actual_full_contexts.items():
        expected = expected_full_contexts[context]
        if (
            item.get("pmc_source_status") not in {"full_text", pdf_only_policy.STATUS}
            or item.get("manual_adjudication")
            or str(item.get("pmcid") or "") != str(expected.get("pmcid") or "")
        ):
            raise RuntimeError(
                f"Conditional Luna review lacks verified PMC lineage for {context}"
            )
    usage = full_packet.get("usage") or {}
    if any(item.get("pmc_source_status") == "full_text" for item in actual_full_contexts.values()) and int(usage.get("calls") or 0) <= 0:
        raise RuntimeError(
            "Conditional Luna gate contexts have no recorded model call"
        )

    expected_requirements = full_text_source_requirements(
        expected_full_contexts.values()
    )
    expected_identities = full_text_source_identities(
        lineage["candidates_packet"], expected_full_contexts.values()
    )
    expected_sources = full_text_source_manifest(
        output_dir / "full_text",
        expected_requirements,
        expected_identities=expected_identities,
    )
    if expected_sources is None:
        raise RuntimeError("A required conditional-Luna PMC artifact is missing")
    source_manifest = expected_sources[1]
    if any(
        item.get("status") not in {"full_text", pdf_only_policy.STATUS}
        for item in source_manifest.values()
    ):
        raise RuntimeError(
            "A conditional-Luna source artifact is not verified full PMC text"
        )
    expected_full_input = stage_input_digest(
        "full_text",
        expected_models["full_text"],
        {
            "second_screen_sha256": lineage["second_screen_sha256"],
            "source_manifest": source_manifest,
        },
    )
    if (
        full_packet.get("input_digest") != expected_full_input
        or full_packet.get("source_second_screen_sha256")
        != lineage["second_screen_sha256"]
        or full_packet.get("source_manifest") != source_manifest
    ):
        raise RuntimeError(
            "Full-text packet is not bound to the exact Sol artifact and PMC texts"
        )

    final_results = final_packet.get("results", [])
    final_contexts = {
        str(item.get("context_id") or ""): item for item in final_results
    }
    if (
        len(final_contexts) != len(final_results)
        or set(final_contexts) != included_contexts
    ):
        raise RuntimeError(
            "Final packet does not contain one disposition for every Sol-included context"
        )
    for context in expected_full_contexts:
        final_item = final_contexts[context]
        if final_item.get("pmc_source_status") == pdf_only_policy.STATUS:
            pmcid = str(expected_full_contexts[context].get("pmcid") or "").upper()
            pdf_only_policy.validate_exclusion_result(final_item, expected_full_contexts[context], source_manifest[pmcid])
        elif final_item.get("pmc_source_status") != "full_text":
            raise RuntimeError(
                f"Final disposition bypasses conditional Luna PMC review for {context}"
            )

    expected_digests = {
        "first": lineage["first_screen_sha256"],
        "second": lineage["second_screen_sha256"],
        "full_text": artifact_sha256(full_path),
    }
    if (
        final_packet.get("canonical_track") != "chatgpt"
        or final_packet.get("protocol_version")
        != SCREENING_PROTOCOL_VERSION
        or final_packet.get("screening_models") != expected_models
        or final_packet.get("screening_input_digests")
        != expected_digests
    ):
        raise RuntimeError(
            "Reclassification final packet has stale model/protocol lineage"
        )


def _rebuild_reclassified_source_cache(
    path: Path,
    source: str,
    cancer: str,
    retained: list[dict[str, Any]],
    removed_record_ids: list[str],
    final_packet: dict[str, Any],
) -> None:
    import pandas as pd

    sys.path.insert(0, str(REPO_ROOT))
    import meta_analysis

    cache = load_json(path, {})
    cache["studies"] = retained
    cache["exposure"] = source
    cache["cancer"] = cancer
    cache["outcome"] = "Incidence"
    cache["canonical_track"] = "chatgpt"
    cache["screening_models"] = dict(
        final_packet["screening_models"]
    )
    cache["screening_input_digests"] = dict(
        final_packet["screening_input_digests"]
    )
    cache["screening_protocol_version"] = final_packet[
        "protocol_version"
    ]
    cache.setdefault("reclassification_updates", []).append(
        {
            "revision_date": revision_manifest().get("revision_date"),
            "removed_source_record_ids": sorted(
                removed_record_ids
            ),
            "rule": "target_persisted_before_source_removal",
        }
    )
    if retained:
        import pandas as pd

        frame = pd.DataFrame(retained)
        for column in (
            "Effect Size", "Lower CI", "Upper CI", "SE", "Cases",
            "Sample Size", "Estimated Cases",
        ):
            if column in frame:
                frame[column] = pd.to_numeric(
                    frame[column], errors="coerce"
                )
        result = meta_analysis.perform_meta_analysis(
            frame,
            cancer,
            source,
            outcome="Incidence",
            exclude_meta=True,
            df_all=frame,
            screening_stats=cache.get("screening_stats"),
        )
        if not result.get("success"):
            raise RuntimeError(
                f"Source-cache rebuild failed for {source}/{cancer}: "
                f"{result}"
            )
        for key in (
            "summary_html", "headline", "screening_stats", "plot_url",
            "funnel_plot_url", "baujat_plot_url",
        ):
            cache[key] = result.get(key)
    else:
        cache.update(
            {
                "summary_html": (
                    "<p>No directly included studies remain after audited "
                    "exposure reclassification.</p>"
                ),
                "headline": None,
                "plot_url": None,
                "funnel_plot_url": None,
                "baujat_plot_url": None,
            }
        )
    save_json(
        path, json_compatible(cache), indent=4, ensure_ascii=True
    )


def apply_reclassification_results(
    output_dir: Path,
) -> dict[str, Any]:
    """Write targets first and remove only a verified identical source effect."""
    candidates = load_json(output_dir / "candidates.json", {})
    if candidates.get("run_mode") != "included_reclassification":
        raise RuntimeError(
            "Reclassification apply requires an included-only candidate packet"
        )
    final_packet = load_json(output_dir / "final_screening.json", {})
    _validate_reclassification_final_lineage(output_dir, final_packet)

    target_apply = apply_to_saved_results(output_dir)
    result_by_context = {
        str(item.get("context_id") or ""): item
        for item in final_packet.get("results", [])
    }
    removal_ids: dict[tuple[str, str], set[str]] = defaultdict(set)
    audit_records = []
    for record in (
        candidates.get("reclassification_source_records") or []
    ):
        source = str(record["source_exposure"])
        cancer = str(record["cancer"])
        pmid = str(record["pmid"])
        source_result = result_by_context.get(
            context_id(pmid, source, cancer)
        )
        base = {
            "source_record_id": record["source_record_id"],
            "pmid": pmid,
            "source_exposure": source,
            "cancer": cancer,
            "source_final_status": (
                source_result.get("full_text_status")
                if source_result
                else "MISSING"
            ),
            "source_screen_reason": (
                source_result.get("reason")
                if source_result
                else "The source screening context is missing."
            ),
        }
        if (
            source_result
            and source_result.get("full_text_status")
            == "INCLUDE_META"
        ):
            audit_records.append(
                {
                    **base,
                    "action": "retained_source_reaffirmed",
                    "accepted_targets": [],
                    "reason": (
                        "Fresh Luna-Sol-Luna screening reaffirmed explicit "
                        "source wording."
                    ),
                }
            )
            continue
        matched = []
        for target in candidates[
            "reclassification_targets"
        ].get(source, []):
            target_result = result_by_context.get(
                context_id(pmid, target, cancer)
            )
            if (
                target_result
                and target_result.get("full_text_status")
                == "INCLUDE_META"
                and _same_reported_effect(
                    record["source_study"],
                    study_row(target_result),
                )
            ):
                matched.append((target, target_result))
        if not matched:
            audit_records.append(
                {
                    **base,
                    "action": "retained_for_adjudication",
                    "accepted_targets": [],
                    "reason": (
                        "No accepted target matched the same PMID, effect, "
                        "CI, effect type, and comparison."
                    ),
                }
            )
            continue
        persisted = [
            target
            for target, target_result in matched
            if _target_effect_is_persisted(
                target, cancer, target_result
            )
        ]
        if not persisted:
            audit_records.append(
                {
                    **base,
                    "action": "retained_for_adjudication",
                    "accepted_targets": [
                        target for target, _ in matched
                    ],
                    "reason": (
                        "Matching target screening passed, but the same "
                        "target effect was not verified in cache; source "
                        "retained."
                    ),
                }
            )
            continue
        removal_ids[(source, cancer)].add(
            record["source_record_id"]
        )
        audit_records.append(
            {
                **base,
                "action": "moved_to_verified_targets",
                "accepted_targets": persisted,
                "reason": (
                    "Same PMID/effect was accepted and verified in target "
                    "before source removal."
                ),
            }
        )

    originals: dict[Path, dict[str, Any]] = {}
    planned = []
    for (source, cancer), identifiers in sorted(
        removal_ids.items()
    ):
        for path in _canonical_cache_paths(source, cancer):
            if not path.exists():
                continue
            cached = load_json(path, {})
            retained, removed = [], []
            for study in cached.get("studies", []):
                record_id = _source_record_id(
                    source, cancer, study
                )
                if (
                    _direct_exposure(
                        study, source
                    ).casefold() == source.casefold()
                    and record_id in identifiers
                ):
                    removed.append(record_id)
                else:
                    retained.append(study)
            if removed:
                originals[path] = cached
                planned.append(
                    (path, source, cancer, retained, removed)
                )
    cache_changes = []
    try:
        for path, source, cancer, retained, removed in planned:
            _rebuild_reclassified_source_cache(
                path,
                source,
                cancer,
                retained,
                removed,
                final_packet,
            )
            cache_changes.append(
                {
                    "cache": _display_repo_path(path),
                    "removed_source_record_ids": sorted(removed),
                    "studies_after": len(retained),
                }
            )
    except Exception:
        for path, original in originals.items():
            save_json(
                path, original, indent=4, ensure_ascii=True
            )
        raise

    packet = {
        "schema_version": 1,
        "created_at": datetime.now().astimezone().isoformat(),
        "run_mode": "included_reclassification",
        "transaction_rule": (
            "target_persisted_before_source_removal"
        ),
        "target_apply": target_apply,
        "records": audit_records,
        "cache_changes": cache_changes,
        "moved_source_effects": sum(
            item["action"] == "moved_to_verified_targets"
            for item in audit_records
        ),
        "retained_source_effects": sum(
            item["action"] != "moved_to_verified_targets"
            for item in audit_records
        ),
    }
    save_json(
        output_dir / "reclassification_applied_changes.json",
        json_compatible(packet),
    )
    return packet


def apply_revision_authoritative_results(
    output_dir: Path,
) -> dict[str, Any]:
    """Replace every searched direct cache, including zero-inclusion scopes."""
    candidates = load_json(output_dir / "candidates.json", {})
    final_packet = load_json(output_dir / "final_screening.json", {})
    exclusions = load_json(output_dir / "exclusions.json", {})
    if candidates.get("run_mode") == "included_reclassification":
        raise RuntimeError(
            "Authoritative revision apply cannot consume an included-only "
            "reclassification packet"
        )
    if not candidates.get("revision_aware"):
        raise RuntimeError(
            "Authoritative revision apply requires a revision-aware packet"
        )

    required_models = {
        "first": "gpt-5.6-luna",
        "second": "gpt-5.6-sol",
        "full_text": "gpt-5.6-luna",
    }
    _validate_reclassification_final_lineage(output_dir, final_packet)
    if final_packet.get("screening_models") != required_models:
        raise RuntimeError(
            "Authoritative revision apply requires the approved "
            "gpt-5.6 Luna/Sol/Luna model sequence"
        )

    expected_context_ids = {
        context_id(str(article.get("pmid") or ""), item["exposure"], item["cancer"])
        for article in candidates.get("articles", [])
        for item in article.get("candidate_contexts", [])
    }
    final_by_context = {
        str(item.get("context_id") or ""): item
        for item in final_packet.get("results", [])
        if str(item.get("context_id") or "")
    }
    exclusion_by_context = {
        str(item.get("context_id") or ""): item
        for item in exclusions.get("records", [])
        if str(item.get("context_id") or "")
    }
    disposition_by_context = dict(exclusion_by_context)
    disposition_by_context.update(final_by_context)
    if set(disposition_by_context) != expected_context_ids:
        missing = sorted(expected_context_ids.difference(disposition_by_context))
        unexpected = sorted(set(disposition_by_context).difference(expected_context_ids))
        raise RuntimeError(
            "Authoritative revision apply requires one terminal disposition per "
            f"candidate context; missing={missing}, unexpected={unexpected}"
        )

    selected_exposures = [
        str(value) for value in candidates.get("selected_exposures", [])
    ]
    selected_norms = {value.casefold() for value in selected_exposures}
    cancers = [str(value) for value in candidates.get("cancer_types", [])]
    hierarchy = exposure_hierarchy()
    unsearched_parent_scopes = {
        (parent, cancer)
        for child in selected_exposures
        for parent in hierarchy_ancestors(child, hierarchy)
        if parent.casefold() not in selected_norms
        for cancer in cancers
    }
    omissions = candidates.get("redundant_parent_context_omissions") or []
    omission_by_context = {
        (
            str(item.get("pmid") or ""),
            str(
                (item.get("omitted_context") or {}).get("exposure")
                or item.get("omitted_parent_exposure")
                or ""
            ).casefold(),
            str((item.get("omitted_context") or {}).get("cancer") or "").casefold(),
        ): item
        for item in omissions
    }

    removal_audit: list[dict[str, Any]] = []
    mutation_scopes = {
        (exposure, cancer)
        for exposure in selected_exposures
        for cancer in cancers
    }
    mutation_scopes.update(unsearched_parent_scopes)
    for item in final_packet.get("results", []):
        if item.get("full_text_status") != "INCLUDE_META":
            continue
        direct = str(item.get("direct_exposure") or item.get("exposure") or "")
        cancer = str(item.get("cancer") or "")
        mutation_scopes.add((direct, cancer))
        mutation_scopes.update(
            (str(parent), cancer)
            for parent in item.get("inherited_exposure_memberships") or []
        )
    mutation_paths = {
        path
        for exposure, cancer in mutation_scopes
        if exposure and cancer
        for path in _canonical_cache_paths(exposure, cancer)
    }
    originals = {
        path: load_json(path, {}) if path.exists() else None
        for path in mutation_paths
    }

    for exposure in selected_exposures:
        for cancer in cancers:
            for path in _canonical_cache_paths(exposure, cancer):
                cached = load_json(path, {}) if path.exists() else {}
                for study in cached.get("studies", []):
                    if not isinstance(study, dict):
                        continue
                    pmid = str(study.get("PMID") or "").strip()
                    direct = _direct_exposure(study, exposure)
                    record = {
                        "cache": _display_repo_path(path),
                        "pmid": pmid,
                        "source_exposure": exposure,
                        "direct_exposure": direct,
                        "cancer": cancer,
                        "source_record_id": _source_record_id(exposure, cancer, study),
                    }
                    if direct.casefold() != exposure.casefold():
                        removal_audit.append(
                            {
                                **record,
                                "disposition": "prior_hierarchy_projection_rebuilt",
                                "reason": (
                                    "The prior inherited parent projection is recreated "
                                    "only from freshly accepted child evidence after "
                                    "direct screening."
                                ),
                            }
                        )
                        continue
                    cid = context_id(pmid, exposure, cancer)
                    disposition = disposition_by_context.get(cid)
                    if disposition is not None:
                        removal_audit.append(
                            {
                                **record,
                                "disposition": str(
                                    disposition.get("full_text_status")
                                    or disposition.get("disposition")
                                    or "EXCLUDED_FROM_CONTEXT"
                                ),
                                "reason": str(
                                    disposition.get("reason")
                                    or "Fresh screening supplied a terminal disposition."
                                ),
                            }
                        )
                        continue
                    omission = omission_by_context.get(
                        (pmid, exposure.casefold(), cancer.casefold())
                    )
                    if omission is not None:
                        child_ids = [
                            context_id(pmid, child["exposure"], child["cancer"])
                            for child in omission.get("child_contexts", [])
                        ]
                        if child_ids and all(
                            child_id in disposition_by_context for child_id in child_ids
                        ):
                            removal_audit.append(
                                {
                                    **record,
                                    "disposition": "redundant_parent_context_omitted",
                                    "reason": str(omission.get("reason") or ""),
                                    "child_context_ids": child_ids,
                                }
                            )
                            continue
                    raise RuntimeError(
                        "Fail-closed authoritative revision: saved row lacks a "
                        f"terminal disposition ({exposure}/{cancer}/PMID {pmid})"
                    )

    revision_date = revision_manifest().get("revision_date")
    digests = dict(final_packet.get("screening_input_digests") or {})
    parent_rollup_audit: list[dict[str, Any]] = []
    try:
        for parent, cancer in sorted(unsearched_parent_scopes):
            for path in _canonical_cache_paths(parent, cancer):
                if not path.exists():
                    continue
                cached = load_json(path, {})
                retained, removed_rows = [], []
                for study in cached.get("studies", []):
                    direct = _direct_exposure(study, parent)
                    if direct.casefold() in selected_norms:
                        removed_rows.append(study)
                    else:
                        retained.append(study)
                if not removed_rows:
                    continue
                removed_audit = [
                    {
                        "pmid": str(study.get("PMID") or ""),
                        "parent_exposure": parent,
                        "direct_exposure": _direct_exposure(study, parent),
                        "cancer": cancer,
                        "reason": (
                            "Replaced an inherited row from an authoritatively "
                            "rescreened child while preserving unsearched parent-direct rows."
                        ),
                    }
                    for study in removed_rows
                ]
                _replace_unsearched_parent_rows(
                    path,
                    parent,
                    cancer,
                    retained,
                    removed_audit,
                    final_packet,
                )
                parent_rollup_audit.extend(removed_audit)
        for exposure in selected_exposures:
            for cancer in cancers:
                scoped_audit = [
                    item
                    for item in removal_audit
                    if item["source_exposure"].casefold() == exposure.casefold()
                    and item["cancer"].casefold() == cancer.casefold()
                ]
                for path in _canonical_cache_paths(exposure, cancer):
                    cached = load_json(path, {}) if path.exists() else {}
                    cached.update(
                        {
                            "studies": [],
                            "exposure": exposure,
                            "cancer": cancer,
                            "outcome": "Incidence",
                            "summary_html": (
                                "<p>No studies were retained by the authoritative "
                                "revision rescreen.</p>"
                            ),
                            "headline": None,
                            "screening_stats": {
                                "total_fetched": 0,
                                "after_prefilter": 0,
                                "llm_screened_in": 0,
                                "llm_screened_out": 0,
                                "extracted": 0,
                            },
                            "plot_url": None,
                            "funnel_plot_url": None,
                            "baujat_plot_url": None,
                            "canonical_track": "chatgpt",
                            "screening_models": dict(required_models),
                            "screening_input_digests": digests,
                            "screening_protocol_version": final_packet[
                                "protocol_version"
                            ],
                            "authoritative_revision": {
                                "revision_date": revision_date,
                                "mode": "all_history_replace",
                                "zero_inclusion_cache_created": True,
                                "prior_row_dispositions": scoped_audit,
                            },
                        }
                    )
                    save_json(
                        path, json_compatible(cached), indent=4, ensure_ascii=True
                    )
        merged = apply_to_saved_results(output_dir)
    except Exception:
        for path, original in originals.items():
            if original is None:
                path.unlink(missing_ok=True)
            else:
                save_json(path, original, indent=4, ensure_ascii=True)
        raise

    packet = {
        **merged,
        "run_mode": "authoritative_revision_rebuild",
        "revision_date": revision_date,
        "transaction_rule": "prevalidate_all_old_rows_then_replace_or_rollback",
        "authoritatively_replaced_scopes": len(selected_exposures) * len(cancers),
        "prior_row_dispositions": removal_audit,
        "unsearched_parent_inherited_row_replacements": parent_rollup_audit,
    }
    save_json(
        output_dir / "revision_authoritative_rebuild.json",
        json_compatible(packet),
    )
    save_json(output_dir / "applied_changes.json", json_compatible(packet))
    return packet


def apply_screened_results(output_dir: Path) -> dict[str, Any]:
    candidates = load_json(output_dir / "candidates.json", {})
    if candidates.get("run_mode") == "included_reclassification":
        applied = apply_reclassification_results(output_dir)
    elif candidates.get("revision_aware"):
        applied = apply_revision_authoritative_results(output_dir)
    else:
        applied = apply_to_saved_results(output_dir)
    from project_fair_ui import project_packet
    source_path = output_dir / "final_screening.json"
    fair_report = project_packet(load_json(source_path, {}), CACHE_DIR,
                                 row_builder=study_row, source_path=source_path)
    save_json(output_dir / "fair_ui_projection.json", fair_report)
    if CACHE_DIR.resolve() == (REPO_ROOT / "Cached_results").resolve():
        from scripts.build_subexposure_outputs import refresh_saved_views
        refresh_saved_views()
    return applied


def _live_stage_usage(
    output_dir: Path,
    final_filename: str,
    progress_filename: str,
) -> tuple[dict[str, Any], str]:
    """Return the newest checkpoint usage, even before a stage is finalized."""
    progress = load_json(output_dir / progress_filename, {})
    if isinstance(progress.get("usage"), dict):
        return reconcile_usage_from_ledger(progress["usage"]), "progress checkpoint"
    final = load_json(output_dir / final_filename, {})
    if isinstance(final.get("usage"), dict):
        return reconcile_usage_from_ledger(final["usage"]), "final packet"
    return {}, "not run"


def _write_cost_text(path: Path, content: str) -> None:
    """Atomically replace a live cost report so readers never see half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8")
    temporary.replace(path)


def write_run_cost_report(
    output_dir: Path,
    report_dir: Path | None = None,
) -> Path:
    """Write live Luna/Sol usage and cost separately for every exposure."""
    report_dir = REPO_ROOT if report_dir is None else report_dir
    candidates = load_json(output_dir / "candidates.json", {})
    first_usage, first_source = _live_stage_usage(
        output_dir, "first_screen.json", "first_screen_progress.json"
    )
    second_usage, second_source = _live_stage_usage(
        output_dir, "second_screen.json", "second_screen_progress.json"
    )
    full_text_usage, full_text_source = _live_stage_usage(
        output_dir, "full_text_review.json", "full_text_review_progress.json"
    )
    full_text = load_json(output_dir / "full_text_review.json", {})
    usages = [
        ("First relevance screen", first_usage, first_source),
        ("Second relevance screen", second_usage, second_source),
        ("PMC full-text extraction/JBI", full_text_usage, full_text_source),
    ]

    priced_models = {
        canonical_pricing_model(usage["model"])
        for _, usage, _ in usages if usage and usage.get("model")
    }

    def family_for_model(model: str) -> str:
        normalized = str(model or "").casefold()
        if "luna" in normalized:
            return "Luna"
        if "sol" in normalized:
            return "Sol"
        raise RuntimeError(f"Unexpected screening model in cost packet: {model!r}")

    def blank_totals() -> dict[str, float | int]:
        return {
            "calls": 0,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "cost_usd": 0.0,
        }

    def add_bucket(target: dict[str, float | int], bucket: dict[str, Any]) -> None:
        for key in (
            "calls",
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
            "reasoning_tokens",
        ):
            target[key] = int(target[key]) + int(bucket.get(key) or 0)
        target["cost_usd"] = round(
            float(target["cost_usd"]) + effective_cost(bucket), 9
        )

    catalog_exposures = list(exposure_terms())
    by_exposure: dict[str, dict[str, dict[str, float | int]]] = {
        exposure: {"Luna": blank_totals(), "Sol": blank_totals()}
        for exposure in catalog_exposures
    }
    model_totals = {"Luna": blank_totals(), "Sol": blank_totals()}
    for _, usage, _ in usages:
        calls = int(usage.get("calls") or 0)
        if not calls:
            continue
        exposure_buckets = usage.get("by_exposure")
        if not isinstance(exposure_buckets, dict) or not exposure_buckets:
            raise RuntimeError(
                "Paid calls lack per-exposure accounting; use a fresh current-protocol run"
            )
        attributed_cost = sum(
            effective_cost(bucket) for bucket in exposure_buckets.values()
        )
        if abs(attributed_cost - effective_cost(usage)) > 0.000001:
            raise RuntimeError("Per-exposure costs do not reconcile to stage cost")
        family = family_for_model(str(usage.get("model") or ""))
        for exposure, bucket in exposure_buckets.items():
            if exposure not in by_exposure:
                by_exposure[exposure] = {
                    "Luna": blank_totals(),
                    "Sol": blank_totals(),
                }
                catalog_exposures.append(exposure)
            add_bucket(by_exposure[exposure][family], bucket)
            add_bucket(model_totals[family], bucket)

    run_totals = blank_totals()
    for totals in model_totals.values():
        add_bucket(
            run_totals,
            {
                **totals,
                "effective_cost_usd": totals["cost_usd"],
            },
        )
    discovery_requests = int((candidates.get("ncbi_requests") or {}).get("total") or 0)
    pmc_requests = int(full_text.get("ncbi_requests") or 0)
    lines = [
        "MetaGut article-screening API use and cost",
        "===========================================",
        f"Window: {candidates.get('publication_date_start')} through {candidates.get('publication_date_end')}",
        (f"Models: first screen {configured_screening_model('first')}; "
         f"second screen {configured_screening_model('second')}; "
         f"PMCID full text {configured_screening_model('full_text')}"),
        "Cost rule: use each call's Cornell gateway response-cost header when "
        "present; otherwise use the published model rate fallback.",
        "Attribution: every paid call contains contexts for exactly one exposure.",
        "Measurement limitation: local totals include only completed responses "
        "that returned usage and/or gateway cost headers.",
        "Timed-out, cancelled, or otherwise response-less attempts cannot be "
        "measured locally and may still appear in Cornell gateway billing.",
        "",
        "Stage summary",
        "-------------",
    ]
    for label, usage, packet_source in usages:
        if not usage:
            model = "not run"
            source = "no calls"
        else:
            model = str(usage.get("model") or "unknown")
            gateway_calls = int(usage.get("gateway_cost_calls") or 0)
            fallback_calls = int(usage.get("fallback_cost_calls") or 0)
            source = f"gateway={gateway_calls}, fallback={fallback_calls}"
        lines.append(
            f"{label} [{model}; {packet_source}]: {int(usage.get('calls') or 0)} calls; "
            f"{int(usage.get('input_tokens') or 0)} input tokens; "
            f"{int(usage.get('cached_input_tokens') or 0)} cached input tokens; "
            f"{int(usage.get('output_tokens') or 0)} output tokens; "
            f"${effective_cost(usage):.9f}; cost sources {source}"
        )
    lines.extend(
        [
            "",
            "Per exposure",
            "------------",
            "Exposure\tLuna calls\tLuna input\tLuna cached input\tLuna output\tLuna USD\t"
            "Sol calls\tSol input\tSol cached input\tSol output\tSol USD\tTotal USD",
        ]
    )
    for exposure in catalog_exposures:
        luna = by_exposure[exposure]["Luna"]
        sol = by_exposure[exposure]["Sol"]
        lines.append(
            "\t".join(
                (
                    exposure,
                    str(luna["calls"]),
                    str(luna["input_tokens"]),
                    str(luna["cached_input_tokens"]),
                    str(luna["output_tokens"]),
                    f"{float(luna['cost_usd']):.9f}",
                    str(sol["calls"]),
                    str(sol["input_tokens"]),
                    str(sol["cached_input_tokens"]),
                    str(sol["output_tokens"]),
                    f"{float(sol['cost_usd']):.9f}",
                    f"{float(luna['cost_usd']) + float(sol['cost_usd']):.9f}",
                )
            )
        )
    lines.extend(
        [
            "",
            "Model and run totals",
            "--------------------",
            *[
                f"{family}: {totals['calls']} calls; {totals['input_tokens']} input; "
                f"{totals['cached_input_tokens']} cached input; {totals['output_tokens']} output; "
                f"{totals['reasoning_tokens']} reasoning; ${float(totals['cost_usd']):.9f}"
                for family, totals in model_totals.items()
            ],
            f"Run total: {run_totals['calls']} calls; {run_totals['input_tokens']} input; "
            f"{run_totals['cached_input_tokens']} cached input; {run_totals['output_tokens']} output; "
            f"{run_totals['reasoning_tokens']} reasoning; ${float(run_totals['cost_usd']):.9f}",
            "",
            "NCBI E-utilities",
            "----------------",
            f"Discovery/metadata requests recorded: {discovery_requests}",
            f"PMC full-text requests recorded: {pmc_requests}",
            f"Total recorded NCBI requests: {discovery_requests + pmc_requests}",
            "Cost: $0.00 (NCBI does not charge a per-request fee)",
            "",
            "Fallback prices in USD per million tokens (gateway billing takes precedence)",
            *[
                f"{model}: {rates['input']:.2f} input, {rates['cached_input']:.2f} cached input, "
                f"{rates['output']:.2f} output"
                for model, rates in MODEL_PRICING_USD_PER_MILLION.items()
                if model in priced_models
            ],
            "No API keys or secret values are written to this file.",
        ]
    )
    content = "\n".join(lines) + "\n"
    path = report_dir / "cost.txt"
    destinations = (REPO_ROOT / "cost.txt", output_dir / "cost.txt", path)
    written: set[Path] = set()
    for destination in destinations:
        resolved = destination.resolve()
        if resolved in written:
            continue
        _write_cost_text(destination, content)
        written.add(resolved)

    additional_names = list(additional_exposure_catalog())
    additional_lines = [
        "MetaGut additional-exposure screening API use and cost",
        "======================================================",
        f"Window: {candidates.get('publication_date_start')} through {candidates.get('publication_date_end')}",
        (f"Models: {configured_screening_model('first')} -> "
         f"{configured_screening_model('second')} -> conditional PMCID "
         f"{configured_screening_model('full_text')}"),
        "Only exposures declared in the collision-checked data/additionalExposure.json "
        "+ data/additionalExposureV2.json union are included.",
        "",
        "Exposure\tLuna calls\tLuna input\tLuna cached input\tLuna output\tLuna USD\t"
        "Sol calls\tSol input\tSol cached input\tSol output\tSol USD\tTotal USD",
    ]
    for exposure in additional_names:
        buckets = by_exposure.get(
            exposure,
            {"Luna": blank_totals(), "Sol": blank_totals()},
        )
        luna, sol = buckets["Luna"], buckets["Sol"]
        additional_lines.append(
            "\t".join(
                (
                    exposure,
                    str(luna["calls"]),
                    str(luna["input_tokens"]),
                    str(luna["cached_input_tokens"]),
                    str(luna["output_tokens"]),
                    f"{float(luna['cost_usd']):.9f}",
                    str(sol["calls"]),
                    str(sol["input_tokens"]),
                    str(sol["cached_input_tokens"]),
                    str(sol["output_tokens"]),
                    f"{float(sol['cost_usd']):.9f}",
                    f"{float(luna['cost_usd']) + float(sol['cost_usd']):.9f}",
                )
            )
        )
    additional_content = "\n".join(additional_lines) + "\n"
    additional_destinations = (
        ADDITIONAL_EXPOSURE_COST_FILE,
        output_dir / "additionalExposureCost.txt",
        report_dir / "additionalExposureCost.txt",
    )
    written_additional: set[Path] = set()
    for destination in additional_destinations:
        resolved = destination.resolve()
        if resolved in written_additional:
            continue
        _write_cost_text(destination, additional_content)
        written_additional.add(resolved)
    return path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument("--previous-month", action="store_true")
    parser.add_argument(
        "--all-history",
        action="store_true",
        help="search without a lower publication-date bound through END_DATE (or today)",
    )
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument(
        "--catalog",
        choices=("current", "additional", "combined"),
        default="current",
        help=(
            "choose current, the collision-checked additionalExposure.json + "
            "additionalExposureV2.json union, or all catalogs"
        ),
    )
    parser.add_argument(
        "--revision-aware",
        action="store_true",
        help=(
            "search only modified current exposures named by the revision manifest "
            "plus every V1/V2 additional-exposure entry"
        ),
    )
    parser.add_argument(
        "--revision-reclassification",
        action="store_true",
        help=(
            "screen only already-included narrowed-source PMIDs against "
            "declared targets, with zero PubMed ESearch"
        ),
    )
    parser.add_argument(
        "--revision-manifest",
        type=Path,
        default=EXPOSURE_REVISION_FILE,
    )
    parser.add_argument(
        "--exposure",
        dest="exposures",
        action="append",
        help=(
            "limit discovery to one canonical exposure; repeat for multiple "
            "exposures (matching is case-insensitive)"
        ),
    )
    parser.add_argument(
        "--rollup-vitamin-k",
        action="store_true",
        help=(
            "deprecated compatibility flag; subtype hierarchy is now applied only "
            "after direct screening and never creates parent model contexts"
        ),
    )
    parser.add_argument(
        "--stage",
        choices=(
            "discover", "refresh-metadata", "first-screen",
            "prepare-second-screen", "second-screen",
            "report", "full-text", "finalize", "apply", "cost-report",
            "reclassification-review", "all",
        ),
        default="discover",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help=(
            "override the stage batch size; defaults to 10 for Luna first-screen "
            "and 8 for Sol second-screen"
        ),
    )
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--report-dir", type=Path, default=REPO_ROOT)
    parser.add_argument(
        "--monthly-report-subdir",
        action="store_true",
        help="write human-readable reports under REPORT_DIR/YYYY-MM-DD_YYYY-MM-DD",
    )
    args = parser.parse_args()
    if args.stage == "reclassification-review":
        if args.output_dir is None:
            args.output_dir = DATA_DIR / "exposure_reclassification_review"
        return args
    if args.revision_reclassification:
        conflicts = (
            args.start_date
            or args.end_date
            or args.previous_month
            or args.all_history
            or args.revision_aware
            or args.exposures
            or args.catalog != "current"
            or args.rollup_vitamin_k
        )
        if conflicts:
            parser.error(
                "--revision-reclassification cannot be combined with date, "
                "catalog, exposure, hierarchy, or --revision-aware options"
            )
        revision_date = str(
            revision_manifest(args.revision_manifest).get(
                "revision_date"
            )
            or ""
        )
        try:
            date.fromisoformat(revision_date)
        except ValueError:
            parser.error(
                "revision manifest requires an ISO revision_date"
            )
        args.start_date = None
        args.end_date = revision_date
    if args.previous_month and args.all_history:
        parser.error("--previous-month and --all-history are mutually exclusive")
    if args.previous_month:
        args.start_date, args.end_date = previous_month()
    if args.all_history:
        args.start_date = None
        args.end_date = args.end_date or date.today().isoformat()
    if args.revision_aware and not args.all_history:
        parser.error(
            "--revision-aware requires --all-history; partial-date "
            "revision discovery is forbidden"
        )
    if (
        not args.revision_reclassification
        and (
            not args.end_date
            or (args.start_date is None and not args.all_history)
        )
    ):
        parser.error("provide --start-date and --end-date, or use --previous-month")
    if args.batch_size is not None and args.batch_size < 1:
        parser.error("--batch-size must be at least 1")
    if args.output_dir is None:
        subdir = (
            f"included_reclassification_{args.end_date}"
            if args.revision_reclassification
            else (
                f"all_history_through_{args.end_date}"
                if args.all_history
                else f"{args.start_date}_{args.end_date}"
            )
        )
        args.output_dir = DATA_DIR / "monthly_updates" / subdir
    if args.monthly_report_subdir:
        subdir = (
            f"included_reclassification_{args.end_date}"
            if args.revision_reclassification
            else (
                f"all_history_through_{args.end_date}"
                if args.all_history
                else f"{args.start_date}_{args.end_date}"
            )
        )
        args.report_dir = args.report_dir / subdir
    return args


def main() -> int:
    args = parse_args()
    first_batch_size = args.batch_size or FIRST_SCREEN_DEFAULT_BATCH_SIZE
    second_batch_size = args.batch_size or SECOND_SCREEN_DEFAULT_BATCH_SIZE
    if args.stage == "all":
        if args.revision_reclassification:
            discover_reclassification(
                args.output_dir, force=args.force
            )
        else:
            discover(
                args.start_date,
                args.end_date,
                args.output_dir,
                requested_exposures=args.exposures,
                rollup_vitamin_k=args.rollup_vitamin_k,
                catalog=args.catalog,
                revision_aware=args.revision_aware,
                revision_file=args.revision_manifest,
            )
        first_screen(args.output_dir, batch_size=first_batch_size, force=args.force)
        second_screen(args.output_dir, batch_size=second_batch_size, force=args.force)
        # Preserve the requested pre-retrieval report before any full-text or
        # saved-result work changes the evidence state.
        write_reports(args.output_dir, args.report_dir)
        full_text_review(args.output_dir, force=args.force)
        finalize_evidence(args.output_dir, args.report_dir)
        apply_screened_results(args.output_dir)
        write_run_cost_report(args.output_dir, args.report_dir)
    elif args.stage == "discover":
        if args.revision_reclassification:
            discover_reclassification(
                args.output_dir, force=args.force
            )
        else:
            discover(
                args.start_date,
                args.end_date,
                args.output_dir,
                requested_exposures=args.exposures,
                rollup_vitamin_k=args.rollup_vitamin_k,
                catalog=args.catalog,
                revision_aware=args.revision_aware,
                revision_file=args.revision_manifest,
            )
    elif args.stage == "refresh-metadata":
        refresh_candidate_metadata(args.output_dir)
    elif args.stage == "first-screen":
        first_screen(args.output_dir, batch_size=first_batch_size, force=args.force)
    elif args.stage == "prepare-second-screen":
        prepare_second_screen_responses_migration(args.output_dir)
    elif args.stage == "second-screen":
        second_screen(args.output_dir, batch_size=second_batch_size, force=args.force)
    elif args.stage == "report":
        write_reports(args.output_dir, args.report_dir)
    elif args.stage == "full-text":
        full_text_review(args.output_dir, force=args.force)
    elif args.stage == "finalize":
        finalize_evidence(args.output_dir, args.report_dir)
    elif args.stage == "apply":
        apply_screened_results(args.output_dir)
    elif args.stage == "cost-report":
        write_run_cost_report(args.output_dir, args.report_dir)
    elif args.stage == "reclassification-review":
        reclassification_review.prepare_review(
            repo_root=REPO_ROOT,
            cache_dir=CACHE_DIR,
            manifest_path=args.revision_manifest,
            output_path=args.output_dir / "included_reclassification_review.json",
            expected_protocol=SCREENING_PROTOCOL_VERSION,
            expected_models={
                stage: configured_screening_model(stage)
                for stage in SCREENING_MODEL_CONFIG
            },
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"Monthly evidence update failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        raise
