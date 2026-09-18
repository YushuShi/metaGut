"""Prepare source-bound review tables without altering any scientific decisions.

This analysis step emits JSON for the local spreadsheet authoring tool. Human
inputs are keyed by context ID and kept separate from immutable source fields.
"""
from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import run_nonmalignant_extension as campaign
from scripts import nonmalignant_reconciliation as protocol
from scripts import review_attempt_accounting as accounting
from scripts.screening_contract import ESTIMATE_BUNDLE_FIELDS

HUMAN = ('human_decision', 'reviewer', 'comment', 'human_review_decision', 'human_review_notes')
MEASURES = ('effect_type', 'effect_size', 'ci_lower', 'ci_upper', 'standard_error', 'p_value', 'total_n', 'cases')


def csv_rows(path):
    if not path.exists():
        return [], []
    with path.open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream)
        return list(reader), list(reader.fieldnames or [])


def quantities(record):
    values = [record.get('extraction')] + list(record.get('additional_extractions') or [])
    bundles = [{key: value.get(key) for key in ESTIMATE_BUNDLE_FIELDS} for value in values if isinstance(value, dict)]
    return sorted((bundle for bundle in bundles if any(value is not None and value != '' for value in bundle.values())), key=protocol.digest)


def jbi_values(record):
    value = record.get('jbi')
    selected = {key: value.get(key) for key in ('checklist_type', 'answers', 'score_percent', 'grade')} if isinstance(value, dict) else {}
    return selected if any(item not in (None, '', {}) for item in selected.values()) else None


def discrepancy_types(record):
    pair, statuses = record['pipeline_records'], record['pipeline_statuses']
    found = []
    if statuses['chatgpt'] != statuses['validation']:
        found.append('classification')
    if quantities(pair['chatgpt']) != quantities(pair['validation']):
        found.append('quantitative_estimate')
    if jbi_values(pair['chatgpt']) != jbi_values(pair['validation']):
        found.append('jbi_assessment')
    return found


def preserve_humans(rows, native_rows, previous_rows):
    sources = []
    for values in (native_rows, previous_rows):
        index = {row['context_id']: row for row in values}
        if len(index) != len(values):
            raise RuntimeError('Reviewer inputs contain duplicate context IDs.')
        sources.append(index)
    for row in rows:
        for field in HUMAN:
            row.setdefault(field, '')
            for index in sources:
                saved = index.get(row['context_id'], {})
                if field in saved and saved[field] != '':
                    row[field] = saved[field]
    return rows


def reviewed_decision(result, root, hashes):
    audit = result['reconciliation']
    stages, receipts = {}, {}
    for reference in audit.get('receipts', []):
        path = Path(reference['path']).resolve()
        if not path.is_relative_to(root.resolve()):
            raise RuntimeError('Adjudication receipt is outside the local campaign.')
        value = campaign.read(path)
        if (value.get('status') != 'complete' or protocol.digest(value.get('request')) != reference['request_digest'] or
                protocol.digest(value.get('response')) != reference['response_digest'] or
                value['request_digest'] != reference['request_digest'] or value['response_digest'] != reference['response_digest']):
            raise RuntimeError('Adjudication receipt does not reproduce its source hashes.')
        hashes[str(path)] = receipts[str(path)] = campaign.file_hash(path)
        stage = value['request'].get('stage')
        if stage in ('abstract', 'full_text'):
            if stage in stages or value['request']['article']['context_id'] != result['context_id']:
                raise RuntimeError('Adjudication request has duplicate or wrong context lineage.')
            if protocol._validate_decision(value['response'], value['request']) != audit.get('astra_' + stage):
                raise RuntimeError('Saved Astra recommendation differs from its validated raw receipt.')
            stages[stage] = value
    stage = 'full_text' if 'full_text' in stages else 'abstract' if 'abstract' in stages else ''
    value = stages.get(stage, {})
    request = value.get('request', {})
    recommendation = audit.get('astra_' + stage) or {}
    text = request.get('full_text')
    source_hash = (hashlib.sha256(text.encode()).hexdigest() if text is not None else protocol.digest({
        key: request['article'].get(key, '') for key in ('title', 'abstract')}) if request else '')
    return {'astra_recommendation': recommendation.get('decision', ''),
        'astra_confidence': recommendation.get('confidence', ''), 'astra_stage': stage,
        'astra_reason': recommendation.get('reason', ''), 'astra_evidence_quote': recommendation.get('evidence_quote', ''),
        'astra_selected_pipeline': recommendation.get('selected_pipeline') or '',
        'reviewed_source_scope': request.get('source_scope', ''), 'reviewed_source_sha256': source_hash,
        'reviewed_source_hash_definition': ('UTF-8 full_text bytes' if text is not None else 'native canonical JSON of title and abstract') if request else '',
        'selected_request_digest': value.get('request_digest', ''), 'selected_response_digest': value.get('response_digest', ''),
        'all_astra_receipt_paths_json': json.dumps(list(receipts), ensure_ascii=False),
        'all_astra_receipt_file_sha256_json': json.dumps(receipts, ensure_ascii=False, sort_keys=True)}


