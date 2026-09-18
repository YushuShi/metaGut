"""Explicit, non-publishable R2 projections; original screening evidence is retained."""
from __future__ import annotations

import copy
import csv
from pathlib import Path

from scripts import monthly_evidence_update as engine
from scripts import run_nonmalignant_extension as campaign

SOURCE_FILES = ('campaign_manifest.json', 'candidates.json', 'first_screen.json',
                'second_screen_progress.json', 'second_screen_errors.json')


def validated_source(run):
    candidates = campaign.read(run / 'candidates.json')
    first = campaign.read(run / 'first_screen.json')
    progress = campaign.read(run / 'second_screen_progress.json')
    candidate_hash = campaign.file_hash(run / 'candidates.json')
    first_hash = campaign.file_hash(run / 'first_screen.json')
    if first.get('source_candidates_sha256') != candidate_hash or first.get('input_digest') != engine.stage_input_digest(
            'first', engine.configured_screening_model('first'), {'candidates_sha256': candidate_hash}):
        raise RuntimeError('Original R1 lineage does not match its candidates.')
    if progress.get('source_candidates_sha256') != candidate_hash or progress.get('source_first_screen_sha256') != first_hash or progress.get('input_digest') != engine.stage_input_digest(
            'second', engine.configured_screening_model('second'),
            {'candidates_sha256': candidate_hash, 'first_screen_sha256': first_hash}):
        raise RuntimeError('Original R2 lineage does not match its candidates and R1.')
    first_rows = engine.validate_first_screen_packet(candidates, first)
    second_rows = engine.validate_second_screen_packet(candidates, first, progress, progress=True)
    expected = {cid for cid, row in first_rows.items() if row['decision'] == 'PASS'}
    missing = expected - set(second_rows)
    errors = campaign.read(run / 'second_screen_errors.json', {})
    unresolved = [row for row in errors.get('failures', []) if row.get('status') == 'unresolved']
    logged = {str(cid) for row in unresolved
              for cid in [*row.get('context_ids', []), *row.get('failed_context_ids', [])]}
    if not missing or not second_rows:
        raise RuntimeError('Projection requires both validated R2 results and missing R2 work.')
    if not missing.issubset(logged):
        raise RuntimeError('Missing R2 work lacks an explicit operational error ledger.')
    return candidates, first, progress, first_rows, second_rows, missing, unresolved


def projected_candidates(original, retained, coverage):
    projected = copy.deepcopy(original)
    projected['articles'] = []
    for source in original['articles']:
        article = copy.deepcopy(source)
        article['candidate_contexts'] = [row for row in article['candidate_contexts']
            if engine.context_id(str(article['pmid']), row['exposure'], row['cancer']) in retained]
        if article['candidate_contexts']:
            projected['articles'].append(article)
    projected.update(candidate_contexts=len(retained), candidate_pmids=len(projected['articles']),
                     operational_coverage=coverage)
    return projected


