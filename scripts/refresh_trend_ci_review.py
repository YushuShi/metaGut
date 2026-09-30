"""Synchronize current review metadata without recomputing any pooled result.

Only current provisional UI selections, their review audit, and the release
manifest are updated. Historical evidence and reported intervals are untouched.
The receipt records before/after hashes, changed locations and invariants.
"""
from __future__ import annotations
import argparse, copy, hashlib, json, sys
from collections import Counter
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.trend_ci_review import VERSION, synchronize_selection, synchronize_decision
from scripts import p_value_guard as guard
UI = ROOT / 'combined/provisional_ui'
AUDIT = ROOT / 'data/trend_ci_audit/2026-09-29/review_snapshot_refresh.json'


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + '\n').encode()


def scientific_hash(value):
    clean = copy.deepcopy(value)
    for row in clean.get('studies', []):
        row.pop('provisional_ui_selection', None)
    return digest(json.dumps(clean, sort_keys=True, ensure_ascii=False).encode())


def current_outcome(value, row, mode):
    return {'mode': mode, 'visible': True,
            'displayed_exposure': value.get('exposure'), 'direct_exposure': row.get('Direct Exposure'),
            'disease': value.get('disease') or value.get('cancer'), 'record_id': row.get('Record ID'),
            'source': row.get('combined_source'), 'jbi_grade': row.get('Quality Score'),
            'sample_size': row.get('Sample Size'), 'effect_type': row.get('Effect Type'),
            'effect_size': row.get('Effect Size'), 'ci_lower': row.get('Lower CI'), 'ci_upper': row.get('Upper CI'),
            'policy_poolable': bool(row.get('policy_poolable')),
            'pooling_selected': bool(row.get('policy_poolable') and row.get('subexposure_pooling_selected')
                                     and row.get('disease_hierarchy_pooling_selected') is not False),
            'manual_review_pending': bool(row.get('manual_review_pending'))}


