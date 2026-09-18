"""Native, source-preserving subsets for ready R3 work and common terminal results."""
from __future__ import annotations

import copy
import csv
import shutil
from collections import Counter
from pathlib import Path

from scripts import continue_incomplete_screening as partial
from scripts import run_nonmalignant_extension as campaign
from scripts import monthly_evidence_update as engine
from scripts import run_claude_gemini_parallel_review as comparison


def rows(packet):
    values = packet.get('results', list(packet.get('results_by_context', {}).values()))
    result = {row['context_id']: row for row in values}
    if len(result) != len(values):
        raise RuntimeError('Duplicate stage contexts cannot enter a projection.')
    return result


def full_text_rows(run, second):
    final = (run / 'full_text_review.json').exists()
    path = run / ('full_text_review.json' if final else 'full_text_review_progress.json')
    if not path.exists():
        return {}, None
    packet = campaign.read(path)
    if packet.get('source_second_screen_sha256') != campaign.file_hash(run / 'second_screen.json'):
        raise RuntimeError('Primary full-text source lineage changed.')
    validated = engine.validate_full_text_screen_packet(second, packet, progress=not final)
    required = engine.full_text_source_requirements(validated.values())
    identities = engine.full_text_source_identities(campaign.read(run / 'candidates.json'), validated.values())
    loaded = engine.full_text_source_manifest(run / 'full_text', required, expected_identities=identities)
    if loaded is None or any(packet['source_manifest'].get(key) != value for key, value in loaded[1].items()):
        raise RuntimeError('Accepted primary R3 source proof changed.')
    return validated, packet


def comparison_full_text_rows(run, r2_rows):
    directory = run / 'validation'
    final = (directory / 'gemini_r3_results.json').exists()
    path = directory / ('gemini_r3_results.json' if final else 'gemini_r3_progress.json')
    if not path.exists():
        return {}, {}
    packet = campaign.read(path)
    completed = rows(packet)
    routed = comparison._canonical_parallel_r3_routes(r2_rows.values())
    gated = {row['context_id']: row for row in routed if row['full_text_eligible']}
    comparison._validate_r3_progress_lineage(completed.values(), gated)
    manifest = campaign.read(directory / 'r3_source_manifest.json', {})
    if packet.get('source_manifest_digest') != comparison.stable_digest(manifest):
        raise RuntimeError('Comparison R3 source manifest changed.')
    comparison._validate_r3_source_proofs(completed.values(), manifest, exact_coverage=final)
    for pmcid in {row['pmcid'] for row in completed.values()}:
        if not campaign.read(directory / 'verified_pmc_sources' / pmcid / 'receipt.json', {}).get('receipt_digest'):
            raise RuntimeError('Read-only source validation cannot upgrade a legacy receipt.')
    comparison._revalidate_completed_r3_sources(directory, completed.values(), manifest)
    return completed, manifest


def ready_contexts(run, first_rows, second_rows, validation_rows, primary_third, validation_third, *, terminal):
    retained, holds = set(), {}
    exhausted_primary = {cid for item in campaign.read(run / 'full_text_review_errors.json', {}).get('failures', [])
        if item.get('status') == 'unresolved' for cid in (item.get('failed_context_ids') or item.get('context_ids') or [])}
    exhausted_validation = {cid for item in campaign.read(run / 'validation/screening_problem_ledger.json', {}).get('unresolved', [])
        if item.get('stage') == 'gemini_r3' for cid in item.get('context_ids', [])}
    candidates = campaign.read(run / 'candidates.json')
    identities = engine.full_text_source_identities(candidates,
        [row for row in second_rows.values() if row.get('eligibility') == 'INCLUDE' and row.get('needs_full_text') and row.get('pmcid')])
    source_ready = {}
    for cid, first in first_rows.items():
        if first['decision'] == 'FAIL':
            retained.add(cid)
            continue
        if cid not in validation_rows:
            holds[cid] = 'validation_r2_operationally_unresolved'
            continue
        primary, validation = second_rows[cid], validation_rows[cid]
        if cid in exhausted_primary and cid not in primary_third:
            holds[cid] = 'primary_r3_retry_exhausted'
            continue
        if cid in exhausted_validation and cid not in validation_third:
            holds[cid] = 'validation_r3_retry_exhausted'
            continue
        if primary.get('eligibility') == 'INCLUDE' and primary.get('needs_full_text') and primary.get('pmcid'):
            if terminal and cid not in primary_third:
                holds[cid] = 'primary_r3_operationally_unresolved'
                continue
            pmcid = str(primary['pmcid']).upper()
            if pmcid not in source_ready:
                source_ready[pmcid] = engine.full_text_source_manifest(run / 'full_text',
                    {pmcid: str(primary['pmid'])}, expected_identities={pmcid: identities[pmcid]}) is not None
            if not source_ready[pmcid]:
                holds[cid] = 'primary_r3_source_not_verified'
                continue
        if terminal and validation.get('full_text_eligible') and cid not in validation_third:
            holds[cid] = 'validation_r3_operationally_unresolved'
            continue
        retained.add(cid)
    return retained, holds


