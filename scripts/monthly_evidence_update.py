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
import sys
import threading
import time
import xml.etree.ElementTree as ET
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

from digestive_cancer_config import (
    digestive_cancer_fetch_manifest,
    digestive_cancer_queries,
)
from scripts.screening_usage import (
    add_usage,
    effective_cost,
    empty_usage,
    reconcile_usage_from_ledger,
    snapshot_usage,
)

DATA_DIR = REPO_ROOT / "data"
CACHE_DIR = REPO_ROOT / "Cached_results"
EXPOSURES_FILE = REPO_ROOT / "static" / "exposures.json"
SYNONYMS_FILE = DATA_DIR / "synonyms_cache.json"

CANCER_QUERIES = digestive_cancer_queries()
CANCER_SCOPE_SUMMARY = "; ".join(CANCER_QUERIES)

SCREENING_PROTOCOL_VERSION = 5
POOLABLE_JBI_GRADES = frozenset({"Moderate", "Good"})
POOLABLE_RATIO_EFFECT_TYPES = frozenset({"OR", "RR", "IRR", "HR"})
SCREENING_MODEL_CONFIG = {
    "first": ("MONTHLY_FIRST_SCREEN_MODEL", "gpt-5.6-luna"),
    "second": ("MONTHLY_SECOND_SCREEN_MODEL", "gpt-5.6-sol"),
    "full_text": ("MONTHLY_FULL_TEXT_MODEL", "gpt-5.6-luna"),
}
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
ESEARCH_PROTOCOL_VERSION = 4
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
    "total_n",
    "cases",
    "comparison_type",
    "design",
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
            self._minimum_interval = (
                NCBI_KEYED_MIN_INTERVAL_SECONDS
                if keyed
                else NCBI_PUBLIC_MIN_INTERVAL_SECONDS
            )

    def wait(self) -> float:
        """Wait for and reserve the next globally rate-limited request start."""
        with self._lock:
            now = self._clock()
            if self._last_request_started is not None:
                target = self._last_request_started + self._minimum_interval
                delay = target - now
                while delay > 0:
                    self._sleeper(delay)
                    now = self._clock()
                    delay = target - now
            self._last_request_started = now
            return now


NCBI_RATE_LIMITER = NcbiRateLimiter()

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
count. Mark missing fields and request full text. A null association is relevant.
Mixed animal-human work is eligible when human results are separable. Multiple
cancers are eligible only when the requested primary site/subtype is separable.

For each INCLUDE context, extract only explicitly supported abstract data:
effect_size, effect_type (RR/IRR/OR/HR), ci_lower, ci_upper, p_value, total_n, cases,
comparison_type, design, timing, continent, exposure_measurement_type
(dietary_intake/human_biospecimen/unclear), needs_inversion, and concise supporting
text. Use null when absent. abstract_sufficient_for_meta is true only when a
usable target-context effect estimate and uncertainty (normally both CI bounds)
are available with enough comparison/design information to pool responsibly.

Perform preliminary JBI appraisal using the appropriate current checklist:
cohort q1-q11, case_control q1-q10, cross_sectional q1-q8, or rct q1-q13. Answers
must be Yes, No, Unclear, or NA. Score Yes/(total-NA)*100. Good >80%; Moderate
51-80%; Fair <51%. Do not infer unreported methods as Yes.

needs_full_text must be true for an INCLUDE context when any important field
(effect estimate/type, confidence interval, total sample size, case count,
comparison, or design) is missing, the preliminary JBI grade is Fair, or the
abstract is otherwise insufficient for responsible pooling. PMCID availability
does not change eligibility; it only determines whether full text can be fetched.

