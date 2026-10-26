#!/usr/bin/env python3
"""Maintain an auditable live cost ledger by exact model and exposure.

This observer reads checkpointed financial receipts and never dispatches model
or retrieval requests. Original screening and adjudication records stay intact.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import screening_usage

MODELS = ('gpt-6-luna', 'gpt-6.1-sol', 'claude-opus-5-5', 'gemini-3.8-flash', 'gpt-6-astra')
PRICING_SOURCES = {
    'openai': 'https://developers.openai.com/api/docs/pricing',
    'claude': 'https://platform.claude.com/docs/en/models/opus-5-5/overview',
    'gemini': 'https://ai.google.dev/gemini-api/docs/pricing',
}
TOKEN_FIELDS = ('input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_tokens',
                'cache_write_tokens', 'cache_write_12h_tokens')


def now():
    return datetime.now().astimezone().isoformat()


def read(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def money(value):
    if value is None or value == '':
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError('Invalid model cost value') from exc
    if not result.is_finite() or result < 0:
        raise ValueError('Nonfinite or negative model cost')
    return result


def number(value):
    result = int(value or 0)
    if result < 0 or isinstance(value, bool):
        raise ValueError('Invalid token count')
    return result


def price_estimate(call):
    """Keep estimates explicit; reasoning is already included in output."""
    model = call['model']
    if not call.get('token_usage_available', True):
        return None
    if call.get('input_tokens') is None or call.get('output_tokens') is None:
        return None
    tokens = {field: number(call.get(field)) for field in TOKEN_FIELDS}
    if model in screening_usage.MODEL_PRICING_USD_PER_MILLION:
        return Decimal(str(screening_usage.calculated_cost_usd(
            model, tokens['input_tokens'], tokens['output_tokens'], tokens['cached_input_tokens'],
            tokens['cache_write_tokens'], tokens['cache_write_12h_tokens'])))
    if model == 'claude-opus-5-5':
        cached = min(tokens['input_tokens'], tokens['cached_input_tokens'])
        writes = min(tokens['input_tokens'] - cached, tokens['cache_write_tokens'])
        long_writes = min(writes, number(call.get('cache_write_1h_tokens')))
        return ((tokens['input_tokens'] - cached - writes) * Decimal('4')
                + cached * Decimal('0.20') + (writes - long_writes) * Decimal('5')
                + long_writes * Decimal('8') + tokens['output_tokens'] * Decimal('20')) / 1_000_000
    if model == 'gemini-3.8-flash':
        # This campaign's October rates. A later request uses Google's stated
        # January 2027 rates; gateway charges always override this estimate.
        stamp = str(call.get('requested_at') or call.get('recorded_at') or '')
        multiplier = Decimal('2') if stamp and stamp[:10] >= '2027-01-01' else Decimal('1')
        cached = min(tokens['input_tokens'], tokens['cached_input_tokens'])
        return (((tokens['input_tokens'] - cached) * Decimal('0.75')
                 + cached * Decimal('0.075') + tokens['output_tokens'] * Decimal('3.75'))
                * multiplier / 1_000_000)
    return None


def normalize(call):
    item = dict(call)
    if not str(item.get('call_id') or '').strip() or not str(item.get('model') or '').strip():
        raise ValueError('Financial record lacks exact call/model identity')
    weights = item.get('exposure_weights')
    if not weights:
        exposure = str(item.get('exposure') or '').strip()
        if not exposure:
            raise ValueError('Financial record lacks exposure attribution')
        weights = {exposure: 1}
    weights = {str(exposure): number(weight) for exposure, weight in weights.items()}
    if not weights or any(weight < 1 for weight in weights.values()):
        raise ValueError('Financial exposure weights must be positive')
    item['exposure_weights'] = weights
    item['allocation_method'] = ('single_exposure_exact' if len(weights) == 1
                                 else 'allocation_by_context_count')
    gateway = money(item.get('gateway_reported_cost_usd'))
    calculated = money(item.get('calculated_cost_usd'))
    if calculated is None:
        calculated = price_estimate(item)
    if gateway is not None:
        effective, source = gateway, 'gateway_reported'
    elif calculated is not None:
        effective, source = calculated, 'published_rate_estimate'
    else:
        effective, source = None, 'unavailable'
    item.update(gateway_reported_cost_usd=None if gateway is None else str(gateway),
                calculated_cost_usd=None if calculated is None else str(calculated),
                effective_cost_usd=None if effective is None else str(effective), cost_source=source)
    for field in TOKEN_FIELDS:
        if item.get(field) is not None:
            item[field] = number(item[field])
    return item


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False).encode()).hexdigest()


def journal_records(path):
    records = {}
    if not path.exists():
        return records
    with path.open() as source:
        for line in source:
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get('event_digest') != digest({key: value for key, value in event.items()
                                                    if key != 'event_digest'}):
                raise RuntimeError('Financial journal event changed')
            call = event['call']
            previous = records.get(call['call_id'])
            if (event.get('previous_call_digest') != (digest(previous) if previous else None)
                    or event.get('event') != ('call_updated' if previous else 'call_recorded')):
                raise RuntimeError('Financial journal replay chain changed')
            records[call['call_id']] = call
    return records


def update_journal(path, observed):
    """Retain previously recorded calls through live-file handoffs and resumes."""
    records = journal_records(path)
    additions = []
    for raw in observed:
        call = normalize(raw)
        previous = records.get(call['call_id'])
        if previous == call:
            continue
        if previous:
            for field in ('model', 'stage', 'exposure_weights'):
                if previous.get(field) != call.get(field):
                    raise RuntimeError('An existing financial call identity changed')
            before_tokens = (previous.get('token_usage_available', True)
                             and previous.get('input_tokens') is not None
                             and previous.get('output_tokens') is not None)
            after_tokens = (call.get('token_usage_available', True)
                            and call.get('input_tokens') is not None
                            and call.get('output_tokens') is not None)
            if before_tokens and after_tokens:
                if any(previous.get(field, 0) != call.get(field, 0) for field in TOKEN_FIELDS):
                    raise RuntimeError('An existing financial call token receipt changed')
            elif before_tokens:
                for field in (*TOKEN_FIELDS, 'cache_write_1h_tokens'):
                    if field in previous:
                        call[field] = previous[field]
                call['token_usage_available'] = True
                if call.get('calculated_cost_usd') is None:
                    call['calculated_cost_usd'] = previous.get('calculated_cost_usd')
            before, after = money(previous.get('gateway_reported_cost_usd')), money(call.get('gateway_reported_cost_usd'))
            if before is not None and after is not None and before != after:
                raise RuntimeError('An existing gateway charge changed')
            if before is not None and after is None:
                call['gateway_reported_cost_usd'] = str(before)
            call['source_paths'] = sorted(set(previous.get('source_paths', [])) | set(call.get('source_paths', [])))
            call = normalize(call)
            if previous == call:
                continue
        event = {'recorded_at': now(), 'event': 'call_updated' if previous else 'call_recorded',
                 'previous_call_digest': digest(previous) if previous else None, 'call': call}
        event['event_digest'] = digest(event)
        additions.append(json.dumps(event, sort_keys=True, ensure_ascii=False) + '\n')
        records[call['call_id']] = call
    if additions:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a') as destination:
            destination.writelines(additions)
            destination.flush()
            os.fsync(destination.fileno())
    return list(records.values())


def blank(exposure=None, model=None):
    return {'exposure': exposure, 'model': model, 'calls': 0, 'gateway_cost_calls': 0,
            'estimated_cost_calls': 0, 'unavailable_cost_calls': 0, 'unknown_token_calls': 0,
            'weighted_allocation_calls': 0, 'gateway_cost_usd': Decimal('0'),
            'estimated_cost_usd': Decimal('0'), 'accounted_cost_usd': Decimal('0'),
            **{field: Decimal('0') for field in TOKEN_FIELDS}, 'by_stage': {}}


def add_call(bucket, call, fraction=Decimal('1')):
    bucket['calls'] += 1
    if len(call['exposure_weights']) > 1:
        bucket['weighted_allocation_calls'] += 1
    if not call.get('token_usage_available', True):
        bucket['unknown_token_calls'] += 1
    for field in TOKEN_FIELDS:
        bucket[field] += Decimal(number(call.get(field))) * fraction
    cost = money(call.get('effective_cost_usd'))
    if cost is None:
        bucket['unavailable_cost_calls'] += 1
    else:
        bucket['accounted_cost_usd'] += cost * fraction
        if call['cost_source'] == 'gateway_reported':
            bucket['gateway_cost_usd'] += cost * fraction
            bucket['gateway_cost_calls'] += 1
        else:
            bucket['estimated_cost_usd'] += cost * fraction
            bucket['estimated_cost_calls'] += 1
    bucket['by_stage'].setdefault(call['stage'], 0)
    bucket['by_stage'][call['stage']] += 1


def serial_bucket(bucket):
    row = {key: format(value, 'f') if isinstance(value, Decimal) else value
           for key, value in bucket.items()}
    row['total_cost_usd'] = None if row['unavailable_cost_calls'] else row['accounted_cost_usd']
    row['usage_status'] = 'not_called' if row['calls'] == 0 else 'recorded'
    return row


def build_report(calls, exposures, *, campaign, manifest_sha=None, run_status=None):
    calls = [normalize(call) for call in calls]
    if len({call['call_id'] for call in calls}) != len(calls):
        raise RuntimeError('Duplicate financial call identities reached aggregation')
    exposure_order = list(dict.fromkeys([*exposures, *(name for call in calls for name in call['exposure_weights'])]))
    models = list(dict.fromkeys([*MODELS, *(call['model'] for call in calls)]))
    rows = {(exposure, model): blank(exposure, model) for exposure in exposure_order for model in models}
    totals = {model: blank(model=model) for model in models}
    overall = blank()
    for call in calls:
        add_call(totals[call['model']], call)
        add_call(overall, call)
        denominator = Decimal(sum(call['exposure_weights'].values()))
        for exposure, weight in call['exposure_weights'].items():
            add_call(rows[exposure, call['model']], call, Decimal(weight) / denominator)
    return {'schema_version': 1, 'campaign': campaign, 'updated_at': now(),
            'campaign_manifest_sha256': manifest_sha, 'currency': 'USD',
            'pricing_verified_on': '2026-10-24', 'pricing_sources': PRICING_SOURCES,
            'run_status': run_status, 'recorded_calls': len(calls), 'exposure_count': len(exposure_order),
            'policy': [
                'Gateway-reported charges take precedence; published-rate estimates are marked separately.',
                'Missing billing remains unknown, never zero. Totals cover checkpointed receipts only.',
                'Reasoning tokens are included in output tokens and are not billed a second time.',
                'Streaming R1 and adopted canonical copies share their original call identity.',
                'Calls spanning exposures use explicitly marked context-count allocation; model totals count the call once.',
                'Per-exposure calls mean calls involving that exposure; mixed-call exposure counts are not additive.',
                'Logged native transport failures are recorded as attempts with unknown tokens and billing; gateway billing remains authoritative.'
            ],
            'overall': serial_bucket(overall),
            'model_totals': [serial_bucket(totals[model]) for model in models],
            'rows': [serial_bucket(rows[exposure, model]) for exposure in exposure_order for model in models]}


def atomic_text(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    with temporary.open('w') as handle:
        handle.write(value)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def write_report(run):
    from scripts.ibd_cost_sources import (collect_primary_costs, collect_comparison_costs,
                                         collect_native_unknown_costs)
    from scripts.ibd_astra_costs import collect_astra_costs
    from scripts import monthly_evidence_update as monthly
    manifest_path = run / 'campaign_manifest.json'
    manifest = read(manifest_path)
    if not isinstance(manifest, dict) or manifest.get('campaign') != 'ibd_extension_2026-10-24':
        raise RuntimeError('Cost observer requires the exact IBD campaign manifest')
    output = run / 'cost_tracking'
    output.mkdir(parents=True, exist_ok=True)
    observed = [*collect_primary_costs(run), *collect_comparison_costs(run),
                *collect_astra_costs(run), *collect_native_unknown_costs(run)]
    calls = update_journal(output / 'calls.jsonl', observed)
    report = build_report(calls, list(monthly.exposure_catalog('combined')),
                          campaign=manifest['campaign'], manifest_sha=hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
                          run_status=read(run / 'run_status.json', {}).get('status'))
    atomic_text(output / 'by_model_exposure.json', json.dumps(report, indent=2, ensure_ascii=False) + '\n')
    lines = ['IBD model cost tracking — USD', 'Updated: ' + report['updated_at'],
             'Gateway charges, published-rate estimates and unknown billing are separate.',
             'Counts include checkpointed responses and logged transport failures; active calls are not included.', '',
             'Model\tCalls\tGateway USD\tEstimated USD\tUnknown-cost calls\tAccounted USD']
    for row in report['model_totals']:
        lines.append('\t'.join(str(row[key]) for key in ('model', 'calls', 'gateway_cost_usd',
                     'estimated_cost_usd', 'unavailable_cost_calls', 'accounted_cost_usd')))
    lines.extend(['', 'Exposure\tModel\tCalls\tGateway USD\tEstimated USD\tUnknown-cost calls\tAccounted USD\tWeighted-allocation calls'])
    for row in report['rows']:
        lines.append('\t'.join(str(row[key]) for key in ('exposure', 'model', 'calls', 'gateway_cost_usd',
                     'estimated_cost_usd', 'unavailable_cost_calls', 'accounted_cost_usd', 'weighted_allocation_calls')))
    lines.extend(['', *report['policy']])
    atomic_text(output / 'cost_summary.txt', '\n'.join(lines) + '\n')
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, default=ROOT / 'data/monthly_updates/ibd_extension_2026-10-24')
    parser.add_argument('--watch', action='store_true')
    parser.add_argument('--interval', type=float, default=30.0)
    args = parser.parse_args(argv)
    if not 5 <= args.interval <= 60:
        parser.error('--interval must be between 5 and 60 seconds')
    output = args.run / 'cost_tracking'
    output.mkdir(parents=True, exist_ok=True)
    with (output / '.observer.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            try:
                report = write_report(args.run)
            except Exception as exc:
                atomic_text(output / 'observer_error.json', json.dumps({
                    'recorded_at': now(), 'error_type': type(exc).__name__, 'reason': str(exc)[:1000]}, indent=2) + '\n')
                raise
            print(json.dumps({'updated_at': report['updated_at'], 'recorded_calls': report['recorded_calls'],
                              'gateway_cost_usd': report['overall']['gateway_cost_usd'],
                              'estimated_cost_usd': report['overall']['estimated_cost_usd'],
                              'unavailable_cost_calls': report['overall']['unavailable_cost_calls']}), flush=True)
            if not args.watch or report['run_status'] == 'complete':
                return 0
            time.sleep(args.interval)


if __name__ == '__main__':
    raise SystemExit(main())
