"""Read-only PRISMA-style publication counts from released screening and pools.

A PMID is a report, not a distinct underlying study. Missing retrieval counts
and incomplete interim eligibility ledgers are deliberately left unknown.
"""
from collections import Counter, defaultdict
from copy import deepcopy
from functools import lru_cache
import gzip
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SITE = 'metaGut'
RETAINED = {'INCLUDE_META', 'ELIGIBLE_NOT_POOLABLE', 'ELIGIBLE_SUBTYPE_REVIEW'}
AUDIT = Path('data/claude_gemini_screening/all_history_through_2026-08-29/r1_selected_decisions.json')
CAMPAIGN = 'nonmalignant_extension_2026-09-10'
# Minimal published inputs keep the read-only flow available in a clean checkout.
INITIAL_SCREEN_RELEASES = {
    str(AUDIT): {
        'filename': 'cancer_initial_screen.json.gz',
        'sha256': '24bf9f06dc516214e04b7296ae40ba9c71ce5fe3d705f1655242519f9b096a20',
        'source_sha256': '69fe25e7fe62e5e50e2bf71ad693f5c90e27007963a9815436930e38ad57b126',
        'row_count': 264044,
    },
    'data/monthly_updates/' + CAMPAIGN + '/first_screen.json': {
        'filename': 'nonmalignant_initial_screen.json.gz',
        'sha256': 'dbc18cbd1339f7eb168f0b116ea8465ad88315d5eecb8c16bba3b06d7df760ce',
        'source_sha256': '5306b3dc8064d7abd7570be5bb821edce9990fc9ca3415467f102960acaf38ff',
        'row_count': 53415,
    },
}
INITIAL_SCREEN_FIELDS = ('pmid', 'context_id', 'decision', 'disease', 'cancer',
                         'exposure', 'outcome', 'endpoint')
REASONS = {
    'S2-REVIEW': 'Publication is a review or meta-analysis',
    'S2-NONPRIMARY': 'Not an eligible primary study',
    'S2-ANIMAL': 'Animal or laboratory study',
    'S2-EXPOSURE-MISMATCH': 'Exposure outside the review scope',
    'S2-COMPOUND': 'Exposure inseparable from a mixture',
    'S2-CANCER-MISMATCH': 'Disease outside the review scope',
    'S2-WRONG-OUTCOME': 'Outcome outside the review scope',
    'S2-POSTDIAGNOSIS': 'Exposure assessed only after diagnosis',
    'S2-BENIGN-ONLY': 'Nonmalignant disease only',
    'S2-MENDELIAN-RANDOMIZATION': 'Mendelian randomization or genetic instruments',
    'S2-GENOTYPE-INTERACTION': 'Genotype-specific effect or interaction',
    'S2-GENETIC-FOCUS': 'Genetic focus without a population-wide estimate',
    'S2-DIAGNOSTIC-MECHANISTIC': 'Diagnostic or mechanistic research',
    'S2-NO-TARGET-ESTIMATE': 'No separable target estimate',
    'S2-DUPLICATE': 'Duplicate or overlapping analysis',
}


def _stamp(path):
    stat = path.stat()
    return str(path), stat.st_mtime_ns, stat.st_size


def _pmid(row):
    value = row.get('pmid') or row.get('PMID') or str(row.get('context_id', '')).split('|')[0]
    value = str(value).strip()
    if not value.isdigit():
        raise ValueError('A screening record lacks a valid PubMed identifier.')
    return value


def _key(row):
    return (row.get('disease') or row.get('cancer'), row.get('exposure'),
            str(row.get('outcome') or row.get('endpoint') or 'Incidence').casefold())


@lru_cache(maxsize=12)
def _audit_packet(path, modified, size):
    raw = Path(path).read_bytes()
    if Path(path).suffix == '.gz':
        packet = json.loads(gzip.decompress(raw))
        release = INITIAL_SCREEN_RELEASES.get(packet.get('source_path'))
        if (not release or Path(path).name != release['filename']
                or hashlib.sha256(raw).hexdigest() != release['sha256']
                or packet.get('schema_version') != 1
                or packet.get('source_sha256') != release['source_sha256']
                or packet.get('source_row_count') != release['row_count']
                or len(packet.get('results', [])) != release['row_count']
                or packet.get('fields') != list(INITIAL_SCREEN_FIELDS)):
            raise ValueError('The published initial-screen index checksum or schema differs.')
        if any(set(row) - set(INITIAL_SCREEN_FIELDS) for row in packet['results']):
            raise ValueError('The published initial-screen index contains unexpected fields.')
    else:
        packet = json.loads(raw)
    grouped = defaultdict(list)
    for row in packet['results']:
        grouped[_key(row)].append({
            'pmid': _pmid(row), 'context_id': row.get('context_id'),
            'decision': row.get('decision'), 'final_status': row.get('final_status'),
            'exclusion_code': row.get('exclusion_code'),
            **_pooling_evidence(row, assessment=True),
        })
    return dict(grouped), {'path': str(Path(path).relative_to(ROOT)),
                           'sha256': hashlib.sha256(raw).hexdigest()}



