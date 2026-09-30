"""Correct proven trend-P-derived CI copies in current metaGut release results.

Only active studies arrays are rewritten. Raw extraction receipts, historical
screening packets and manually reported confidence intervals are preserved.
"""
from __future__ import annotations
import argparse, copy, gzip, hashlib, io, json, math, sys, warnings
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import p_value_guard
from scripts.subexposure_policy import pooling_rows
from scripts.trend_ci_policy import guard_row

AUDIT = ROOT / 'data/trend_ci_audit/2026-09-30'
ROOTS = ('Cached_results', 'data/subexposure_views', 'combined')
RESULT_FIELDS = ('headline', 'summary_html', 'plot_url', 'funnel_plot_url', 'baujat_plot_url')
ZERO_POOL_SUMMARY = '<p>Eligible studies are shown below; none meets the pooling criteria.</p>'
_COMPUTED = {}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    return (json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + '\n').encode()


def compatible(value):
    if isinstance(value, dict):
        return {str(k): compatible(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [compatible(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if hasattr(value, 'item'):
        return compatible(value.item())
    return value


def cache_paths():
    for root in ROOTS:
        for path in sorted((ROOT / root).rglob('*.json')):
            if path.name.endswith(('_true_all.json', '_true_core.json')):
                yield path


def pooled_indices(rows):
    pool = pooling_rows(rows)
    return [i for i, row in enumerate(rows) if any(row is item for item in pool)]


def plan():
    changes = []
    for path in cache_paths():
        raw = path.read_bytes()
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get('studies'), list):
            continue
        before = data['studies']
        after = [guard_row(row) for row in before]
        indices = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
        if not indices:
            continue
        for i in indices:
            receipt = after[i].get('p_value_ci_retraction')
            if not isinstance(receipt, dict) or not receipt.get('source_evidence'):
                raise RuntimeError(f'Changed row without source proof: {path}:{i}')
            if before[i].get('p_value_ci_retraction'):
                raise RuntimeError(f'Already corrected row changed again: {path}:{i}')
        bpool, apool = pooled_indices(before), pooled_indices(after)
        removed = sorted(set(bpool) - set(apool))
        if set(apool) - set(bpool):
            raise RuntimeError(f'Unexpected new pool member: {path}')
        changes.append({
            'path': str(path.relative_to(ROOT)), 'before_sha256': sha(raw),
            'disease': data.get('cancer') or data.get('disease'), 'exposure': data.get('exposure'),
            'changed_study_indices': indices, 'removed_from_current_pool_indices': removed,
            'pool_rows_before': len(bpool), 'pool_rows_after': len(apool),
            'pmids': sorted({str(after[i].get('PMID')) for i in indices}),
            'source_proof': [{'study_index': i, 'pmid': after[i].get('PMID'),
                              'effect_size': before[i].get('Effect Size'),
                              'removed_ci': [before[i].get('Lower CI'), before[i].get('Upper CI')],
                              'evidence': after[i]['p_value_ci_retraction']['source_evidence']}
                             for i in indices],
        })
    return changes


def calculate(data, after, index, cache, plots):
    import pandas as pd
    import meta_analysis
    import requests
    requests.sessions.Session.request = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('Network disabled'))
    current = [after[i] for i in index]
    result = copy.deepcopy(data)
    if not current:
        result.update(headline=None, summary_html=ZERO_POOL_SUMMARY,
                      plot_url=None, funnel_plot_url=None, baujat_plot_url=None)
        return result
    disease = data.get('cancer') or data.get('disease')
    exposure = data.get('exposure') or cache.parent.name
    outcome = data.get('outcome') or data.get('endpoint') or 'Incidence'
    if not disease or not exposure:
        raise RuntimeError(f'Missing analysis scope: {cache}')
    calc_id = sha(json.dumps([disease, exposure, outcome, current, data.get('screening_stats')], sort_keys=True, default=str).encode())[:20]
    namespace = f'trend_ci_2026_09_30/{calc_id}'
    cache_key = (calc_id, plots)
    if cache_key not in _COMPUTED:
        kwargs = dict(outcome=outcome, exclude_meta=True, df_all=pd.DataFrame(after),
                      screening_stats=data.get('screening_stats'), generate_plots=plots)
        if plots:
            kwargs.update(plot_output_root=str(ROOT / 'static' / namespace),
                          plot_url_prefix='static/' + namespace)
        with warnings.catch_warnings(), redirect_stdout(io.StringIO()):
            warnings.simplefilter('ignore')
            computed = meta_analysis.perform_meta_analysis(
                pd.DataFrame(current, columns=list(pd.DataFrame(after).columns)),
                disease, exposure, **kwargs)
        if computed.get('error'):
            raise RuntimeError(f'{cache}: {computed["error"]}')
        _COMPUTED[cache_key] = compatible(computed)
    computed = _COMPUTED[cache_key]
    for key in RESULT_FIELDS:
        result[key] = compatible(computed.get(key))
    if isinstance(result.get('headline'), dict):
        result['headline']['n_studies'] = len(current)
        result['headline']['total_n'] = int(pd.to_numeric(pd.DataFrame(current)['Sample Size'], errors='coerce').fillna(0).sum())
    return result


def run(apply=False):
    previous = AUDIT / "refresh.json"
    if apply and previous.exists():
        report = json.loads(previous.read_text())
        if report.get("applied") and all(sha((ROOT / rec["path"]).read_bytes()) == rec["after_sha256"] for rec in report["changes"]):
            print("verified existing refresh", report["changed_files"], "files", flush=True)
            return report
        raise RuntimeError("Recorded refresh differs from current results; do not overwrite release evidence")
    records = plan()
    print('planned', len(records), 'files;', sum(len(r['changed_study_indices']) for r in records),
          'row copies;', sum(bool(r['removed_from_current_pool_indices']) for r in records),
          'pooled files', flush=True)
    if not apply:
        report = {'applied': False, 'changes': records,
                  'unique_pmids': sorted({p for record in records for p in record['pmids']})}
        Path('/private/tmp/metagut_trend_2026_09_30_plan.json').write_bytes(encode(report))
        return report
    AUDIT.mkdir(parents=True, exist_ok=True)
    # Verify baseline and compute all outputs before changing any published JSON.
    pending = []
    for record in records:
        path = ROOT / record['path']
        raw = path.read_bytes()
        if sha(raw) != record['before_sha256']:
            raise RuntimeError('Input changed during plan: ' + record['path'])
        old = json.loads(raw)
        after = [guard_row(row) for row in old['studies']]
        pool_changed = bool(record['removed_from_current_pool_indices'])
        output = calculate(old, after, pooled_indices(after), path, plots=True) if pool_changed else copy.deepcopy(old)
        output['studies'] = after
        if 'pooled_study_count' in output:
            output['pooled_study_count'] = record['pool_rows_after']
        output['trend_ci_guard_version'] = p_value_guard.VERSION
        output['trend_ci_audit'] = str((AUDIT / 'refresh.json').relative_to(ROOT))
        pending.append((path, raw, encode(compatible(output)), record))
    for path, raw, new, record in pending:
        relative = record['path']
        preimage = AUDIT / 'preimages' / (sha(relative.encode()) + '.json.gz')
        preimage.parent.mkdir(parents=True, exist_ok=True)
        if not preimage.exists():
            preimage.write_bytes(gzip.compress(raw, mtime=0))
        if path.read_bytes() != raw:
            raise RuntimeError('Input changed before write: ' + relative)
        path.write_bytes(new)
        record['preimage'] = str(preimage.relative_to(ROOT))
        record['after_sha256'] = sha(new)
    report = {'applied': True, 'guard_version': p_value_guard.VERSION,
              'source_policy': 'Retract only intervals explicitly marked as P-derived and linked by saved excerpts to the same trend P. Preserve directly reported intervals and immutable source receipts.',
              'network_calls': 0, 'changed_files': len(records),
              'changed_row_copies': sum(len(r['changed_study_indices']) for r in records),
              'files_with_pool_change': sum(bool(r['removed_from_current_pool_indices']) for r in records),
              'unique_pmids': sorted({p for record in records for p in record['pmids']}),
              'outside_shortlist_pmids': ['15203371', '8423627'],
              'outside_shortlist_primary_sources': {
                  '15203371': 'https://pubmed.ncbi.nlm.nih.gov/15203371/',
                  '8423627': 'https://pubmed.ncbi.nlm.nih.gov/8423627/'},
              'changes': records}
    (AUDIT / 'refresh.json').write_bytes(encode(report))
    print('applied', len(records), 'files', flush=True)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    run(parser.parse_args().apply)