def abstract_subset(destination, candidates, first, second, retained, coverage):
    subset = partial.projected_candidates(candidates, retained, coverage)
    campaign.write(destination / 'candidates.json', subset, immutable=True)
    candidate_sha = campaign.file_hash(destination / 'candidates.json')
    first_rows = [copy.deepcopy(row) for row in first['results'] if row['context_id'] in retained]
    first_packet = copy.deepcopy(first)
    first_packet.update(results=first_rows, source_candidates_sha256=candidate_sha,
        input_digest=engine.stage_input_digest('first', first['model'], {'candidates_sha256': candidate_sha}),
        source_candidates=len(subset['articles']), source_contexts=len(retained),
        **{'pass': sum(row['decision'] == 'PASS' for row in first_rows), 'fail': sum(row['decision'] == 'FAIL' for row in first_rows)},
        usage=engine.empty_usage(first['model']), inherited_usage_sha256=campaign.digest(first['usage']), operational_coverage=coverage)
    engine.seal_stage_packet(first_packet, stage='first', results=first_rows, expected_context_ids=retained)
    engine.validate_first_screen_packet(subset, first_packet)
    campaign.write(destination / 'first_screen.json', first_packet, immutable=True)
    first_sha = campaign.file_hash(destination / 'first_screen.json')
    second_rows = [copy.deepcopy(row) for row in second['results'] if row['context_id'] in retained]
    second_packet = copy.deepcopy(second)
    second_packet.update(results=second_rows, source_candidates_sha256=candidate_sha, source_first_screen_sha256=first_sha,
        input_digest=engine.stage_input_digest('second', second['model'], {'candidates_sha256': candidate_sha, 'first_screen_sha256': first_sha}),
        source_first_screen_pass=len(second_rows), include=sum(row['eligibility'] == 'INCLUDE' for row in second_rows),
        exclude=sum(row['eligibility'] == 'EXCLUDE' for row in second_rows),
        needs_full_text=sum(row.get('needs_full_text') is True for row in second_rows),
        pmcid_full_text_candidates=sum(row.get('needs_full_text') is True and bool(row.get('pmcid')) for row in second_rows),
        usage=engine.empty_usage(second['model']), inherited_usage_sha256=campaign.digest(second['usage']), operational_coverage=coverage)
    engine.seal_stage_packet(second_packet, stage='second', results=second_rows, expected_context_ids={row['context_id'] for row in second_rows})
    engine.validate_second_screen_packet(subset, first_packet, second_packet)
    campaign.write(destination / 'second_screen.json', second_packet, immutable=True)
    engine.validate_abstract_screen_lineage(destination)
    return subset, first_packet, second_packet


def copy_source(source, target, proof):
    target.parent.mkdir(parents=True, exist_ok=True)
    sha = campaign.file_hash(source)
    if target.exists():
        if campaign.file_hash(target) != sha:
            raise RuntimeError('A projected source artifact already differs.')
    else:
        shutil.copy2(source, target)
    if campaign.file_hash(target) != sha or campaign.file_hash(source) != sha:
        raise RuntimeError('Source artifact changed during projection.')
    proof[str(target)] = sha