def review_row(result, root, packet_path, hashes):
    kinds = discrepancy_types(result)
    pair = result['pipeline_records']
    if result.get('operational_pending'):
        status, resolution = 'operationally_deferred', 'No final scientific decision; see separate operational error table.'
    elif result.get('manual_review_pending'):
        status, resolution = 'human_review_pending', 'Native Astra review remains scientifically uncertain.'
    elif result.get('final_decision_source', '').startswith('astra_'):
        status, resolution = 'native_astra_adjudicated', 'Native Astra classification decision; intact selected pipeline record retained.'
    elif 'classification' in kinds:
        status, resolution = 'deterministic_resolution', 'Native deterministic classification rule; no Astra request.'
    else:
        status, resolution = 'not_adjudicated_by_native_policy', 'Native primary retained for agreed classification.'
    row = {key: result.get(key) or '' for key in ('context_id', 'pmid', 'title', 'exposure', 'disease')}
    row.update(discrepancy_types=';'.join(kinds), review_status=status,
        primary_chatgpt_decision=result['pipeline_statuses']['chatgpt'],
        validation_claude_gemini_decision=result['pipeline_statuses']['validation'],
        final_classification=result.get('final_classification') or '', final_decision_source=result['final_decision_source'],
        resolution=resolution, quantitative_adjudication='Not independently adjudicated; existing native pooling policy is unchanged.',
        human_decision='', reviewer='', comment='', human_review_decision='', human_review_notes='')
    row.update(reviewed_decision(result, root, hashes))
    for label, record in (('primary', pair['chatgpt']), ('validation', pair['validation'])):
        extraction = record.get('extraction') or {}
        for key in MEASURES:
            row[label + '_' + key] = extraction.get(key) if extraction.get(key) is not None else ''
        row[label + '_jbi_grade'] = (record.get('jbi') or {}).get('grade', '')
        row[label + '_extraction_json'] = json.dumps(record.get('extraction'), ensure_ascii=False, sort_keys=True)
        row[label + '_additional_extractions_json'] = json.dumps(record.get('additional_extractions') or [], ensure_ascii=False, sort_keys=True)
        row[label + '_jbi_json'] = json.dumps(record.get('jbi'), ensure_ascii=False, sort_keys=True)
        row[label + '_record_digest'] = protocol.digest(record)
    native_human = protocol._human_row(result)
    row.update({key: value for key, value in native_human.items() if key not in row})
    row.update(source_binding_digest=result['reconciliation']['source_digest'],
        source_final_packet_file=str(packet_path), source_final_packet_sha256=hashes[str(packet_path)],
        pubmed_url=result.get('pubmed_url') or f"https://pubmed.ncbi.nlm.nih.gov/{result['pmid']}/",
        native_pooling_eligible=result.get('pool') is True,
        campaign_screening_complete=False)
    return row