def _initial_packet(path):
    """Prefer the full local audit; otherwise use its checksum-bound release index."""
    if path.exists():
        return _audit_packet(*_stamp(path))
    relative = str(path.relative_to(ROOT))
    release = INITIAL_SCREEN_RELEASES.get(relative)
    if release is None:
        raise ValueError('No published initial-screen index is declared for this source.')
    projection = ROOT / 'data/study_selection' / release['filename']
    return _audit_packet(*_stamp(projection))


def _interim_root():
    """Follow the same checksum-bound active release pointer as the app."""
    if SITE == 'metaBreath':
        pointer = ROOT / 'combined/nonmalignant_active_view.json'
        if not pointer.exists():
            return None
        data = json.loads(pointer.read_text())
        root = ROOT / 'combined' / data['namespace']
    else:
        base = ROOT / 'combined' / CAMPAIGN
        pointer = base / 'active_interim_view.json'
        if not pointer.exists():
            return None
        data = json.loads(pointer.read_text())
        root = base / data['view_path']
    root = root.resolve()
    if not root.is_relative_to((ROOT / 'combined').resolve()):
        raise ValueError('Invalid interim evidence path.')
    raw = (root / 'interim_manifest.json').read_bytes()
    if hashlib.sha256(raw).hexdigest() != data.get('manifest_sha256'):
        raise ValueError('Interim evidence manifest checksum differs.')
    return root


@lru_cache(maxsize=4096)
def _pool_packet(path, modified, size):
    raw = Path(path).read_bytes()
    packet = json.loads(raw)
    if not packet.get('headline'):
        return None
    rows = packet.get('studies') or []
    pooled = {_pmid(row) for row in rows
              if row.get('subexposure_pooling_selected') is True
              and row.get('disease_scope_pooling_selected') is not False
              and row.get('disease_hierarchy_pooling_selected') is not False}
    if not pooled:
        return None
    return {
        'key': _key(packet), 'pool': sorted(pooled),
        'table_reports': sorted({_pmid(row) for row in rows}),
        'nonpooling_evidence': [dict(pmid=_pmid(row), saved_pool=True, **_pooling_evidence(row))
                                for row in rows if _pmid(row) not in pooled],
        'review_pending': any(row.get('requires_key_review') for row in rows),
        'source': {'path': str(Path(path).relative_to(ROOT)),
                   'sha256': hashlib.sha256(raw).hexdigest()},
    }


def _pools():
    roots = [(ROOT / 'combined/provisional_ui', False)]
    interim = _interim_root()
    if interim:
        roots.append((interim, True))
    pools = {}
    for root, incomplete in roots:
        for path in sorted((root / 'subexposure_views/no/Cached_results').glob('*/*_true_core.json')):
            packet = _pool_packet(*_stamp(path))
            if packet:
                pools[packet['key']] = {**packet, 'incomplete': incomplete,
                                       'release_root': root}
    return pools


def selection_catalog():
    """Disease/exposure/outcome options with a released direct-exposure pool."""
    catalog = {}
    for disease, exposure, outcome in sorted(_pools(), key=lambda key: tuple(str(x).casefold() for x in key)):
        catalog.setdefault(disease, {}).setdefault(exposure, []).append(outcome)
    return catalog


def _reason_counts(rows, excluded):
    by_report = defaultdict(set)
    for row in rows:
        if row['pmid'] in excluded:
            by_report[row['pmid']].add(row.get('exclusion_code') or 'UNSPECIFIED')
    counts = Counter()
    for pmid in excluded:
        codes = by_report[pmid]
        if len(codes) > 1:
            label = 'Multiple recorded eligibility reasons'
        else:
            code = next(iter(codes), 'UNSPECIFIED')
            label = REASONS.get(code, 'Reason not recorded' if code == 'UNSPECIFIED'
                                else 'Other recorded criterion (' + code + ')')
        counts[label] += 1
    return [{'label': label, 'count': count} for label, count in
            sorted(counts.items(), key=lambda item: (-item[1], item[0]))]