def prepare_partial_r2(run, destination):
    """Copy accepted rows unchanged; rebind only derived metadata/seals to that subset."""
    run, destination = Path(run).resolve(), Path(destination).resolve()
    if not destination.is_relative_to(run / 'operational_continuations'):
        raise RuntimeError('A partial projection must use the isolated operational_continuations tree.')
    if (destination / 'coverage_manifest.json').exists():
        return verify_partial_r2(destination)
    source, first, progress, first_rows, second_rows, missing, unresolved = validated_source(run)
    retained = set(first_rows) - missing
    source_hashes = {name: campaign.file_hash(run / name) for name in SOURCE_FILES}
    coverage = {
        'schema_version': 1, 'campaign': campaign.RUN_NAME,
        'coverage_status': 'incomplete_operational_deferrals',
        'campaign_complete': False, 'publication_allowed': False,
        'original_contexts': len(first_rows), 'completed_r1_contexts': len(first_rows),
        'original_r2_contexts': len(second_rows) + len(missing),
        'completed_r2_contexts': len(second_rows), 'retained_contexts': len(retained),
        'deferred_stage': 'r2', 'deferred_contexts': len(missing),
        'deferred_context_ids': sorted(missing),
        'deferred_outcomes': 'No scientific R2 inclusion or exclusion decision; original R1 decisions remain in source_snapshot.',
        'source_sha256': source_hashes,
        'source_result_units': {cid: progress['result_units'][cid] for cid in sorted(second_rows)},
        'accepted_r1_rows_digest': campaign.digest([first_rows[cid] for cid in sorted(retained)]),
        'accepted_r2_rows_digest': campaign.digest([second_rows[cid] for cid in sorted(second_rows)]),
    }
    for name, checksum in source_hashes.items():
        target = destination / 'source_snapshot' / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and campaign.file_hash(target) != checksum:
            raise RuntimeError('The immutable source snapshot already contains different bytes.')
        if not target.exists():
            target.write_bytes((run / name).read_bytes())
        if campaign.file_hash(target) != checksum:
            raise RuntimeError('The source changed while its snapshot was being captured.')
    candidate_packet = projected_candidates(source, retained, coverage)
    campaign.write(destination / 'campaign_manifest.json', campaign.read(run / 'campaign_manifest.json'), immutable=True)
    campaign.write(destination / 'candidates.json', candidate_packet, immutable=True)
    candidate_hash = campaign.file_hash(destination / 'candidates.json')
    first_results = [copy.deepcopy(first_rows[cid]) for cid in sorted(retained)]
    first_packet = {
        'protocol_version': engine.SCREENING_PROTOCOL_VERSION,
        'model': first['model'], 'source_candidates_sha256': candidate_hash,
        'input_digest': engine.stage_input_digest('first', first['model'], {'candidates_sha256': candidate_hash}),
        'source_candidates': len(candidate_packet['articles']), 'source_contexts': len(first_results),
        'pass': sum(row['decision'] == 'PASS' for row in first_results),
        'fail': sum(row['decision'] == 'FAIL' for row in first_results),
        'usage': engine.empty_usage(first['model']), 'inherited_usage_sha256': campaign.digest(first['usage']),
        'operational_coverage': coverage, 'results': first_results,
    }
    engine.seal_stage_packet(first_packet, stage='first', results=first_results, expected_context_ids=retained)
    engine.validate_first_screen_packet(candidate_packet, first_packet)
    campaign.write(destination / 'first_screen.json', first_packet, immutable=True)
    first_hash = campaign.file_hash(destination / 'first_screen.json')
    second_results = [copy.deepcopy(second_rows[cid]) for cid in sorted(second_rows)]
    second_packet = {
        'protocol_version': engine.SCREENING_PROTOCOL_VERSION, 'model': progress['model'],
        'source_candidates_sha256': candidate_hash, 'source_first_screen_sha256': first_hash,
        'input_digest': engine.stage_input_digest('second', progress['model'],
            {'candidates_sha256': candidate_hash, 'first_screen_sha256': first_hash}),
        'source_first_screen_pass': len(second_results),
        'include': sum(row['eligibility'] == 'INCLUDE' for row in second_results),
        'exclude': sum(row['eligibility'] == 'EXCLUDE' for row in second_results),
        'needs_full_text': sum(row.get('needs_full_text') is True for row in second_results),
        'pmcid_full_text_candidates': sum(row.get('needs_full_text') is True and bool(row.get('pmcid')) for row in second_results),
        'usage': engine.empty_usage(progress['model']), 'inherited_usage_sha256': campaign.digest(progress['usage']),
        'operational_coverage': coverage, 'results': second_results,
    }
    engine.seal_stage_packet(second_packet, stage='second', results=second_results, expected_context_ids=second_rows)
    engine.validate_second_screen_packet(candidate_packet, first_packet, second_packet)
    campaign.write(destination / 'second_screen.json', second_packet, immutable=True)
    campaign.write(destination / 'coverage_manifest.json', coverage, immutable=True)
    with (destination / 'operational_errors_for_later.csv').open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=['context_id', 'stage', 'scientific_decision', 'error_types', 'human_notes'])
        writer.writeheader()
        for cid in sorted(missing):
            types = sorted({row.get('error_type', 'OperationalError') for row in unresolved
                if cid in [*row.get('context_ids', []), *row.get('failed_context_ids', [])]})
            writer.writerow({'context_id': cid, 'stage': 'r2', 'scientific_decision': 'not_assessed_operational_error',
                             'error_types': '; '.join(types), 'human_notes': ''})
    return verify_partial_r2(destination)


def verify_partial_r2(destination):
    destination = Path(destination)
    coverage = campaign.read(destination / 'coverage_manifest.json', {})
    if coverage.get('coverage_status') != 'incomplete_operational_deferrals' or coverage.get('publication_allowed') is not False:
        raise RuntimeError('Missing explicit incomplete-coverage manifest.')
    for name, checksum in coverage['source_sha256'].items():
        if name not in SOURCE_FILES or campaign.file_hash(destination / 'source_snapshot' / name) != checksum:
            raise RuntimeError('Partial continuation source snapshot changed.')
    original, source_first, source_progress, first_rows, second_rows, missing, unresolved = validated_source(destination / 'source_snapshot')
    retained = set(first_rows) - missing
    if coverage['deferred_context_ids'] != sorted(missing):
        raise RuntimeError('Deferred contexts differ from validated source coverage.')
    candidate_packet = campaign.read(destination / 'candidates.json')
    if candidate_packet != projected_candidates(original, retained, coverage):
        raise RuntimeError('Projected source text, metadata or context set changed.')
    lineage = engine.validate_abstract_screen_lineage(destination)
    first_packet = campaign.read(destination / 'first_screen.json')
    second_packet = campaign.read(destination / 'second_screen.json')
    got_first = engine.validate_first_screen_packet(candidate_packet, first_packet)
    got_second = engine.validate_second_screen_packet(candidate_packet, first_packet, second_packet)
    if got_first != {cid: first_rows[cid] for cid in retained} or got_second != second_rows:
        raise RuntimeError('Previously accepted scientific records changed in the projection.')
    if first_packet.get('operational_coverage') != coverage or second_packet.get('operational_coverage') != coverage:
        raise RuntimeError('Derived packets lost their explicit incomplete-coverage label.')
    return coverage
