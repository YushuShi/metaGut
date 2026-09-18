"""Read-only accounting of real journaled requests, distinct from error events."""
from __future__ import annotations

from collections import defaultdict
import hashlib
import json
from pathlib import Path

from scripts.local_retry_policy import RetryLedger


def primary_bindings(engine, second_packet, source_texts):
    """Reproduce the native request identity; unmatched units stay unproved."""
    groups = defaultdict(list)
    for row in second_packet['results']:
        if row.get('eligibility') == 'INCLUDE' and row.get('needs_full_text') and row.get('pmcid') in source_texts:
            groups[(row['pmcid'], row['exposure'])].append(row)
    bindings = {}
    for (pmcid, exposure), rows in groups.items():
        compact = [{'context_id': row['context_id'], 'pmid': row['pmid'], 'pmcid': row['pmcid'],
            'title': row['title'], 'exposure': row['exposure'], 'cancer': row['cancer'], 'outcome': 'Incidence',
            'abstract_screen_reason': row['reason'], 'reclassification_roles': row.get('reclassification_roles') or [],
            'approved_target_for_sources': row.get('approved_target_for_sources') or [],
            'classification_instruction': row.get('classification_instruction') or '',
            'r2_estimate_identity_digest': engine.estimate_identity_digest(row.get('extraction') or {}),
            'r2_extraction': row.get('extraction') or {}} for row in rows]
        prompt = (engine.FULL_TEXT_INSTRUCTIONS + engine.RECLASSIFICATION_ROLE_INSTRUCTIONS + '\n\nCONTEXTS:\n'
            + json.dumps(compact, ensure_ascii=False, separators=(',', ':')) + '\n\nFULL ARTICLE TEXT:\n'
            + source_texts[pmcid][:180000])
        identity = {'kind': 'primary_model', 'stage': 'full_text', 'model': engine.configured_screening_model('full_text'),
            'prompt_sha256': hashlib.sha256((engine.FULL_TEXT_SYSTEM + '\n' + prompt).encode()).hexdigest()}
        key = RetryLedger(Path('/unused')).key(identity)
        for row in rows:
            bindings[row['context_id']] = (key, identity)
    return bindings


def index_attempts(ledger, bindings, *, pre_capture=None, raw_receipt_counts=None):
    values = defaultdict(dict)
    units = ledger.get('units', {})
    for cid, (key, identity) in bindings.items():
        row = units.get(key)
        if row is None:
            continue
        if row.get('identity') != identity:
            raise RuntimeError('A primary dispatch key does not bind the reconstructed native request.')
        values[cid].update(primary_r3_dispatch_attempts=row['attempts'],
            primary_r3_pre_capture_dispatch_attempts=(pre_capture or {}).get('units', {}).get(key, {}).get('attempts', 0),
            primary_r3_raw_response_receipts=(raw_receipt_counts or {}).get(key, 0),
            primary_r3_request_unit_key=key)
    for key, row in units.items():
        identity = row.get('identity', {})
        if identity.get('kind') != 'comparison_model':
            continue
        stage = identity.get('stage')
        column = {'claude_r2': 'validation_r2_shared_batch_dispatch_attempts',
                  'gemini_r3': 'validation_r3_shared_batch_dispatch_attempts'}.get(stage)
        if column:
            for cid in identity.get('context_ids', []):
                values[cid][column] = values[cid].get(column, 0) + row['attempts']
    return dict(values)


def verified_raw_counts(directory, file_hashes):
    result = defaultdict(int)
    for path in sorted(Path(directory).glob('*/*.receipt.json')):
        receipt_bytes = path.read_bytes()
        receipt = json.loads(receipt_bytes)
        request = path.with_name(path.name.replace('.receipt.json', '.request.json'))
        response = path.with_name(path.name.replace('.receipt.json', '.response.json'))
        request_bytes, response_bytes = request.read_bytes(), response.read_bytes()
        if (receipt.get('status') != 'raw_response_durably_saved_before_parsing'
                or receipt.get('request_sha256') != hashlib.sha256(request_bytes).hexdigest()
                or receipt.get('response_sha256') != hashlib.sha256(response_bytes).hexdigest()):
            raise RuntimeError('A retained primary response lost its exact request/response proof.')
        request_packet = json.loads(request_bytes)
        key = RetryLedger(Path('/unused')).key(request_packet['identity'])
        if key != path.parent.name:
            raise RuntimeError('A raw response was moved to a different request unit.')
        for source, data in ((path, receipt_bytes), (request, request_bytes), (response, response_bytes)):
            file_hashes[str(source)] = hashlib.sha256(data).hexdigest()
        result[key] += 1
    return dict(result)


