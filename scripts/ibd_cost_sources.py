"""Read immutable/native IBD billing evidence without counting copied calls twice."""
from __future__ import annotations

import copy
import ast
import hashlib
import json
import os
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

from scripts.screening_contract import digest_json


_PRIMARY_STAGES = {
    'r1': 'first_screen', 'r2': 'second_screen', 'r3': 'full_text_review',
}
_TOKEN_FIELDS = ('input_tokens', 'cached_input_tokens', 'output_tokens',
                 'reasoning_tokens', 'cache_write_tokens', 'cache_write_12h_tokens')
_NATIVE_TRANSPORT_ERROR = re.compile(
    r'^Gateway (?P<stage>first|second|full_text) error: exposure=(?P<exposure>.*?); '
    r'model=(?P<model>[^;]+); attempt=(?P<attempt>\d+)/(?P<max_attempts>\d+); '
    r'elapsed=(?P<elapsed>\d+(?:\.\d+)?)s; '
    r'(?P<error_type>APITimeoutError|APIConnectionError):'
)


def _read(path):
    value = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise RuntimeError('Billing source must contain an object: ' + Path(path).name)
    return value


def _money(value):
    if value is None or value == '':
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise RuntimeError('Billing source contains an invalid USD amount') from exc
    if isinstance(value, bool) or not amount.is_finite() or amount < 0:
        raise RuntimeError('Billing source contains an invalid USD amount')
    return float(amount)