def primary_full_text_subset(source, destination, second, accepted, proof, *, terminal):
    gated = engine.expected_full_text_contexts(second)
    for pmcid in {str(row['pmcid']).upper() for row in gated.values()}:
        for path in (source / 'full_text').glob(pmcid + '.*'):
            if path.is_file():
                copy_source(path, destination / 'full_text' / path.name, proof)
    requirements = engine.full_text_source_requirements(gated.values())
    identities = engine.full_text_source_identities(campaign.read(destination / 'candidates.json'), gated.values())
    loaded = engine.full_text_source_manifest(destination / 'full_text', requirements, expected_identities=identities)
    if loaded is None:
        raise RuntimeError('The ready subset lacks an exact verified primary source.')
    manifest = loaded[1]
    accepted = {cid: copy.deepcopy(row) for cid, row in accepted.items() if cid in gated}
    complete = set(accepted) == set(gated)
    if terminal and not complete:
        raise RuntimeError('Terminal projection contains unreviewed primary R3 contexts.')
    second_sha = campaign.file_hash(destination / 'second_screen.json')
    packet = {'protocol_version': engine.SCREENING_PROTOCOL_VERSION, 'model': engine.configured_screening_model('full_text'),
        'source_second_screen_sha256': second_sha, 'source_manifest': manifest,
        'input_digest': engine.stage_input_digest('full_text', engine.configured_screening_model('full_text'),
            {'second_screen_sha256': second_sha, 'source_manifest': manifest}),
        'usage': engine.empty_usage(engine.configured_screening_model('full_text')),
        'contexts': len(accepted), 'pmc_articles': len(manifest),
        'llm_review_groups': len({(row['pmcid'], row['exposure']) for row in gated.values()
            if manifest[row['pmcid']]['status'] != engine.pdf_only_policy.STATUS}),
        'status_counts': dict(Counter(row['full_text_status'] for row in accepted.values())),
        'operational_coverage': campaign.read(destination / 'coverage_manifest.json'),
        'inherited_result_units': {cid: campaign.digest(row) for cid, row in accepted.items()}}
    packet['results' if complete else 'results_by_context'] = list(accepted.values()) if complete else accepted
    engine.seal_stage_packet(packet, stage='full_text', results=list(accepted.values()), expected_context_ids=gated, progress=not complete)
    engine.validate_full_text_screen_packet(second, packet, progress=not complete)
    campaign.write(destination / ('full_text_review.json' if complete else 'full_text_review_progress.json'), packet, immutable=True)


def validation_subset(source, destination, validation_rows, third_rows, third_manifest, proof):
    prepared = campaign.prepare_validation(destination, engine, comparison, engine, True)
    expected = {row['context_id'] for row in prepared['results']}
    second_rows = [copy.deepcopy(validation_rows[cid]) for cid in sorted(expected)]
    packet = {'schema_version': 2, 'track': 'claude', 'model': comparison.CLAUDE_R2_MODEL,
        'protocol_version': comparison.PROTOCOL_VERSION, 'status': 'complete',
        'source_first_input_digest': prepared['input_digest'], 'expected_contexts': len(expected),
        'completed_contexts': len(expected), 'results': second_rows,
        'inherited_result_units': {cid: campaign.digest(validation_rows[cid]) for cid in sorted(expected)},
        'operational_coverage': campaign.read(destination / 'coverage_manifest.json')}
    campaign.write(destination / 'validation/claude_r2_results.json', packet, immutable=True)
    campaign.write(destination / 'validation/screening_problem_ledger.json',
        {'schema_version': 1, 'unresolved_count': 0, 'unresolved': [], 'events': [],
         'inherited_errors_retained_in_source_snapshot': True}, immutable=True)
    if second_rows:
        _, routed = comparison._sealed_complete_r2_for_r3(destination / 'validation')
    else:
        routed = []
    gated = {row['context_id']: row for row in routed if row['full_text_eligible']}
    accepted = {cid: copy.deepcopy(row) for cid, row in third_rows.items() if cid in gated}
    used_pmcids = {row['pmcid'] for row in accepted.values()}
    manifest = {pmcid: third_manifest[pmcid] for pmcid in used_pmcids}
    for pmcid in used_pmcids:
        folder = source / 'validation/verified_pmc_sources' / pmcid
        for path in folder.rglob('*'):
            if path.is_file():
                copy_source(path, destination / 'validation/verified_pmc_sources' / pmcid / path.relative_to(folder), proof)
    comparison._validate_r3_progress_lineage(accepted.values(), gated)
    comparison._validate_r3_source_proofs(accepted.values(), manifest, exact_coverage=True)
    comparison._revalidate_completed_r3_sources(destination / 'validation', accepted.values(), manifest)
    complete = set(accepted) == set(gated)
    third = {'schema_version': 2, 'track': 'gemini', 'model': comparison.GEMINI_R3_MODEL,
        'protocol_version': comparison.PROTOCOL_VERSION, 'status': 'complete' if complete else 'partial',
        'known_gated_contexts': len(gated), 'completed_contexts': len(accepted),
        'source_manifest_digest': comparison.stable_digest(manifest), 'results': list(accepted.values()),
        **comparison._r3_lineage(packet, routed)}
    campaign.write(destination / 'validation/r3_source_manifest.json', manifest, immutable=True)
    campaign.write(destination / 'validation' / ('gemini_r3_results.json' if complete else 'gemini_r3_progress.json'), third, immutable=True)
    campaign.validate_validation_packets(destination, engine, comparison, engine, True, require_r3=complete)