def run(apply=False):
    if AUDIT.exists():
        report = json.loads(AUDIT.read_text())
        assert all(digest((ROOT / f['path']).read_bytes()) == f['after_sha256'] for f in report['files'])
        assert all(digest((ROOT / p).read_bytes()) == h for p, h in report['preserved_plot_workbook_sha256'].items())
        print(json.dumps({'already_applied_and_verified': True, 'files': len(report['files'])}))
        return report
    plan = {}; receipts = []; affected = set(); rows_by_review = {}; outcomes = {}; snapshots = 0
    paths = sorted(set(UI.glob('*/*_true_*.json')) | set(UI.glob('subexposure_views/*/Cached_results/*/*_true_*.json')))
    for path in paths:
        raw = path.read_bytes(); value = json.loads(raw); updated = copy.deepcopy(value); changed = []
        for index, row in enumerate(updated.get('studies', [])):
            if synchronize_selection(row):
                ids = (row.get('provisional_ui_selection') or {}).get('review_ids') or []
                affected.update(ids); snapshots += 1
                changed.append({'row_index': index, 'pmid': row.get('PMID'), 'review_ids': ids})
            if path.name.endswith('_all.json') and 'subexposure_views' in path.parts:
                mode = path.parts[path.parts.index('subexposure_views') + 1]
                for review in (row.get('provisional_ui_selection') or {}).get('review_ids') or []:
                    rows_by_review.setdefault(review, []).append(row)
                    outcomes.setdefault(review, []).append(current_outcome(updated, row, mode))
        if changed:
            assert scientific_hash(value) == scientific_hash(updated)
            after = encode(updated); plan[path] = (raw, after)
            receipts.append({'path': str(path.relative_to(ROOT)), 'before_sha256': digest(raw),
                             'after_sha256': digest(after), 'changed_selections': changed,
                             'scientific_payload_sha256': scientific_hash(value), 'scientific_payload_unchanged': True})
    review_path = UI / 'review_audit.json'; raw = review_path.read_bytes(); reviews = json.loads(raw); audit_changes = []
    for event in reviews:
        rid = event.get('id')
        if rid not in affected:
            continue
        before = copy.deepcopy(event)
        decision_changed = synchronize_decision(event.get('decision'))
        if not decision_changed:
            for row in rows_by_review.get(rid, []):
                if synchronize_decision(event.get('decision'), row):
                    decision_changed = True
                    break
        # These are current materialized outcomes, indexed by stable review ID.
        if rid in outcomes:
            event['ui_outcomes'] = outcomes[rid]
        if decision_changed:
            event['reason'] = guard.REASON
            event['pooling_candidates'] = 0
        if event != before:
            event['trend_ci_review_correction'] = {
                'version': VERSION, 'reason': guard.REASON,
                'previous': {k: before[k] for k in ('reason', 'pooling_candidates', 'ui_outcomes') if k in before}}
            audit_changes.append({'id': rid, 'decision_corrected': decision_changed,
                                  'outcomes': len(event.get('ui_outcomes', []))})
    if audit_changes:
        after = encode(reviews); plan[review_path] = (raw, after)
        receipts.append({'path': str(review_path.relative_to(ROOT)), 'before_sha256': digest(raw),
                         'after_sha256': digest(after), 'changed_reviews': audit_changes})
    if not plan:
        print(json.dumps({'changed_files': 0, 'changed_selections': 0})); return {}
    manifest_path = UI / 'manifest.json'; raw = manifest_path.read_bytes(); manifest = json.loads(raw)
    manifest['reason_counts'] = dict(Counter(event['reason'] for event in reviews))
    manifest['trend_ci_review_correction'] = {'version': VERSION, 'audit': str(AUDIT.relative_to(ROOT)),
                                             'pooling_changed': False}
    after = encode(manifest); plan[manifest_path] = (raw, after)
    receipts.append({'path': str(manifest_path.relative_to(ROOT)), 'before_sha256': digest(raw), 'after_sha256': digest(after)})
    artifact_paths = list(UI.glob('subexposure_views/*/Plot/**/*'))
    artifact_paths += list((ROOT / 'static/trend_ci_2026_09_27').rglob('*'))
    hashes = {str(p.relative_to(ROOT)): digest(p.read_bytes()) for p in sorted(set(artifact_paths))
              if p.is_file() and p.suffix.lower() in {'.pdf', '.png', '.xlsx'}}
    report = {'version': VERSION, 'applied': apply, 'changed_selections': snapshots,
              'changed_review_decisions': sum(c['decision_corrected'] for c in audit_changes),
              'changed_review_outcomes': sum(c['outcomes'] for c in audit_changes),
              'affected_review_ids': sorted(affected), 'files': receipts,
              'pooling_changed': False, 'historical_sources_changed': False,
              'preserved_plot_workbook_sha256': hashes,
              'source_verification': [
                  {'pmid': '17019716', 'url': 'https://pubmed.ncbi.nlm.nih.gov/17019716/',
                   'finding': 'Abstract explicitly labels calcium highest-versus-lowest RR 0.6 p=0.023 as a trend test.'},
                  {'pmid': '9521437', 'url': 'https://pubmed.ncbi.nlm.nih.gov/9521437/',
                   'finding': 'Abstract explicitly labels vitamin D tertile RR 0.76 p=0.20 as a trend test.'},
                  {'pmid': '36432538', 'url': 'https://pmc.ncbi.nlm.nih.gov/articles/PMC9695943/',
                   'finding': 'Reported contrast CIs coexist with a separately labelled trend test; directly reported CIs remain unchanged.'}]}
    if apply:
        # Validate every baseline before writing any current artifact.
        assert all(p.read_bytes() == before for p, (before, after) in plan.items())
        for path, (before, after) in plan.items():
            path.write_bytes(after)
        assert all(digest((ROOT / p).read_bytes()) == h for p, h in hashes.items())
        AUDIT.parent.mkdir(parents=True, exist_ok=True); AUDIT.write_bytes(encode(report))
    print(json.dumps({k: v for k, v in report.items() if k not in {'files', 'preserved_plot_workbook_sha256', 'source_verification'}}))
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(); parser.add_argument('--apply', action='store_true')
    run(parser.parse_args().apply)