def _pooling_evidence(row, *, assessment=False):
    """Retain recorded explanations, never infer a cause from cache absence."""
    fields = ('final_status', 'missing_key_fields', 'missing_quantitative_fields',
              'invalid_key_fields', 'requires_key_review', 'manual_review_pending',
              'exposure_classification_ambiguous', 'poolability_reason',
              'display_only_reason', 'subexposure_pooling_reason',
              'disease_scope_pooling_reason', 'disease_hierarchy_pooling_reason')
    evidence = {field: row.get(field) for field in fields}
    if assessment and row.get('final_status') != 'ELIGIBLE_NOT_POOLABLE':
        # Earlier validation flags can survive a later INCLUDE_META decision.
        for field in ('missing_key_fields', 'missing_quantitative_fields',
                      'invalid_key_fields', 'exposure_classification_ambiguous'):
            evidence[field] = None
    provisional = row.get('provisional_ui_selection') or {}
    evidence['provisional_reason'] = provisional.get('reason')
    evidence['provisional_pending'] = provisional.get('pending')
    return evidence


def _primary_nonpoolable_reason(evidence):
    """Classify only explicit recorded pooling restrictions."""
    texts = [str(row.get(field) or '') for row in evidence for field in
             ('display_only_reason', 'poolability_reason', 'provisional_reason',
              'subexposure_pooling_reason', 'disease_scope_pooling_reason',
              'disease_hierarchy_pooling_reason')]
    joined = ' '.join(texts).casefold()
    restrictions = sorted({str(row[field]) for row in evidence for field in
                           ('subexposure_pooling_reason', 'disease_scope_pooling_reason',
                            'disease_hierarchy_pooling_reason') if row.get(field)})
    if 'same population twice' in joined:
        label = 'Overlapping population; another estimate selected'
    elif 'no validated disease baseline' in joined:
        label = 'No validated disease baseline for risk conversion'
    elif 'diagnostic case-control association, not incident risk' in joined:
        label = 'Diagnostic association does not match the incidence pool'
    elif restrictions:
        label = '; '.join(restrictions)
    elif (any(row.get(field) for row in evidence for field in
              ('missing_key_fields', 'missing_quantitative_fields', 'invalid_key_fields'))
          or 'quantitative inputs remain incomplete' in joined
          or 'neither pipeline supplies a complete eligible estimate' in joined):
        label = 'Required quantitative inputs missing or invalid'
    elif ('no resolved estimate meets all existing' in joined
          or 'existing jbi grade or required fields do not meet' in joined):
        label = 'Recorded quantitative or appraisal criteria not met'
    elif (any(row.get('requires_key_review') or row.get('manual_review_pending')
              or row.get('provisional_pending') for row in evidence)
          or 'both candidates are retained for review' in joined):
        label = 'Estimate selection or human review pending'
    elif any(row.get('exposure_classification_ambiguous') for row in evidence):
        label = 'Exposure classification requires clarification'
    elif any(row.get('final_status') == 'ELIGIBLE_SUBTYPE_REVIEW' for row in evidence):
        label = 'Disease subtype review pending'
    else:
        label = None
    return label


def _nonpoolable_reason_counts(rows, nonpooled):
    """One primary reason per PMID; current saved restrictions take precedence."""
    by_report = defaultdict(list)
    for row in rows:
        if row['pmid'] in nonpooled:
            by_report[row['pmid']].append(row)
    counts = Counter()
    for pmid in nonpooled:
        evidence = by_report[pmid]
        current = [row for row in evidence if row.get('saved_pool')]
        prior = [row for row in evidence if not row.get('saved_pool')]
        label = (_primary_nonpoolable_reason(current)
                 or _primary_nonpoolable_reason(prior)
                 or 'Specific pooling reason not recorded')
        counts[label] += 1
    return [{'label': label, 'count': count} for label, count in
            sorted(counts.items(), key=lambda item: (-item[1], item[0]))]


def _report_counts(first, final, pool, pool_rows=()):
    """Partition reports; missing/unknown detailed decisions remain pending."""
    first_by_context = {}
    for row in first:
        context = row.get('context_id')
        if not context or context in first_by_context or row.get('decision') not in {'PASS', 'FAIL'}:
            raise ValueError('Invalid or duplicate initial-screen context.')
        first_by_context[context] = row
    final_by_pmid = defaultdict(list)
    for row in final:
        prior = first_by_context.get(row.get('context_id'))
        if prior and (prior['pmid'] != row['pmid'] or prior['decision'] != 'PASS'):
            raise ValueError('Detailed decisions do not reconcile with initial screening.')
        final_by_pmid[row['pmid']].append(row)
    screened = {row['pmid'] for row in first}
    passed = {row['pmid'] for row in first if row['decision'] == 'PASS'}
    assessed = passed | set(final_by_pmid)
    retained = {pmid for pmid, rows in final_by_pmid.items()
                if any(row.get('final_status') in RETAINED for row in rows)}
    excluded = {pmid for pmid, rows in final_by_pmid.items()
                if all(row.get('final_status') == 'EXCLUDE' for row in rows)}
    # A report with any unreviewed context cannot be assigned to exclusions.
    reviewed_contexts = {row.get('context_id') for row in final}
    missing = {row['pmid'] for row in first
               if row['decision'] == 'PASS' and row['context_id'] not in reviewed_contexts}
    excluded -= missing
    pending = assessed - retained - excluded
    if not set(pool) <= retained:
        raise ValueError('Current pooled reports do not reconcile with eligibility decisions.')
    return {
        'screened': len(screened), 'screening_excluded': len(screened - assessed),
        'additional_reports': len(assessed - screened), 'assessed': len(assessed),
        'eligibility_excluded': len(excluded), 'pending_reports': len(pending),
        'included_reports': len(retained), 'poolable_reports': len(set(pool)),
        'nonpoolable_reports': len(retained - set(pool)),
        'reasons': _reason_counts(final, excluded),
        'nonpoolable_reasons': _nonpoolable_reason_counts(
            [row for row in final if row.get('final_status') in RETAINED] + list(pool_rows),
            retained - set(pool)),
    }