def reconciliation_operational_holds(source):
    """Read only explicit failed adjudication contexts bound to native packets."""
    from scripts import nonmalignant_reconciliation as reconciliation
    source = Path(source)
    packet = campaign.read(source / 'reconciliation/combined_final_screening.json', {})
    primary, validation = campaign.normalized_packets(source, engine, comparison, engine, True)
    candidates = campaign.read(source / 'candidates.json')
    if (packet.get('sealed') is not False or
            packet.get('packet_digest') != reconciliation.digest({key: value for key, value in packet.items() if key != 'packet_digest'}) or
            packet.get('source_digest') != reconciliation.digest({'primary': primary, 'validation': validation, 'candidates': candidates})):
        raise RuntimeError('Operational adjudication holds require an intact incomplete native reconciliation.')
    errors = packet.get('operational_errors', [])
    held = {item['context_id'] for item in errors}
    pending = {row['context_id'] for row in packet['results'] if row.get('operational_pending')}
    if not held or len(held) != len(errors) or held != pending:
        raise RuntimeError('Operational adjudication holds differ from their explicit error ledger.')
    left, right = rows(primary), rows(validation)
    for row in packet['results']:
        cid = row['context_id']
        if cid not in held:
            continue
        pair = (reconciliation.classification(left[cid]), reconciliation.classification(right[cid]))
        if (reconciliation.MATRIX[pair][1] != 'astra' or row.get('final_status') is not None or
                row.get('pool') or row.get('display')):
            raise RuntimeError('An operational hold cannot remove a completed scientific decision.')
    return {cid: 'astra_operationally_unresolved' for cid in sorted(held)}