def primary_error_events(packets):
    """Deduplicate copied native events; request attempts are a separate measure."""
    events = defaultdict(set)
    reasons = defaultdict(set)
    for packet in packets:
        for row in packet.get('failures', []):
            event = hashlib.sha256(json.dumps(row, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            for cid in row.get('failed_context_ids') or row.get('context_ids') or []:
                events[cid].add(event)
                if row.get('error'):
                    reasons[cid].add(row['error'])
    return {cid: {'native_primary_error_events': len(values),
        'native_primary_error_reasons': ' | '.join(sorted(reasons[cid]))} for cid, values in events.items()}


def collect(campaign_root, file_hashes):
    from scripts import run_nonmalignant_extension as campaign
    initial = Path(campaign_root) / 'operational_continuations/r2_completed_subset_2026-09-14'
    ready = initial / 'operational_continuations/source_ready_r3_2026-09-14'
    boundary = ready / 'primary_capture_boundary_2026-09-14'
    def read(path):
        data = path.read_bytes()
        file_hashes[str(path)] = hashlib.sha256(data).hexdigest()
        return json.loads(data)
    ledger = read(initial / 'local_request_attempts_2026-09-14.json')
    earlier = read(boundary / 'local_request_attempts_2026-09-14.json')
    second = read(ready / 'second_screen.json')
    candidates = read(ready / 'candidates.json')
    read(ready / 'campaign_manifest.json')
    engine, _, _, _ = campaign.configure_campaign(ready, campaign.DEFAULT_END)
    expected = engine.expected_full_text_contexts(second)
    for pmcid in engine.full_text_source_requirements(expected.values()):
        for path in (ready / 'full_text').glob(pmcid + '.*'):
            if path.is_file():
                file_hashes[str(path)] = campaign.file_hash(path)
    loaded = engine.full_text_source_manifest(ready / 'full_text',
        engine.full_text_source_requirements(expected.values()),
        expected_identities=engine.full_text_source_identities(candidates, expected.values()))
    if loaded is None:
        raise RuntimeError('Primary attempt accounting requires the exact verified source texts.')
    bindings = primary_bindings(engine, second, loaded[0])
    raw_counts = verified_raw_counts(initial / 'local_primary_response_receipts', file_hashes)
    records = index_attempts(ledger, bindings, pre_capture=earlier, raw_receipt_counts=raw_counts)
    primary_keys = {key for key, row in ledger['units'].items() if row['identity'].get('kind') == 'primary_model'}
    proved_keys = {row['primary_r3_request_unit_key'] for row in records.values() if 'primary_r3_request_unit_key' in row}
    if primary_keys != proved_keys:
        raise RuntimeError('Some primary dispatch attempts lack an exact source/context binding.')
    events = primary_error_events([read(ready / 'full_text_review_errors.json'), read(boundary / 'full_text_review_errors.json')])
    for cid, values in events.items():
        records.setdefault(cid, {}).update(values)
    second_events = primary_error_events([read(Path(campaign_root) / 'second_screen_errors.json')])
    for cid, values in second_events.items():
        records.setdefault(cid, {}).update(native_primary_r2_error_events=values['native_primary_error_events'],
            native_primary_r2_error_reasons=values['native_primary_error_reasons'])
    return records, {'primary_r3_actual_dispatch_attempts': sum(ledger['units'][key]['attempts'] for key in primary_keys),
        'pre_capture_primary_dispatch_attempts_without_raw_response': sum(row['attempts'] for row in earlier['units'].values()
            if row['identity'].get('kind') == 'primary_model'),
        'post_capture_primary_raw_response_receipts': sum(raw_counts.values()),
        'source_request_counts': 'unknown unless independently proved; never inferred from native error events',
        'shared_batch_counts': 'A comparison request may cover several contexts; per-context counts must not be summed as billing calls.'}


def astra_counts(reconciliation, context_ids, file_hashes):
    from scripts import nonmalignant_reconciliation as protocol
    values = {}
    for cid in context_ids:
        counts = {}
        for stage in ('abstract', 'full_text', 'source'):
            attempts = list((Path(reconciliation) / 'astra' / protocol.digest(cid) / stage).glob('*/attempt-*.json'))
            for path in attempts:
                raw = path.read_bytes()
                value = json.loads(raw)
                if value.get('request_digest') != protocol.digest(value.get('request')) or path.parent.name != value['request_digest']:
                    raise RuntimeError('An Astra/source operation lost its request digest.')
                file_hashes[str(path)] = hashlib.sha256(raw).hexdigest()
            counts['astra_' + stage + '_operation_attempts'] = len(attempts)
            counts['astra_' + stage + '_pending_unknown_outcome'] = sum(json.loads(path.read_text()).get('status') == 'pending' for path in attempts)
        values[cid] = counts
    return values