def prepare(run, output, intermediate):
    run, output = Path(run).resolve(), Path(output).resolve()
    root = campaign.ROOT / 'data/monthly_updates' / campaign.RUN_NAME
    if not run.is_relative_to(root / 'operational_continuations') or not output.is_relative_to(campaign.ROOT / 'outputs/local_completion_2026-09-14'):
        raise RuntimeError('Review tables require the isolated active campaign and editable local completion outputs.')
    packet_path = run / 'reconciliation/combined_final_screening.json'
    packet = campaign.read(packet_path)
    if packet.get('packet_digest') != protocol.digest({key: value for key, value in packet.items() if key != 'packet_digest'}):
        raise RuntimeError('Reconciliation packet digest changed.')
    hashes = {str(packet_path): campaign.file_hash(packet_path)}
    inputs = {}
    for key, filename in (('primary', 'chatgpt_final_packet.json'), ('validation', 'validation_final_packet.json'), ('candidates', 'candidates.json')):
        path = run / filename
        inputs[key] = campaign.read(path)
        hashes[str(path)] = campaign.file_hash(path)
    if packet.get('source_digest') != protocol.digest(inputs):
        raise RuntimeError('Review packet is not bound to its exact original paired input packets.')
    native_path = run / 'reconciliation/human_review.csv'
    native_human, human_columns = csv_rows(native_path)
    if {row['context_id'] for row in native_human} != {row['context_id'] for row in packet['results'] if row.get('manual_review_pending')}:
        raise RuntimeError('The human review table does not match the native unresolved scientific rows.')
    if native_path.exists():
        hashes[str(native_path)] = campaign.file_hash(native_path)
    source_rows = [row for row in packet['results'] if discrepancy_types(row)]
    rows = [review_row(row, root, packet_path, hashes) for row in sorted(source_rows, key=lambda row: row['context_id'])]
    for row in rows:
        row['source_packet_sealed'] = packet.get('sealed') is True
    all_path, human_path, error_path = (output / name for name in (
        'metaGut_all_active_disagreements.csv', 'metaGut_human_review.csv', 'metaGut_operational_errors.csv'))
    preserve_humans(rows, native_human, csv_rows(all_path)[0])
    humans = copy.deepcopy(native_human)
    preserve_humans(humans, native_human, csv_rows(human_path)[0])
    for row in humans:
        row.update(source_packet_sha256=hashes[str(packet_path)], source_native_human_csv_sha256=hashes.get(str(native_path), ''))
    coverage = campaign.read(run / 'coverage_manifest.json')
    coverage_path = run / 'coverage_manifest.json'
    hashes[str(coverage_path)] = campaign.file_hash(coverage_path)
    hold_reasons = {}
    parent = run
    while parent.is_relative_to(root):
        value = campaign.read(parent / 'coverage_manifest.json', {})
        for cid, reason in value.get('additional_holds', {}).items():
            hold_reasons.setdefault(cid, reason)
        lineage = campaign.read(parent / 'projection_receipt.json', {})
        source = lineage.get('source_path')
        if not source or Path(source).resolve() == parent:
            break
        parent = Path(source).resolve()
    errors = []
    operational = {item['context_id']: item for item in packet.get('operational_errors', [])}
    error_ids = sorted(set(coverage['deferred_context_ids']) | set(operational))
    attempt_rows, attempt_summary = accounting.collect(root, hashes)
    astra_attempts = accounting.astra_counts(run / 'reconciliation', error_ids, hashes)
    attempt_columns = ('primary_r3_dispatch_attempts', 'primary_r3_pre_capture_dispatch_attempts',
        'primary_r3_raw_response_receipts', 'primary_r3_request_unit_key',
        'validation_r2_shared_batch_dispatch_attempts', 'validation_r3_shared_batch_dispatch_attempts',
        'native_primary_error_events', 'native_primary_error_reasons',
        'native_primary_r2_error_events', 'native_primary_r2_error_reasons')
    for cid in error_ids:
        pmid, exposure, disease = cid.split('|', 2)
        errors.append({'context_id': cid, 'pmid': pmid, 'exposure': exposure, 'disease': disease,
            **{column: attempt_rows.get(cid, {}).get(column, '') for column in attempt_columns},
            **astra_attempts[cid], 'maximum_requests_per_operation': 2,
            'source_http_dispatch_attempts': '', 'source_http_dispatch_count_status': 'unknown_not_inferred_from_error_events',
            'request_count_note': 'Dispatch counts come from the durable request journal; native error events are separate. Blank counts are unproved or inapplicable. Comparison calls may cover a shared batch.',
            'review_status': 'operational_or_competing_response_hold',
            'reason': hold_reasons.get(cid, 'astra_operationally_unresolved' if cid in operational else 'inherited_operational_deferral'),
            'error_type': operational.get(cid, {}).get('error_type', ''), 'scientific_decision': '',
            'original_candidate_contexts': coverage['original_contexts'], 'source_coverage_sha256': hashes[str(coverage_path)],
            'source_packet_sha256': hashes[str(packet_path)], 'pubmed_url': f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/'})
    preserve_humans(errors, [], csv_rows(error_path)[0])
    for name, sha in hashes.items():
        if campaign.file_hash(Path(name)) != sha:
            raise RuntimeError('A source artifact changed while preparing reviewer tables.')
    def table(name, path, values, default_columns):
        return {'name': name, 'output_path': str(path), 'columns': list(values[0]) if values else default_columns, 'rows': values}
    payload = {'schema_version': 1, 'campaign': campaign.RUN_NAME,
        'source_files_sha256': hashes, 'source_packet_digest': packet['packet_digest'],
        'source_screening_coverage': coverage, 'scientific_decisions_changed': 0, 'model_calls': 0,
        'attempt_accounting': attempt_summary,
        'tables': [table('Disagreements', all_path, rows, ['context_id', 'discrepancy_types', *HUMAN]),
            table('Human review', human_path, humans, list(dict.fromkeys(human_columns + list(HUMAN) + ['source_packet_sha256', 'source_native_human_csv_sha256']))),
            table('Operational errors', error_path, errors, ['context_id', 'reason', 'scientific_decision', *HUMAN])]}
    campaign.write(Path(intermediate), payload)
    return payload


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--intermediate', type=Path, required=True)
    args = parser.parse_args(argv)
    value = prepare(args.run, args.output, args.intermediate)
    print(json.dumps({'tables': {table['name']: len(table['rows']) for table in value['tables']}, 'source_files_verified': len(value['source_files_sha256'])}))


if __name__ == '__main__':
    main()