def prepare_subset(source, destination, *, terminal=False, reconciliation_errors=False):
    """Project proved rows and sources; terminal=False leaves ready R3 work queued.

    The caller holds both source and destination process locks and has configured
    the existing nonmalignant campaign. This function makes no network calls.
    """
    from scripts import comparison_checkpoint_proof
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if not destination.is_relative_to(source / 'operational_continuations'):
        raise RuntimeError('Ready/terminal subsets require an isolated operational_continuations directory.')
    if (destination / 'projection_receipt.json').exists():
        verify_projection(destination)
        return campaign.read(destination / 'coverage_manifest.json')
    adjudication_holds = reconciliation_operational_holds(source) if reconciliation_errors else {}
    if adjudication_holds and not terminal:
        raise RuntimeError('Adjudication holds require a common terminal projection.')
    lineage = engine.validate_abstract_screen_lineage(source)
    candidates, first, second = (lineage[key] for key in ('candidates_packet', 'first_packet', 'second_packet'))
    first_rows, second_rows = rows(first), rows(second)
    if (source / 'projection_receipt.json').exists():
        # This child's R2 rows were inherited without new model calls. Its
        # digest-bound ancestor snapshot contains the original request proofs.
        verify_projection(source)
        inherited_validation = rows(campaign.read(source / 'validation/claude_r2_results.json'))
        accepted_proof = {'accepted_rows': inherited_validation, 'competing_context_ids': []}
    else:
        accepted_proof = comparison_checkpoint_proof.audit_r2(source / 'validation')
    validation_rows = accepted_proof['accepted_rows']
    source_progress = campaign.read(source / 'validation/claude_r2_results.json') or campaign.read(source / 'validation/claude_r2_progress.json', {})
    checkpoint_rows = rows(source_progress)
    for cid, row in validation_rows.items():
        if checkpoint_rows.get(cid) != row:
            raise RuntimeError('Accepted comparison cache differs from its checkpoint: ' + cid)
    primary_third, _ = full_text_rows(source, second)
    validation_third, third_manifest = comparison_full_text_rows(source, validation_rows)
    checkpoint_third = dict(validation_third)
    third_proof = comparison_checkpoint_proof.audit_r3(source / 'validation', validation_rows)
    proved_third = dict(third_proof['accepted_rows'])
    if (source / 'projection_receipt.json').exists():
        inherited_third = campaign.read(source / 'source_snapshot/validation/gemini_r3_results.json') or campaign.read(
            source / 'source_snapshot/validation/gemini_r3_progress.json', {})
        for cid, row in rows(inherited_third).items():
            if cid not in checkpoint_third:
                continue
            if cid in proved_third and proved_third[cid] != row:
                third_proof['competing_context_ids'].append(cid)
            else:
                proved_third[cid] = row
    for cid in third_proof['competing_context_ids']:
        proved_third.pop(cid, None)
    for cid, row in proved_third.items():
        if checkpoint_third.get(cid) != row:
            raise RuntimeError('Accepted Gemini response differs from its saved checkpoint: ' + cid)
    validation_third = proved_third
    retained, holds = ready_contexts(source, first_rows, second_rows, validation_rows, primary_third,
                                     validation_third, terminal=terminal)
    for cid in accepted_proof['competing_context_ids']:
        retained.discard(cid)
        holds[cid] = 'competing_valid_model_responses_require_source_adjudication'
    for cid in set(checkpoint_third) - set(validation_third):
        retained.discard(cid)
        holds[cid] = 'validation_r3_response_proof_or_competing_response_hold'
    for cid, reason in adjudication_holds.items():
        retained.discard(cid)
        holds[cid] = reason
    if not retained:
        raise RuntimeError('No source-verified contexts are ready for this projection.')
    inherited = campaign.read(source / 'coverage_manifest.json', {})
    deferred = sorted(set(inherited.get('deferred_context_ids', [])) | set(holds))
    coverage = {'schema_version': 1, 'campaign': campaign.RUN_NAME,
        'coverage_status': 'incomplete_operational_deferrals', 'campaign_complete': False,
        'publication_allowed': False, 'projection_mode': 'common_terminal' if terminal else 'source_ready_r3',
        'original_contexts': inherited.get('original_contexts', len(first_rows)),
        'completed_r1_contexts': inherited.get('completed_r1_contexts', len(first_rows)),
        'source_contexts': len(first_rows), 'retained_contexts': len(retained),
        'deferred_contexts': len(deferred), 'deferred_context_ids': deferred,
        'additional_holds': holds, 'source_coverage_sha256': campaign.file_hash(source / 'coverage_manifest.json') if inherited else None,
        'accepted_r1_rows_digest': campaign.digest({cid: first_rows[cid] for cid in sorted(retained)}),
        'accepted_r2_rows_digest': campaign.digest({cid: second_rows[cid] for cid in sorted(retained & set(second_rows))}),
        'accepted_validation_r2_rows_digest': campaign.digest({cid: validation_rows[cid] for cid in sorted(retained & set(validation_rows))}),
        'scientific_decisions_invented': 0}
    snapshot_proof = {}
    source_names = ['campaign_manifest.json', 'coverage_manifest.json', 'projection_receipt.json', 'candidates.json', 'first_screen.json',
        'second_screen.json', 'full_text_review.json', 'full_text_review_progress.json', 'full_text_review_errors.json',
        'full_text_retrieval_failures.json', 'operational_errors_for_later.csv',
        'validation/r1_pass_candidates.json', 'validation/r1_pass_packet.json', 'validation/r1_precedence_manifest.json',
        'validation/r2_input_candidates.json', 'validation/r2_official_metadata_repair.json',
        'validation/claude_r2_results.json', 'validation/claude_r2_progress.json',
        'validation/gemini_r3_results.json', 'validation/gemini_r3_progress.json', 'validation/r3_source_manifest.json',
        'validation/screening_problem_ledger.json', 'validation/gateway_receipts.json', 'validation/unknown_billing_receipts.json']
    if adjudication_holds:
        source_names.extend(['reconciliation/combined_final_screening.json', 'reconciliation/reconciliation_inputs.json',
                             'reconciliation/operational_errors.json', 'reconciliation/human_review.csv'])
    for name in source_names:
        path = source / name
        if path.is_file():
            copy_source(path, destination / 'source_snapshot' / name, snapshot_proof)
    for path in (source / 'validation/model_response_cache').glob('*/*.json'):
        copy_source(path, destination / 'source_snapshot/validation/model_response_cache' / path.relative_to(source / 'validation/model_response_cache'), snapshot_proof)
    campaign.write(destination / 'campaign_manifest.json', campaign.read(source / 'campaign_manifest.json'), immutable=True)
    campaign.write(destination / 'coverage_manifest.json', coverage, immutable=True)
    _, _, derived_second = abstract_subset(destination, candidates, first, second, retained, coverage)
    source_proof = {}
    primary_full_text_subset(source, destination, derived_second, primary_third, source_proof, terminal=terminal)
    validation_subset(source, destination, validation_rows, validation_third, third_manifest, source_proof)
    proof = {'schema_version': 1, 'source_path': str(source), 'terminal': terminal,
        'coverage_sha256': campaign.file_hash(destination / 'coverage_manifest.json'),
        'source_snapshot_sha256': snapshot_proof, 'raw_source_sha256': source_proof,
        'accepted_r1_rows': coverage['accepted_r1_rows_digest'], 'accepted_r2_rows': coverage['accepted_r2_rows_digest'],
        'accepted_validation_r2_rows': coverage['accepted_validation_r2_rows_digest'],
        'accepted_primary_r3_rows': campaign.digest({cid: primary_third[cid] for cid in sorted(retained & set(primary_third))}),
        'accepted_validation_r3_rows': campaign.digest({cid: validation_third[cid] for cid in sorted(retained & set(validation_third))})}
    proof['receipt_digest'] = campaign.digest(proof)
    campaign.write(destination / 'projection_receipt.json', proof, immutable=True)
    with (destination / 'operational_errors_for_later.csv').open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=['context_id', 'stage', 'scientific_decision', 'human_notes'])
        writer.writeheader()
        for cid in deferred:
            writer.writerow({'context_id': cid, 'stage': holds.get(cid, 'inherited_operational_deferral'),
                'scientific_decision': 'not_assessed_operational_error', 'human_notes': ''})
    verify_projection(destination)
    return coverage