def build_selection_flow(disease=None, exposure=None, outcome=None):
    pools = _pools()
    catalog = selection_catalog()
    if not catalog:
        return {'available': False, 'error': 'No current saved pooled result is available.', 'catalog': {}}
    preferred = 'Lung and bronchus cancer' if SITE == 'metaBreath' else 'Colorectal cancer'
    disease = disease if disease in catalog else (preferred if preferred in catalog else next(iter(catalog)))
    exposures = catalog[disease]
    exposure = exposure if exposure in exposures else next(iter(exposures))
    outcomes = exposures[exposure]
    outcome = outcome.casefold() if outcome and outcome.casefold() in outcomes else outcomes[0]
    selected = pools[(disease, exposure, outcome)]
    flow = {'available': True, 'disease': disease, 'exposure': exposure, 'outcome': outcome,
            'catalog': catalog, 'exposures': list(exposures), 'outcomes': outcomes,
            'partial': selected['incomplete'], 'notes': [], 'provenance': [selected['source']]}
    key = (disease, exposure, outcome)
    first_path = ROOT / (Path('data/monthly_updates') / CAMPAIGN / 'first_screen.json'
                         if selected['incomplete'] else AUDIT)
    try:
        first_groups, source = _initial_packet(first_path)
        first = first_groups.get(key, [])
        flow['provenance'].insert(0, source)
        if selected['incomplete']:
            # Released interim caches do not contain the complete detailed-screen
            # cohort. Absence from a cache is never an exclusion decision.
            screened = {row['pmid'] for row in first}
            passed = {row['pmid'] for row in first if row['decision'] == 'PASS'}
            flow.update(screened=len(screened), screening_excluded=len(screened - passed),
                        additional_reports=0, assessed=len(passed), eligibility_excluded=None,
                        pending_reports=None, included_reports=len(selected['table_reports']),
                        poolable_reports=len(selected['pool']),
                        nonpoolable_reports=len(set(selected['table_reports']) - set(selected['pool'])),
                        reasons=[], nonpoolable_reasons=_nonpoolable_reason_counts(
                            selected['nonpooling_evidence'],
                            set(selected['table_reports']) - set(selected['pool'])))
            manifest = selected['release_root'] / 'interim_manifest.json'
            flow['provenance'].append({'path': str(manifest.relative_to(ROOT)),
                                      'sha256': hashlib.sha256(manifest.read_bytes()).hexdigest()})
            flow['notes'].append('Screening for this nonmalignant disease is incomplete. Initial screening counts are available, but the released interim evidence table is not a complete detailed-assessment ledger. Detailed exclusions and reports awaiting decisions are therefore not quantified; the evidence-table count is not a final inclusion total.')
        else:
            final_groups, source = _audit_packet(*_stamp(ROOT / 'combined/provisional_ui/effective_results.json'))
            flow['provenance'].append(source)
            flow.update(_report_counts(first, final_groups.get(key, []), selected['pool'],
                                       selected['nonpooling_evidence']))
            if flow['additional_reports']:
                flow['notes'].append('Additional reports entered detailed assessment through later review or manual additions; they were not present in the selected initial-screen cohort.')
            if flow['pending_reports']:
                flow['notes'].append('Reports without a terminal detailed-screen decision remain awaiting assessment and are not counted as exclusions.')
        if selected['review_pending']:
            flow['notes'].append('The current saved evidence includes provisional estimates awaiting human review.')
    except (OSError, ValueError, KeyError) as exc:
        flow.update(available=False, error='The saved screening ledger cannot currently be reconciled with this pooled result. ' + str(exc))
    return deepcopy(flow)