Return exactly:
{"results":[{
 "context_id":"...","eligibility":"INCLUDE or EXCLUDE",
 "exclusion_code":"one approved code or null","reason":"one sentence",
 "is_mendelian_randomization":false,"abstract_sufficient_for_meta":false,
 "missing_quantitative_fields":["..."],"needs_full_text":false,
 "extraction":{"effect_size":null,"effect_type":null,"ci_lower":null,
 "ci_upper":null,"p_value":null,"total_n":null,"cases":null,
 "comparison_type":null,"design":null,"timing":null,"continent":null,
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
protocol. Prefer the most fully adjusted target-context estimate. Standardize to
higher versus lower exposure and flag needs_inversion when the published contrast
is lower versus higher. Never invent values.

Extract: effect_size, effect_type (RR/IRR/OR/HR), ci_lower, ci_upper, p_value, total_n,
cases, comparison_type, design, timing, continent, exposure_measurement_type,
needs_inversion, and concise supporting_text. Reperform JBI using cohort q1-q11,
case_control q1-q10, cross_sectional q1-q8, or rct q1-q13, with Yes/No/Unclear/NA.
Unreported information is Unclear, not Yes.

Return exactly:
{"results":[{"context_id":"...","status":"INCLUDE_META, ELIGIBLE_NOT_POOLABLE, or EXCLUDE","exclusion_code":null,"reason":"one sentence","extraction":{"effect_size":null,"effect_type":null,"ci_lower":null,"ci_upper":null,"p_value":null,"total_n":null,"cases":null,"comparison_type":null,"design":null,"timing":null,"continent":null,"exposure_measurement_type":"unclear","needs_inversion":false,"supporting_text":""},"jbi":{"checklist_type":"cohort/case_control/cross_sectional/rct","answers":{"q1":"Unclear"}}}]}
Return one result for every context_id and do not add prose.
"""


def configured_screening_model(
    stage: str, environ: Mapping[str, str] | None = None
) -> str:
    """Return the configured model for one protocol stage."""
    if stage not in SCREENING_MODEL_CONFIG:
        raise ValueError(f"Unknown screening stage: {stage}")
    env_name, default_model = SCREENING_MODEL_CONFIG[stage]
    environment = os.environ if environ is None else environ
    return str(environment.get(env_name) or default_model)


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
    return bool(
        packet
        and packet.get("protocol_version") == SCREENING_PROTOCOL_VERSION
        and isinstance(usage, dict)
        and usage.get("model") == configured_screening_model(stage)
        and isinstance(usage.get("by_exposure"), dict)
    )


def important_missing_fields(extraction: Any) -> list[str]:
    """Return critical fields that require an accessible full-text fallback."""
    values = extraction if isinstance(extraction, dict) else {}
    return [
        field
        for field in IMPORTANT_FULL_TEXT_FIELDS
        if values.get(field) is None or values.get(field) == ""
    ]


def requires_full_text(
    eligibility: str,
    extraction: Any,
    jbi: Any,
    abstract_sufficient_for_meta: bool,
) -> bool:
    """Apply the protocol's deterministic full-text trigger."""
    if eligibility != "INCLUDE":
        return False
    grade = str((jbi or {}).get("grade") or "") if isinstance(jbi, dict) else ""
    return bool(
        important_missing_fields(extraction)
        or grade == "Fair"
        or not abstract_sufficient_for_meta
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
    last_error: Exception | None = None
    for attempt in range(1, 3):
        started = time.monotonic()
        print(
            f"Gateway {stage} start: exposure={exposure!r}; model={model}; "
            f"attempt={attempt}/2; prompt_chars={len(prompt):,}",
            flush=True,
        )
        try:
            raw_response = client.chat.completions.with_raw_response.create(
                model=model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
                max_completion_tokens=int(profile["max_completion_tokens"]),
            )
            response = raw_response.parse()
            add_usage(
                usage,
                response,
                raw_response.headers,
                exposure=exposure,
            )
            payload = json_from_model_text(response.choices[0].message.content)
            print(
                f"Gateway {stage} complete: exposure={exposure!r}; model={model}; "
                f"attempt={attempt}/2; elapsed={time.monotonic() - started:.1f}s",
                flush=True,
            )
            return payload
        except Exception as exc:  # pragma: no cover - API retry path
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


def configure_entrez() -> str:
    # A locally edited mykey.env should take precedence over stale variables in
    # a long-lived shell. GitHub Actions has no mykey.env, so repository secrets
    # remain authoritative there.
    load_runtime_environment()
    Entrez.email = os.getenv("NCBI_EMAIL") or os.getenv("PUBMED_EMAIL")
    Entrez.api_key = os.getenv("NCBI_API_KEY") or os.getenv("PUBMED_API_KEY")
    # Biopython otherwise retries inside _open without reacquiring our shared
    # limiter. Keep retries in the explicit loops below so every HTTP attempt is
    # globally spaced and counted.
    Entrez.max_tries = 1
    strict_key = os.getenv("MONTHLY_REQUIRE_VALID_NCBI_KEY", "false").lower() == "true"
    if not Entrez.email:
        raise RuntimeError("NCBI_EMAIL (or PUBMED_EMAIL) is not configured")
    if not Entrez.api_key:
        NCBI_RATE_LIMITER.configure(keyed=False)
        if strict_key:
            raise RuntimeError("NCBI_API_KEY is missing; strict monthly validation is enabled")
        return "not_configured"

    NCBI_RATE_LIMITER.configure(keyed=True)

    # NCBI returns HTTP 400 for an invalid/expired API key. Detect that once and
    # continue through the public rate-limited endpoint so evidence discovery is
    # not lost; the status is persisted for alerting and audit purposes.
    try:
        NCBI_RATE_LIMITER.wait()
        with Entrez.esearch(db="pubmed", term="colorectal cancer", retmax=0) as handle:
            Entrez.read(handle)
        return "working"
    except Exception as exc:
        if "400" not in str(exc):
            raise RuntimeError(f"NCBI API-key validation failed: {exc}") from exc
        if strict_key:
            raise RuntimeError(
                "NCBI_API_KEY was rejected with HTTP 400 (expired or invalid); "
                "strict monthly validation is enabled"
            ) from exc
        print(
            "WARNING: NCBI_API_KEY was rejected (HTTP 400; likely expired or invalid). "
            "Continuing through NCBI's public rate-limited endpoint.",
            flush=True,
        )
        Entrez.api_key = None
        NCBI_RATE_LIMITER.configure(keyed=False)
        return "rejected_http_400"


def saved_pmids() -> set[str]:
    values: set[str] = set()
    for filename in glob.glob(str(CACHE_DIR / "**" / "*.json"), recursive=True):
        cached = load_json(Path(filename), {})
        if not isinstance(cached, dict):
            continue
        for study in cached.get("studies", []):
            pmid = str(study.get("PMID") or "").strip()
            if pmid and pmid.lower() not in {"none", "nan"}:
                values.add(pmid)
    return values


def clean_search_term(term: str) -> str:
    return re.sub(r"\s+", " ", str(term or "")).strip().strip('"')


def exposure_terms() -> dict[str, list[str]]:
    exposures = load_json(EXPOSURES_FILE, [])
    synonyms = load_json(SYNONYMS_FILE, {})
    synonyms_by_name = {str(name).casefold(): entry for name, entry in synonyms.items()}
    result: dict[str, list[str]] = {}
    for exposure in exposures:
        cache_entry = synonyms_by_name.get(str(exposure).casefold(), {})
        core = cache_entry.get("core", "") if isinstance(cache_entry, dict) else str(cache_entry)
        terms = [str(exposure)] + [part for part in core.split(",") if part.strip()]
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


def exposure_excluded_terms() -> dict[str, list[str]]:
    """Return explicitly disallowed lookalikes for each canonical exposure."""
    exposures = load_json(EXPOSURES_FILE, [])
    synonyms = load_json(SYNONYMS_FILE, {})
    synonyms_by_name = {str(name).casefold(): entry for name, entry in synonyms.items()}
    result: dict[str, list[str]] = {}
    for exposure in exposures:
        cache_entry = synonyms_by_name.get(str(exposure).casefold(), {})
        excluded = cache_entry.get("excluded", "") if isinstance(cache_entry, dict) else ""
        result[str(exposure)] = [
            clean_search_term(part)
            for part in excluded.split(",")
            if clean_search_term(part)
        ]
    return result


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
        try:
            NCBI_RATE_LIMITER.wait()
            request_count += 1
            with Entrez.esearch(
                db="pubmed",
                term=query,
                retstart=retstart,
                retmax=retmax,
                datetype="pdat",
                mindate=start_date.strftime("%Y/%m/%d"),
                maxdate=end_date.strftime("%Y/%m/%d"),
            ) as handle:
                record = Entrez.read(handle)
            if not isinstance(record, dict):
                raise ValueError("NCBI ESearch returned a non-object payload")
            return record, request_count
        except Exception as exc:  # pragma: no cover - network retry path
            last_error = exc
            if "400" in str(exc):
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
    if start_date.year < FIXED_SEARCH_PERIOD_ANCHOR_YEAR:
        raise ValueError(
            "PubMed fixed-period search begins in "
            f"{FIXED_SEARCH_PERIOD_ANCHOR_YEAR}; earlier dates are unsupported"
        )
    decade_start_year = FIXED_SEARCH_PERIOD_ANCHOR_YEAR + (
        (start_date.year - FIXED_SEARCH_PERIOD_ANCHOR_YEAR)
        // FIXED_SEARCH_PERIOD_YEARS
    ) * FIXED_SEARCH_PERIOD_YEARS
    periods: list[tuple[date, date]] = []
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
            "period_label": f"{period_start.year}-{period_end.year}",
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
        }
        for period_start, period_end in periods
    ]


def entrez_search(
    query: str, start_date: str, end_date: str
) -> tuple[list[str], int, dict[str, Any]]:
    """Search every fixed period and return IDs, requests, and period audit."""
    start = date.fromisoformat(start_date)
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
            "period_label": f"{period_start.year}-{period_end.year}",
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
        "title": scalar_text(document.get("ArticleTitle")),
        "abstract": abstract,
        "mesh": [],
        "publication_types": [scalar_text(value) for value in document.get("PublicationType", [])],
        "authors": authors,
        "journal": scalar_text(book.get("BookTitle")),
        "pubmed_url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else "",
    }


def date_overlaps_window(value: str, start_date: str, end_date: str) -> bool:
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
    return last >= date.fromisoformat(start_date) and first <= date.fromisoformat(end_date)


def select_in_window_publication_date(record: dict[str, Any], start_date: str, end_date: str) -> str | None:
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
    for attempt in range(4):
        try:
            NCBI_RATE_LIMITER.wait()
            request_count += 1
            with Entrez.efetch(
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
            if attempt < 3:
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
    start_date: str,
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
    start_date: str,
    end_date: str,
    output_dir: Path,
    requested_exposures: list[str] | None = None,
) -> dict[str, Any]:
    protocol_artifacts = write_protocol_artifacts(output_dir)
    fixed_periods = fixed_pubmed_search_periods(
        date.fromisoformat(start_date), date.fromisoformat(end_date)
    )
    fixed_period_manifest = pubmed_search_period_manifest(fixed_periods)
    period_artifact_path = output_dir / "pubmed_search_periods.json"
    save_json(
        period_artifact_path,
        {
            "schema_version": 1,
            "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
            "requested_start_date": start_date,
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
    all_terms_by_exposure = exposure_terms()
    terms_by_exposure = filter_exposure_terms(
        all_terms_by_exposure, requested_exposures
    )
    exclusions_by_exposure = exposure_excluded_terms()
    total_contexts = len(terms_by_exposure) * len(CANCER_QUERIES)
    started = time.time()

    search_jobs = [
        (
            exposure,
            cancer,
            build_query(terms, cancer_query, exclusions_by_exposure.get(exposure)),
        )
        for exposure, terms in terms_by_exposure.items()
        for cancer, cancer_query in CANCER_QUERIES.items()
    ]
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
    known_pmids = saved_pmids()
    contexts_by_pmid: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for value in completed_queries.values():
        exposure = str(value.get("exposure") or "")
        cancer = str(value.get("cancer") or "")
        if not exposure or not cancer:
            continue
        for pmid in value.get("pmids", []):
            pmid_text = str(pmid)
            if pmid_text not in known_pmids:
                contexts_by_pmid[pmid_text].add((exposure, cancer))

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
            "cancer_types": list(CANCER_QUERIES),
            "fixed_search_periods": fixed_period_manifest,
            "query_fingerprint": query_fingerprint,
            "completed_queries": completed_queries,
        }
        if metadata_fetch_progress is not None:
            packet["metadata_fetch"] = metadata_fetch_progress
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
                if pmid not in known_pmids:
                    contexts_by_pmid[pmid].add((exposure, cancer))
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
    fetch_requests = int(fetch_stats["requests_total"])
    candidate_records = []
    out_of_window = []
    for pmid in pmids:
        record = articles.get(pmid, {"pmid": pmid})
        record["candidate_contexts"] = [
            {"exposure": exposure, "cancer": cancer, "outcome": "Incidence"}
            for exposure, cancer in sorted(contexts_by_pmid[pmid])
        ]
        selected_date = select_in_window_publication_date(record, start_date, end_date)
        if selected_date is None:
            out_of_window.append(record)
            continue
        record["published_date"] = selected_date
        candidate_records.append(record)

    packet = {
        "schema_version": 1,
        "created_at": datetime.now().astimezone().isoformat(),
        "publication_date_start": start_date,
        "publication_date_end": end_date,
        "listed_exposures": len(terms_by_exposure),
        "exposures": list(terms_by_exposure),
        "cancer_types": list(CANCER_QUERIES),
        "esearch_protocol_version": ESEARCH_PROTOCOL_VERSION,
        "fixed_search_periods": fixed_period_manifest,
        "fixed_period_executions_expected": fixed_period_executions,
        "esearch_match_totals": esearch_match_totals,
        "cross_period_duplicates": cross_period_duplicate_summary,
        "protocol_artifacts": protocol_artifacts,
        "saved_pmids_omitted": len(known_pmids),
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


def refresh_candidate_metadata(output_dir: Path) -> dict[str, Any]:
    """Refresh cached PubMed metadata without repeating discovery or LLM calls."""
    configure_entrez()
    path = output_dir / "candidates.json"
    packet = load_json(path, {})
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
) -> dict[str, Any]:
    """Append one auditable failed-job event and return the current packet."""
    packet = load_json(path, {})
    if (
        packet.get("schema_version") != 1
        or packet.get("protocol_version") != SCREENING_PROTOCOL_VERSION
        or packet.get("stage") != stage
    ):
        packet = {
            "schema_version": 1,
            "protocol_version": SCREENING_PROTOCOL_VERSION,
            "stage": stage,
            "failures": [],
        }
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
) -> dict[str, Any]:
    """Mark prior failure events resolved once all affected contexts are saved."""
    packet = load_json(path, {})
    if packet.get("stage") != stage or not isinstance(packet.get("failures"), list):
        return {
            "schema_version": 1,
            "protocol_version": SCREENING_PROTOCOL_VERSION,
            "stage": stage,
            "failures": [],
            "unresolved_count": 0,
        }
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
    articles = candidates.get("articles", [])
    if not articles:
        packet = {
            "schema_version": 1,
            "protocol_version": SCREENING_PROTOCOL_VERSION,
            "created_at": datetime.now().astimezone().isoformat(),
            "source_candidates": 0,
            "source_contexts": 0,
            "pass": 0,
            "fail": 0,
            "usage": empty_usage(model_name),
            "results": [],
        }
        save_json(output_path, packet)
        write_run_cost_report(output_dir)
        print("No unsaved PubMed candidates were found; first screen is empty.")
        return packet

    expected_context_ids = {
        context_id(str(article.get("pmid") or ""), item["exposure"], item["cancer"])
        for article in articles for item in article.get("candidate_contexts", [])
    }
    existing_packet = {} if force else load_json(output_path, {})
    if not screen_packet_is_reusable(existing_packet, "first"):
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
    if not screen_packet_is_reusable(progress_packet, "first"):
        progress_packet = {}
    usage = reconcile_usage_from_ledger(
        progress_packet.get("usage")
        or existing_packet.get("usage")
        or empty_usage(model_name)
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
                    "decision": "FAIL",
                    "exclusion_code": "S1-NO-ABSTRACT",
                    "reason": (
                        "PubMed supplied no abstract, so this context was stopped "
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
        prompt = FIRST_SCREEN_INSTRUCTIONS + "\n\nARTICLES:\n" + json.dumps(
            compact_articles, ensure_ascii=False, separators=(",", ":")
        )
        returned: dict[str, dict[str, Any]] = {}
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
            attempt_returned = {}
            for item in payload.get("results", []):
                cid = str(item.get("context_id") or "")
                if cid in expected:
                    decision = str(item.get("decision") or "PASS").strip().upper()
                    exclusion_code = str(item.get("exclusion_code") or "").strip().upper()
                    reason = re.sub(r"\s+", " ", str(item.get("reason") or "")).strip()
                    if deterministic_review[cid]:
                        decision = "FAIL"
                        exclusion_code = "S1-REVIEW"
                        reason = "The title identifies this article as a review or meta-analysis rather than an original study."
                    elif decision == "FAIL" and exclusion_code not in FIRST_SCREEN_EXCLUSION_CODES:
                        exclusion_code = "S1-NOT-DIRECT"
                    attempt_returned[cid] = {
                        **expected[cid],
                        "decision": "FAIL" if decision == "FAIL" else "PASS",
                        "exclusion_code": exclusion_code if decision == "FAIL" else None,
                        "reason": reason,
                    }
            returned.update(attempt_returned)
            missing = set(expected) - set(returned)
            if not missing:
                return list(returned.values())
        raise ScreeningBatchError(
            f"First-screen batch {batch_number} omitted {len(missing)} of {len(expected)} contexts",
            missing,
            returned.values(),
        )

    results_by_context: dict[str, dict[str, Any]] = dict(progress)
    results_by_context.update(no_abstract_results)

    def checkpoint_first_screen() -> dict[str, Any]:
        failure_audit = resolve_screening_failures(
            failure_path, "first", results_by_context
        )
        save_json(
            progress_path,
            {
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "updated_at": datetime.now().astimezone().isoformat(),
                "usage": snapshot_usage(usage),
                "results_by_context": results_by_context,
                "failure_log": failure_path.name,
                "unresolved_failures": failure_audit.get("unresolved_count", 0),
            },
        )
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
        save_json(
            progress_path,
            {
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "updated_at": datetime.now().astimezone().isoformat(),
                "usage": snapshot_usage(usage),
                "results_by_context": results_by_context,
                "failure_log": failure_path.name,
                "unresolved_failures": failure_audit.get("unresolved_count", 0),
            },
        )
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
    denominator = total - sum(answer == "NA" for answer in answers.values())
    score = round(100 * sum(answer == "Yes" for answer in answers.values()) / denominator, 1) if denominator else 0.0
    grade = "Good" if score > 80 else "Moderate" if score >= 51 else "Fair"
    return {
        "checklist_type": checklist_type,
        "answers": answers,
        "score_percent": score,
        "grade": grade,
    }


def has_poolable_effect_and_uncertainty(extraction: Any) -> bool:
    """Return whether a finite ratio estimate has coherent 95% uncertainty."""
    values = extraction if isinstance(extraction, dict) else {}
    effect_type = values.get("effect_type")
    if not isinstance(effect_type, str):
        return False
    if effect_type.strip().upper() not in POOLABLE_RATIO_EFFECT_TYPES:
        return False
    numeric_values = []
    for field in ("effect_size", "ci_lower", "ci_upper"):
        value = values.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        number = float(value)
        if not math.isfinite(number) or number <= 0:
            return False
        numeric_values.append(number)
    effect, lower, upper = numeric_values
    return lower < upper and lower <= effect <= upper


def is_poolable(extraction: Any, jbi: Any) -> bool:
    """Apply the deterministic Moderate-or-Good poolability policy."""
    grade = (jbi or {}).get("grade") if isinstance(jbi, dict) else None
    return grade in POOLABLE_JBI_GRADES and has_poolable_effect_and_uncertainty(
        extraction
    )


def second_screen(output_dir: Path, batch_size: int = 8, force: bool = False) -> dict[str, Any]:
    output_path = output_dir / "second_screen.json"
    progress_path = output_dir / "second_screen_progress.json"
    failure_path = output_dir / "second_screen_errors.json"
    load_runtime_environment()
    model_name = configured_screening_model("second")
    candidates = load_json(output_dir / "candidates.json", {})
    first_packet = load_json(output_dir / "first_screen.json", {})
    passing = {
        item["context_id"]: item
        for item in first_packet.get("results", [])
        if item.get("decision") == "PASS"
    }
    if not passing:
        packet = {
            "schema_version": 1,
            "protocol_version": SCREENING_PROTOCOL_VERSION,
            "created_at": datetime.now().astimezone().isoformat(),
            "source_first_screen_pass": 0,
            "include": 0,
            "exclude": 0,
            "needs_full_text": 0,
            "pmcid_full_text_candidates": 0,
            "usage": empty_usage(model_name),
            "results": [],
        }
        save_json(output_path, packet)
        write_run_cost_report(output_dir)
        print("No contexts passed the first screen; second screen is empty.")
        return packet

    expected_context_ids = set(passing)
    existing_packet = {} if force else load_json(output_path, {})
    if not screen_packet_is_reusable(existing_packet, "second"):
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
    if not screen_packet_is_reusable(progress_packet, "second"):
        progress_packet = {}
    usage = reconcile_usage_from_ledger(
        progress_packet.get("usage")
        or existing_packet.get("usage")
        or empty_usage(model)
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
                    "first_screen_reason": context.get("reason") or "",
                }
                compact_contexts.append(
                    {
                        "context_id": cid,
                        "exposure": context["exposure"],
                        "cancer": context["cancer"],
                        "outcome": "Incidence",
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
        prompt = SECOND_SCREEN_INSTRUCTIONS + "\n\nARTICLES:\n" + json.dumps(
            compact_articles, ensure_ascii=False, separators=(",", ":")
        )
        missing: set[str] = set(expected)
        returned: dict[str, dict[str, Any]] = {}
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
            attempt_returned = {}
            for item in payload.get("results", []):
                cid = str(item.get("context_id") or "")
                if cid not in expected:
                    continue
                eligibility = str(item.get("eligibility") or "").strip().upper()
                exclusion_code = str(item.get("exclusion_code") or "").strip().upper() or None
                model_mr = bool(item.get("is_mendelian_randomization"))
                is_mr = deterministic_mr[cid] or model_mr
                if is_mr or deterministic_genetic_focus[cid]:
                    eligibility = "EXCLUDE"
                    exclusion_code = "S2-GENETIC-FOCUS"
                elif deterministic_benign_only[cid]:
                    eligibility = "EXCLUDE"
                    exclusion_code = "S2-BENIGN-ONLY"
                if eligibility not in {"INCLUDE", "EXCLUDE"}:
                    continue
                if eligibility == "EXCLUDE" and exclusion_code not in EXCLUSION_CODES:
                    continue
                extraction = item.get("extraction") if eligibility == "INCLUDE" else None
                jbi = normalise_jbi(item.get("jbi")) if eligibility == "INCLUDE" else None
                abstract_sufficient = bool(item.get("abstract_sufficient_for_meta")) if eligibility == "INCLUDE" else False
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
                missing_fields = list(item.get("missing_quantitative_fields") or [])
                if eligibility == "INCLUDE":
                    for field in important_missing_fields(extraction):
                        if field not in missing_fields:
                            missing_fields.append(field)
                attempt_returned[cid] = {
                    **expected[cid],
                    "eligibility": eligibility,
                    "exclusion_code": exclusion_code if eligibility == "EXCLUDE" else None,
                    "reason": reason,
                    "is_mendelian_randomization": is_mr,
                    "abstract_sufficient_for_meta": abstract_sufficient,
                    "missing_quantitative_fields": missing_fields,
                    "needs_full_text": requires_full_text(
                        eligibility,
                        extraction,
                        jbi,
                        abstract_sufficient,
                    ),
                    "extraction": extraction,
                    "jbi": jbi,
                }
            returned.update(attempt_returned)
            missing = set(expected) - set(returned)
            if not missing:
                return list(returned.values())
        raise ScreeningBatchError(
            f"Second-screen batch {batch_number} omitted/invalidated {len(missing)} of {len(expected)} contexts",
            missing,
            returned.values(),
        )

    results_by_context: dict[str, dict[str, Any]] = dict(progress)

    def checkpoint_second_screen() -> dict[str, Any]:
        failure_audit = resolve_screening_failures(
            failure_path, "second", results_by_context
        )
        save_json(
            progress_path,
            {
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "updated_at": datetime.now().astimezone().isoformat(),
                "usage": snapshot_usage(usage),
                "results_by_context": results_by_context,
                "failure_log": failure_path.name,
                "unresolved_failures": failure_audit.get("unresolved_count", 0),
            },
        )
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
            failure_path, "second", job, error, deferred_pass
        )
        save_json(
            progress_path,
            {
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "updated_at": datetime.now().astimezone().isoformat(),
                "usage": snapshot_usage(usage),
                "results_by_context": results_by_context,
                "failure_log": failure_path.name,
                "unresolved_failures": failure_audit.get("unresolved_count", 0),
            },
        )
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
        f"Previously saved unique PMIDs omitted globally: {candidates.get('saved_pmids_omitted')}",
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


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def jats_to_text(xml_bytes: bytes) -> str:
    root = ET.fromstring(xml_bytes)
    blocks = []
    allowed = {"article-title", "title", "p", "th", "td", "caption"}
    for element in root.iter():
        if local_name(element.tag) not in allowed:
            continue
        value = one_line(" ".join(element.itertext()))
        if value and (not blocks or value != blocks[-1]):
            blocks.append(value)
    return "\n".join(blocks)


def fetch_pmc_full_text(pmcid: str) -> bytes:
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            NCBI_RATE_LIMITER.wait()
            with Entrez.efetch(db="pmc", id=pmcid, retmode="xml") as handle:
                return handle.read()
        except Exception as exc:  # pragma: no cover - network retry path
            last_error = exc
            time.sleep(2 ** attempt)
    raise RuntimeError(f"PMC EFetch failed for {pmcid}: {last_error}")


FULL_TEXT_MANUAL_EXCLUSIONS_FILENAME = "full_text_manual_exclusions.json"
FINAL_MANUAL_EXCLUSIONS_FILENAME = "final_manual_exclusions.json"
POOLABILITY_ADJUDICATIONS_FILENAME = "poolability_adjudications.json"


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
        exclusions[context_id] = {
            "exclusion_code": exclusion_code,
            "reason": reason,
            "recorded_at": one_line(item.get("recorded_at") or packet.get("recorded_at")),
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

    second_packet = load_json(output_dir / "second_screen.json", {})
    contexts = [
        item
        for item in second_packet.get("results", [])
        if item.get("eligibility") == "INCLUDE" and item.get("needs_full_text") and item.get("pmcid")
    ]
    manual_exclusions = load_manual_full_text_exclusions(output_dir, contexts)
    expected_context_ids = {str(item.get("context_id") or "") for item in contexts}
    existing_context_ids = {
        str(item.get("context_id") or "")
        for item in existing_packet.get("results", [])
    }
    existing_by_context = {
        str(item.get("context_id") or ""): item
        for item in existing_packet.get("results", [])
    }
    manual_exclusions_are_current = all(
        existing_by_context.get(context_id, {}).get("manual_adjudication_source")
        == FULL_TEXT_MANUAL_EXCLUSIONS_FILENAME
        and existing_by_context.get(context_id, {}).get("full_text_status") == "EXCLUDE"
        for context_id in manual_exclusions
    )
    if (
        screen_packet_is_reusable(existing_packet, "full_text")
        and existing_context_ids == expected_context_ids
        and manual_exclusions_are_current
    ):
        write_run_cost_report(output_dir)
        print(f"Using existing full-text review packet: {output_path}")
        return existing_packet
    if not contexts:
        packet = {
            "schema_version": 1,
            "protocol_version": SCREENING_PROTOCOL_VERSION,
            "contexts": 0,
            "results": [],
            "ncbi_requests": 0,
            "usage": empty_usage(model_name),
        }
        save_json(output_path, packet)
        write_run_cost_report(output_dir)
        return packet

    api_key_status = configure_entrez()
    full_text_dir = output_dir / "full_text"
    full_text_dir.mkdir(parents=True, exist_ok=True)
    contexts_by_pmcid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in contexts:
        contexts_by_pmcid[str(item["pmcid"])].append(item)

    source_texts = {}
    source_status = {}
    ncbi_requests = 0
    for pmcid in sorted(contexts_by_pmcid):
        text_path = full_text_dir / f"{pmcid}.txt"
        if text_path.exists() and not force:
            text = text_path.read_text(encoding="utf-8")
        else:
            xml_bytes = fetch_pmc_full_text(pmcid)
            ncbi_requests += 1
            text = jats_to_text(xml_bytes)
            text_path.write_text(text + "\n", encoding="utf-8")
        source_texts[pmcid] = text
        source_status[pmcid] = "full_text" if len(text) >= 5000 else "partial_front_matter"
        print(
            f"PMC source ready: {pmcid} ({len(text):,} characters; {source_status[pmcid]})",
            flush=True,
        )

    client, model = configure_cornell("full_text")
    progress_packet = {} if force else load_json(progress_path, {})
    if not screen_packet_is_reusable(progress_packet, "full_text"):
        progress_packet = {}
    usage = reconcile_usage_from_ledger(
        progress_packet.get("usage") or empty_usage(model)
    )
    results_by_context = progress_packet.get("results_by_context", {})

    def checkpoint_full_text() -> dict[str, Any]:
        failure_audit = resolve_screening_failures(
            failure_path, "full_text", results_by_context
        )
        save_json(
            progress_path,
            {
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "updated_at": datetime.now().astimezone().isoformat(),
                "usage": snapshot_usage(usage),
                "results_by_context": results_by_context,
                "failure_log": failure_path.name,
                "unresolved_failures": failure_audit.get("unresolved_count", 0),
            },
        )
        return failure_audit

    if manual_exclusions:
        context_by_id = {item["context_id"]: item for item in contexts}
        for context_id, adjudication in manual_exclusions.items():
            item = context_by_id[context_id]
            pmcid = str(item.get("pmcid") or "")
            results_by_context[context_id] = {
                **item,
                "full_text_status": "EXCLUDE",
                "exclusion_code": adjudication["exclusion_code"],
                "reason": adjudication["reason"],
                "extraction": None,
                "jbi": None,
                "full_text_characters_reviewed": len(source_texts.get(pmcid, "")),
                "pmc_source_status": source_status.get(pmcid, "unknown"),
                "manual_adjudication": True,
                "manual_adjudication_source": FULL_TEXT_MANUAL_EXCLUSIONS_FILENAME,
                "manual_adjudication_recorded_at": adjudication["recorded_at"],
            }
        checkpoint_full_text()
        print(
            f"Applied {len(manual_exclusions)} audited manual full-text exclusion(s) "
            f"from {FULL_TEXT_MANUAL_EXCLUSIONS_FILENAME}.",
            flush=True,
        )

    def appraise_article(
        pmcid: str,
        exposure: str,
        article_contexts: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        pending = [item for item in article_contexts if item["context_id"] not in results_by_context]
        if not pending:
            return []
        if source_status[pmcid] != "full_text":
            return [
                {
                    **item,
                    "full_text_status": "EXCLUDE" if item.get("is_mendelian_randomization") else "ELIGIBLE_NOT_POOLABLE",
                    "exclusion_code": "S2-GENETIC-FOCUS" if item.get("is_mendelian_randomization") else None,
                    "reason": (
                        "The PMC record currently contains only abstract/front matter, so no complete "
                        "full-text extraction or JBI upgrade was possible."
                    ),
                    "extraction": item.get("extraction") or {},
                    "jbi": item.get("jbi") or normalise_jbi({}),
                    "full_text_characters_reviewed": len(source_texts[pmcid]),
                    "pmc_source_status": source_status[pmcid],
                }
                for item in pending
            ]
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
            }
            for item in pending
        ]
        prompt = (
            FULL_TEXT_INSTRUCTIONS
            + "\n\nCONTEXTS:\n"
            + json.dumps(compact_contexts, ensure_ascii=False, separators=(",", ":"))
            + "\n\nFULL ARTICLE TEXT:\n"
            + source_texts[pmcid][:180000]
        )
        missing: set[str] = set(expected)
        returned: dict[str, dict[str, Any]] = {}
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
            attempt_returned = {}
            for item in payload.get("results", []):
                cid = str(item.get("context_id") or "")
                if cid not in expected:
                    continue
                status = re.sub(r"[^A-Z]+", "_", str(item.get("status") or "").strip().upper()).strip("_")
                status = {
                    "INCLUDE": "INCLUDE_META",
                    "INCLUDE_IN_META": "INCLUDE_META",
                    "ELIGIBLE_BUT_NOT_POOLABLE": "ELIGIBLE_NOT_POOLABLE",
                    "MENDELIAN_RANDOMIZATION": "EXCLUDE",
                    "MR": "EXCLUDE",
                }.get(status, status)
                if expected[cid].get("is_mendelian_randomization"):
                    status = "EXCLUDE"
                    item["exclusion_code"] = "S2-GENETIC-FOCUS"
                elif GENETIC_FOCUS_TITLE_PATTERN.search(str(expected[cid].get("title") or "")):
                    status = "EXCLUDE"
                    item["exclusion_code"] = "S2-GENETIC-FOCUS"
                if status not in {"INCLUDE_META", "ELIGIBLE_NOT_POOLABLE", "EXCLUDE"}:
                    print(f"Invalid full-text status for {cid}: {item.get('status')!r}", flush=True)
                    continue
                exclusion_code = str(item.get("exclusion_code") or "").strip().upper() or None
                if status == "EXCLUDE" and exclusion_code not in EXCLUSION_CODES:
                    print(f"Invalid full-text exclusion code for {cid}: {exclusion_code!r}", flush=True)
                    continue
                jbi = normalise_jbi(item.get("jbi"))
                # Enforce protocol status from quantitative usability and JBI.
                extraction = item.get("extraction") if isinstance(item.get("extraction"), dict) else {}
                if status == "INCLUDE_META" and not is_poolable(extraction, jbi):
                    status = "ELIGIBLE_NOT_POOLABLE"
                attempt_returned[cid] = {
                    **expected[cid],
                    "full_text_status": status,
                    "exclusion_code": exclusion_code if status == "EXCLUDE" else None,
                    "reason": one_line(item.get("reason")),
                    "extraction": extraction,
                    "jbi": jbi,
                    "full_text_characters_reviewed": min(len(source_texts[pmcid]), 180000),
                    "pmc_source_status": source_status[pmcid],
                }
            returned.update(attempt_returned)
            missing = set(expected) - set(returned)
            if not missing:
                return list(returned.values())
        raise ScreeningBatchError(
            f"Full-text appraisal for {pmcid} omitted {len(missing)} contexts",
            missing,
            returned.values(),
        )

    completed = 0
    items = []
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
        save_json(
            progress_path,
            {
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "updated_at": datetime.now().astimezone().isoformat(),
                "usage": snapshot_usage(usage),
                "results_by_context": results_by_context,
                "failure_log": failure_path.name,
                "unresolved_failures": failure_audit.get("unresolved_count", 0),
            },
        )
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
        "created_at": datetime.now().astimezone().isoformat(),
        "ncbi_api_key_status": api_key_status,
        "ncbi_requests": ncbi_requests,
        "pmc_articles": len(contexts_by_pmcid),
        "llm_review_groups": len(items),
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


def _wald_p_value_input(value: Any) -> float | None:
    """Return an invertible two-sided p value, including reported upper bounds."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        p_value = float(value)
    else:
        text = str(value).strip().lower().replace("−", "-")
        # A lower-bound report such as p>0.05 cannot identify a Wald standard
        # error. For p<x, x gives a conservative (widest) threshold-based CI.
        if re.search(
            r"(?:^|\bp(?:\s*[- ]?\s*value)?\b[^0-9<>]{0,20})>=?",
            text,
        ):
            return None
        match = re.search(r"(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?", text)
        if not match:
            return None
        p_value = float(match.group(0))
    return p_value if math.isfinite(p_value) and 0 < p_value < 1 else None


def wald_ratio_ci_from_effect_p(
    effect_size: Any,
    p_value: Any,
    effect_type: Any,
) -> tuple[float, float] | None:
    """Derive a 95% Wald CI for a ratio effect from a two-sided p value."""
    if str(effect_type or "").strip().upper() not in WALD_RATIO_EFFECT_TYPES:
        return None
    try:
        effect = float(effect_size)
    except (TypeError, ValueError):
        return None
    p_numeric = _wald_p_value_input(p_value)
    if (
        p_numeric is None
        or not math.isfinite(effect)
        or effect <= 0
        or math.isclose(effect, 1.0, rel_tol=0.0, abs_tol=1e-15)
    ):
        return None
    upper_probability = 1.0 - p_numeric / 2.0
    if upper_probability >= 1.0:
        upper_probability = math.nextafter(1.0, 0.0)
    z_score = NormalDist().inv_cdf(upper_probability)
    if not math.isfinite(z_score) or z_score <= 0:
        return None
    log_effect = math.log(effect)
    standard_error = abs(log_effect) / z_score
    if not math.isfinite(standard_error) or standard_error <= 0:
        return None
    margin = WALD_95_Z * standard_error
    return math.exp(log_effect - margin), math.exp(log_effect + margin)


def add_wald_confidence_interval(item: dict[str, Any]) -> bool:
    """Fill a wholly missing 95% CI from a ratio effect and two-sided p value."""
    extraction = item.get("extraction")
    if not isinstance(extraction, dict):
        return False
    if extraction.get("ci_lower") is not None or extraction.get("ci_upper") is not None:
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
    extraction["ci_source_p_value"] = extraction.get("p_value")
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


def finalize_evidence(output_dir: Path, report_dir: Path) -> dict[str, Any]:
    """Combine abstract and PMC decisions into one final, auditable disposition."""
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
        if item.get("full_text_status") != "EXCLUDE":
            continue
        line = (
            f"{item.get('pmid')} | {item.get('published_date') or 'Unknown'} | full-text | "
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
    if extraction.get("ci_method") == WALD_CONFIDENCE_INTERVAL_METHOD:
        ci_support = (
            "Computed from the reported ratio effect and two-sided p value using "
            "a 95% Wald interval on the log scale."
        )
    raw_measurement = one_line(extraction.get("exposure_measurement_type")).lower()
    if any(term in raw_measurement for term in ("diet", "questionnaire", "self-report", "recall")):
        measurement_type = "dietary_intake"
    elif any(term in raw_measurement for term in ("biospecimen", "blood", "serum", "plasma", "urine")):
        measurement_type = "human_biospecimen"
    else:
        measurement_type = "unclear"
    return {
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
        "Cases": extraction.get("cases"),
        "Estimated Cases": None,
        "Design": extraction.get("design"),
        "Timing": extraction.get("timing"),
        "Continent": extraction.get("continent"),
        "Stage": None,
        "Quality %": jbi.get("score_percent"),
        "Quality Score": jbi.get("grade"),
        "comparison_type": extraction.get("comparison_type"),
        "JBI": jbi.get("answers") or {},
        "exposure_measurement_type": measurement_type,
        "exposure_measurement_supporting_text": supporting,
        "extraction_supporting_text": {
            "sample_size": supporting,
            "effect_size": supporting,
            "effect_direction": "",
            "p_value": p_value_text,
            "confidence_interval": ci_support,
            "outcome_definition": f"Incident {item.get('cancer')}",
            "exposure_definition": one_line(extraction.get("comparison_type")),
        },
    }


def apply_to_saved_results(output_dir: Path) -> dict[str, Any]:
    """Add final Moderate-or-Good poolable conventional studies and rebuild diagnostics."""
    import pandas as pd

    sys.path.insert(0, str(REPO_ROOT))
    import meta_analysis

    final_packet = load_json(output_dir / "final_screening.json", {})
    included = [
        item for item in final_packet.get("results", [])
        if item.get("full_text_status") == "INCLUDE_META"
    ]
    changes = []
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in included:
        grouped[(item["exposure"], item["cancer"])].append(item)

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
        index_by_pmid = {str(study.get("PMID")): index for index, study in enumerate(studies)}
        appended = []
        refreshed = []
        for item in items:
            pmid = str(item.get("pmid"))
            new_row = study_row(item)
            if pmid in index_by_pmid:
                index = index_by_pmid[pmid]
                if studies[index] != new_row:
                    studies[index] = new_row
                    refreshed.append(pmid)
                continue
            studies.append(new_row)
            index_by_pmid[pmid] = len(studies) - 1
            appended.append(pmid)
        if not appended and not refreshed:
            # Consolidate duplicate audit entries from an interrupted/replayed
            # run without recomputing an unchanged meta-analysis.
            for path in cache_paths:
                cache = load_json(path, dict(source_cache))
                cache["exposure"] = exposure
                cache["cancer"] = cancer
                cache["outcome"] = "Incidence"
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

        frame = pd.DataFrame(studies)
        for column in ("Effect Size", "Lower CI", "Upper CI", "SE", "Cases", "Sample Size", "Estimated Cases"):
            if column in frame:
                frame[column] = pd.to_numeric(
                    frame[column].astype(str).str.replace(",", "", regex=False).str.strip(), errors="coerce"
                )
        result = meta_analysis.perform_meta_analysis(
            frame,
            cancer,
            exposure,
            outcome="Incidence",
            exclude_meta=True,
            df_all=frame,
            screening_stats=source_cache.get("screening_stats") or {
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
                "extracted": len(studies),
            },
        )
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
                "studies_after": len(result.get("studies", [])),
                "headline": result.get("headline"),
            }
        )
    packet = {"created_at": datetime.now().astimezone().isoformat(), "changes": changes}
    save_json(output_dir / "applied_changes.json", json_compatible(packet))
    print(json.dumps(packet, indent=2, default=str))
    return packet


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
        "Models: first screen gpt-5.6-luna; second screen gpt-5.6-sol; "
        "PMCID full text gpt-5.6-luna",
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
            "Published fallback rates verified 2026-08-16: gpt-5.6-luna "
            "$0.20/M input, $0.02/M cached input, $1.20/M output; "
            "gpt-5.6-sol $5.00/M input, $0.50/M cached input, $30.00/M output.",
            "Rate sources: https://developers.openai.com/api/docs/models/gpt-5.6-luna ; "
            "https://developers.openai.com/api/docs/models/gpt-5.6-sol",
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
    return path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument("--previous-month", action="store_true")
    parser.add_argument("--output-dir", type=Path)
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
        "--stage",
        choices=(
            "discover", "refresh-metadata", "first-screen", "second-screen",
            "report", "full-text", "finalize", "apply", "cost-report", "all",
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
    if args.previous_month:
        args.start_date, args.end_date = previous_month()
    if not args.start_date or not args.end_date:
        parser.error("provide --start-date and --end-date, or use --previous-month")
    if args.batch_size is not None and args.batch_size < 1:
        parser.error("--batch-size must be at least 1")
    if args.output_dir is None:
        args.output_dir = DATA_DIR / "monthly_updates" / f"{args.start_date}_{args.end_date}"
    if args.monthly_report_subdir:
        args.report_dir = args.report_dir / f"{args.start_date}_{args.end_date}"
    return args


def main() -> int:
    args = parse_args()
    first_batch_size = args.batch_size or FIRST_SCREEN_DEFAULT_BATCH_SIZE
    second_batch_size = args.batch_size or SECOND_SCREEN_DEFAULT_BATCH_SIZE
    if args.stage == "all":
        discover(
            args.start_date,
            args.end_date,
            args.output_dir,
            requested_exposures=args.exposures,
        )
        first_screen(args.output_dir, batch_size=first_batch_size, force=args.force)
        second_screen(args.output_dir, batch_size=second_batch_size, force=args.force)
        # Preserve the requested pre-retrieval report before any full-text or
        # saved-result work changes the evidence state.
        write_reports(args.output_dir, args.report_dir)
        full_text_review(args.output_dir, force=args.force)
        finalize_evidence(args.output_dir, args.report_dir)
        apply_to_saved_results(args.output_dir)
        write_run_cost_report(args.output_dir, args.report_dir)
    elif args.stage == "discover":
        discover(
            args.start_date,
            args.end_date,
            args.output_dir,
            requested_exposures=args.exposures,
        )
    elif args.stage == "refresh-metadata":
        refresh_candidate_metadata(args.output_dir)
    elif args.stage == "first-screen":
        first_screen(args.output_dir, batch_size=first_batch_size, force=args.force)
    elif args.stage == "second-screen":
        second_screen(args.output_dir, batch_size=second_batch_size, force=args.force)
    elif args.stage == "report":
        write_reports(args.output_dir, args.report_dir)
    elif args.stage == "full-text":
        full_text_review(args.output_dir, force=args.force)
    elif args.stage == "finalize":
        finalize_evidence(args.output_dir, args.report_dir)
    elif args.stage == "apply":
        apply_to_saved_results(args.output_dir)
    elif args.stage == "cost-report":
        write_run_cost_report(args.output_dir, args.report_dir)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"Monthly evidence update failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        raise