def _tokens(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RuntimeError('Billing source contains invalid token counts')
    return value


def _label(path, run):
    try:
        return str(Path(path).resolve().relative_to(run))
    except ValueError:
        return str(Path(path).resolve())


def _identity(parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


def _primary_source(owner, stage, run, *, _rescanned=False):
    """Select one longest consistent native ledger; retain all copy paths."""
    stem = _PRIMARY_STAGES[stage]
    packets = []
    for name in (stem + '.json', stem + '_progress.json'):
        path = owner/name
        if not path.exists():
            continue
        try:
            packet = _read(path)
        except FileNotFoundError:
            # Native finalization atomically publishes the final packet and
            # then removes progress; an observer can straddle those operations.
            continue
        usage = packet.get('usage')
        if not isinstance(usage, dict) or not isinstance(usage.get('call_ledger'), list):
            raise RuntimeError('Native billing source lacks its per-call ledger: ' + _label(path, run))
        if not packet.get('input_digest') or not packet.get('model'):
            raise RuntimeError('Native billing source lacks model/input lineage')
        if usage.get('model') != packet['model']:
            raise RuntimeError('Native billing source model differs from its usage')
        ledger = usage['call_ledger']
        for ordinal, entry in enumerate(ledger, 1):
            if (not isinstance(entry, dict) or type(entry.get('call')) is not int
                    or entry['call'] != ordinal or entry.get('model') != packet['model']
                    or not isinstance(entry.get('exposure'), str) or not entry['exposure'].strip()):
                raise RuntimeError('Native billing source has an invalid call identity')
        packets.append((path, packet, ledger))
    if not packets:
        if not _rescanned and (owner/(stem + '.json')).exists():
            return _primary_source(owner, stage, run, _rescanned=True)
        return None
    _, selected, ledger = max(packets, key=lambda row: len(row[2]))
    for _, packet, other in packets:
        if (packet['input_digest'] != selected['input_digest']
                or packet['model'] != selected['model']
                or ledger[:len(other)] != other):
            raise RuntimeError('Native final/progress billing ledgers conflict')
    return {'owner': owner.resolve(), 'stage': stage,
            'input_digest': selected['input_digest'], 'model': selected['model'],
            'entries': ledger, 'paths': [(path, len(other)) for path, _, other in packets]}


def _primary_row(source, entry, run):
    exposure = entry['exposure']
    gateway = _money(entry.get('gateway_reported_cost_usd'))
    calculated = _money(entry.get('calculated_cost_usd'))
    source_kind = ('gateway_reported' if gateway is not None else
                   'published_rate_estimate' if calculated is not None else 'unavailable')
    effective = gateway if gateway is not None else calculated
    reported_effective = _money(entry.get('effective_cost_usd'))
    if (effective is not None and reported_effective is not None
            and abs(effective - reported_effective) > 1.00000001e-9):
        raise RuntimeError('Native effective cost differs from its billing source')
    return {
        'call_id': _identity(['native', _label(source['owner'], run), source['stage'],
                              source['input_digest'], entry['call']]),
        'model': entry['model'], 'model_reported': entry.get('model_reported'),
        'exposure': exposure, 'exposure_weights': {exposure: 1},
        'stage': source['stage'],
        **{field: _tokens(entry.get(field, 0 if field.startswith('cache_write') else None))
           for field in _TOKEN_FIELDS},
        'token_usage_available': all(entry.get(field) is not None for field in _TOKEN_FIELDS[:4]),
        'gateway_reported_cost_usd': gateway, 'calculated_cost_usd': calculated,
        'effective_cost_usd': effective, 'cost_source': source_kind,
        'billing_status': ('known' if gateway is not None else
                           'estimated' if calculated is not None else 'unavailable'),
        'source_paths': sorted(_label(path, run) for path, count in source['paths']
                               if entry['call'] <= count),
    }


def collect_primary_costs(run):
    """Collect shard/native charges, mapping adoption copies to original calls."""
    run = Path(run).resolve()
    adoption_path = run/'r1_shard_adoption.json'
    adoption = _read(adoption_path) if adoption_path.exists() else None
    if adoption is not None and adoption.get('receipt_digest') != digest_json(
            {key: value for key, value in adoption.items() if key != 'receipt_digest'}):
        raise RuntimeError('R1 adoption billing receipt digest changed')
    owners = {run, *(path.resolve() for path in (run/'streaming_r1/shards').glob('*') if path.is_dir())}
    mappings = adoption.get('adopted_call_sources', {}) if adoption else {}
    if not isinstance(mappings, dict):
        raise RuntimeError('R1 adoption billing map is malformed')
    for value in mappings.values():
        directory = Path(value['shard'])
        owners.add((run/directory).resolve() if not directory.is_absolute() else directory.resolve())
    sources = {}
    for owner in sorted(owners):
        for stage in _PRIMARY_STAGES:
            source = _primary_source(owner, stage, run)
            if source is not None:
                sources[(owner, stage)] = source
    rows = {}
    source_rows = {}
    for key, source in sources.items():
        for entry in source['entries']:
            row = _primary_row(source, entry, run)
            rows[row['call_id']] = row
            source_rows[(*key, entry['call'])] = row
    if adoption:
        if not isinstance(mappings, dict):
            raise RuntimeError('R1 adoption billing map is malformed')
        global_source = sources.get((run, 'r1'))
        for ordinal, mapping in mappings.items():
            try:
                global_call = int(ordinal)
            except (ValueError, TypeError) as exc:
                raise RuntimeError('R1 adoption global call identity is invalid') from exc
            local_call = mapping.get('source_call')
            if global_call < 1 or type(local_call) is not int or local_call < 1:
                raise RuntimeError('R1 adoption source call identity is invalid')
            shard = Path(mapping['shard'])
            shard = (run/shard).resolve() if not shard.is_absolute() else shard.resolve()
            original_source = sources.get((shard, 'r1'))
            if original_source is None or local_call > len(original_source['entries']):
                raise RuntimeError('Adopted R1 billing source is missing')
            original_entry = original_source['entries'][local_call-1]
            if digest_json(original_entry) != mapping.get('source_entry_digest'):
                raise RuntimeError('Adopted R1 source entry digest changed')
            original_row = source_rows[(shard, 'r1', local_call)]
            original_row['source_paths'] = sorted(set(original_row['source_paths']) |
                                                   {_label(adoption_path, run)})
            if global_source is None or global_call > len(global_source['entries']):
                # Receipt publication precedes the global progress packet.
                # Original shard calls remain visible during that transaction.
                continue
            copied_entry = copy.deepcopy(global_source['entries'][global_call-1])
            copied_entry['call'] = local_call
            if copied_entry != original_entry:
                raise RuntimeError('Adopted global R1 billing differs from its original call')
            copied_row = source_rows[(run, 'r1', global_call)]
            original_row['source_paths'] = sorted(set(original_row['source_paths']) |
                                                   set(copied_row['source_paths']))
            rows.pop(copied_row['call_id'])
    return sorted(rows.values(), key=lambda row: (row['stage'], row['exposure'], row['call_id']))


def _comparison_signature(receipt):
    return {
        'stage': receipt.get('stage'), 'model': receipt.get('model_requested'),
        'model_reported': receipt.get('model_reported'),
        'exposure_weights': receipt.get('exposure_weights'),
        'usage': receipt.get('usage'),
        'response_cost_usd': _money(receipt.get('response_cost_usd')),
        'token_provenance': receipt.get('token_provenance'),
        **{key: receipt.get(key) for key in ('attempt', 'work_unit_key', 'dispatch_work_unit_key',
                                            'input_digest', 'request_id', 'requested_at', 'output_sha256')},
    }


def collect_comparison_costs(run):
    """Collect each comparison receipt once, including unavailable billing."""
    run = Path(run).resolve()
    directory = run/'validation'
    copies = []
    for name in ('gateway_receipts.json', 'unknown_billing_receipts.json'):
        path = directory/name
        if path.exists():
            packet = _read(path)
            if not isinstance(packet.get('receipts'), list):
                raise RuntimeError('Comparison billing source lacks receipts')
            copies.extend((path, receipt) for receipt in packet['receipts'])
    for path in sorted((directory/'model_response_cache').glob('*/*.json')):
        copies.append((path, _read(path)))
    unique = {}
    paths = {}
    for path, receipt in copies:
        if not isinstance(receipt, dict) or not receipt.get('receipt_id'):
            raise RuntimeError('Comparison billing source lacks a stable receipt ID')
        receipt_id = str(receipt['receipt_id'])
        if receipt.get('stage') not in {'claude_r2', 'gemini_r3'}:
            raise RuntimeError('Comparison billing source has an unexpected stage')
        if not receipt.get('model_requested'):
            raise RuntimeError('Comparison billing source lacks requested model')
        if receipt_id in unique and _comparison_signature(unique[receipt_id]) != _comparison_signature(receipt):
            raise RuntimeError('Copies of a comparison billing receipt conflict')
        unique.setdefault(receipt_id, receipt)
        paths.setdefault(receipt_id, set()).add(_label(path, run))
    rows = []
    for receipt_id, receipt in unique.items():
        weights = receipt.get('exposure_weights')
        if (not isinstance(weights, dict) or not weights
                or any(not isinstance(name, str) or not name.strip()
                       or type(count) is not int or count < 1 for name, count in weights.items())):
            raise RuntimeError('Comparison billing source has invalid exposure weights')
        unknown_usage = receipt.get('token_provenance') in {
            'unavailable', 'unknown_after_gateway_exception', 'unknown_after_process_interruption'}
        usage = receipt.get('usage') or {}
        gateway = _money(receipt.get('response_cost_usd'))
        rows.append({
            'call_id': _identity(['comparison', receipt_id]),
            'model': receipt['model_requested'], 'model_reported': receipt.get('model_reported'),
            'exposure': next(iter(weights)) if len(weights) == 1 else None,
            'exposure_weights': dict(sorted(weights.items())),
            'stage': receipt['stage'],
            **{field: None if unknown_usage else _tokens(usage.get(field, 0 if field.startswith('cache_write') else None))
               for field in _TOKEN_FIELDS},
            'token_usage_available': not unknown_usage and all(
                usage.get(field) is not None for field in _TOKEN_FIELDS[:4]),
            'gateway_reported_cost_usd': gateway, 'calculated_cost_usd': None,
            'effective_cost_usd': gateway,
            'cost_source': 'gateway_reported' if gateway is not None else 'unavailable',
            'billing_status': receipt.get('billing_status') or ('known' if gateway is not None else 'unavailable'),
            'source_paths': sorted(paths[receipt_id]),
        })
    return sorted(rows, key=lambda row: (row['stage'], row['model'], row['call_id']))


def collect_native_unknown_costs(run, log_paths=None):
    """Recover unknown billing from native pre-usage transport-error evidence.

    Each completed log line is a separate native API invocation, including its
    retries. Validation/parsing errors are excluded because their received
    response usage already belongs to the primary call ledger. No raw error
    message, endpoint or article content is copied into the returned records.
    """
    run = Path(run).resolve()
    if log_paths is None:
        log_paths = [Path(__file__).resolve().parents[1]/'tmp'/
                     'ibd_streaming_r1_2026-10-24.log']
    elif isinstance(log_paths, (str, Path)):
        log_paths = [log_paths]
    rows = {}
    stage_names = {'first': 'r1', 'second': 'r2', 'full_text': 'r3'}
    for path in sorted({Path(value).resolve() for value in log_paths}):
        try:
            source = path.open('rb')
        except FileNotFoundError:
            continue
        relative = os.path.relpath(path, run)
        with source:
            line_number = 0
            while True:
                offset = source.tell()
                raw = source.readline()
                if not raw:
                    break
                line_number += 1
                # A concurrent print can expose an unfinished final line; it
                # becomes eligible on a subsequent read once fully written.
                if not raw.endswith(b'\n'):
                    continue
                try:
                    match = _NATIVE_TRANSPORT_ERROR.match(raw.decode('utf-8'))
                except UnicodeDecodeError:
                    continue
                if match is None:
                    continue
                try:
                    exposure = ast.literal_eval(match['exposure'])
                except (ValueError, SyntaxError):
                    continue
                model = match['model'].strip()
                if not isinstance(exposure, str) or not exposure.strip() or not model:
                    continue
                attempt, maximum = int(match['attempt']), int(match['max_attempts'])
                if attempt < 1 or maximum < attempt:
                    continue
                stage = stage_names[match['stage']]
                line_digest = hashlib.sha256(raw).hexdigest()
                call_id = _identity(['native_transport_unknown', relative, offset, stage, line_digest])
                rows[call_id] = {
                    'call_id': call_id, 'model': model, 'model_reported': None,
                    'exposure': exposure, 'exposure_weights': {exposure: 1}, 'stage': stage,
                    **{field: None for field in _TOKEN_FIELDS},
                    'token_usage_available': False,
                    'gateway_reported_cost_usd': None, 'calculated_cost_usd': None,
                    'effective_cost_usd': None, 'cost_source': 'unavailable',
                    'billing_status': 'unknown_after_transport_error',
                    'error_type': match['error_type'], 'attempt': attempt,
                    'max_attempts': maximum, 'elapsed_seconds': float(match['elapsed']),
                    'source_paths': [_label(path, run)],
                    'log_evidence': {'relative_path': relative, 'byte_offset': offset,
                                     'line_number': line_number, 'line_sha256': line_digest},
                }
    return sorted(rows.values(), key=lambda row: (row['log_evidence']['relative_path'],
                                                  row['log_evidence']['byte_offset']))