def verify_projection(destination):
    destination = Path(destination).resolve()
    receipt = campaign.read(destination / 'projection_receipt.json')
    if receipt['receipt_digest'] != campaign.digest({key: value for key, value in receipt.items() if key != 'receipt_digest'}):
        raise RuntimeError('Projection receipt digest changed.')
    if campaign.file_hash(destination / 'coverage_manifest.json') != receipt['coverage_sha256']:
        raise RuntimeError('Projection coverage manifest changed.')
    for collection in ('source_snapshot_sha256', 'raw_source_sha256'):
        for name, sha in receipt[collection].items():
            path = Path(name).resolve()
            if not path.is_relative_to(destination) or campaign.file_hash(path) != sha:
                raise RuntimeError('Projection snapshot/source proof changed.')
    lineage = engine.validate_abstract_screen_lineage(destination)
    first, second = lineage['first_packet'], lineage['second_packet']
    if campaign.digest(rows(first)) != receipt['accepted_r1_rows'] or campaign.digest(rows(second)) != receipt['accepted_r2_rows']:
        raise RuntimeError('Projected primary scientific rows changed.')
    validation = campaign.read(destination / 'validation/claude_r2_results.json')
    if campaign.digest(rows(validation)) != receipt['accepted_validation_r2_rows']:
        raise RuntimeError('Projected comparison scientific rows changed.')
    primary_third, _ = full_text_rows(destination, second)
    third, _ = comparison_full_text_rows(destination, rows(validation))
    # These receipts seal the inherited prefix; later legitimate R3 additions
    # are checked by native lineage and must not modify any inherited row.
    snapshot = destination / 'source_snapshot'
    for packet_names, actual, key in (
        (('full_text_review.json', 'full_text_review_progress.json'), primary_third, 'accepted_primary_r3_rows'),
        (('validation/gemini_r3_results.json', 'validation/gemini_r3_progress.json'), third, 'accepted_validation_r3_rows')):
        original = campaign.read(snapshot / packet_names[0]) or campaign.read(snapshot / packet_names[1], {})
        inherited = {cid: row for cid, row in rows(original).items() if cid in rows(first)}
        if campaign.digest(inherited) != receipt[key] or any(actual.get(cid) != row for cid, row in inherited.items()):
            raise RuntimeError('An inherited full-text scientific row changed.')
    return campaign.read(destination / 'coverage_manifest.json')
