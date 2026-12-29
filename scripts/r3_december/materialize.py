"""Replay the frozen R3 decisions into the combined site, without model access."""
from __future__ import annotations
import argparse
from collections import Counter, defaultdict
import gzip
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts import subexposure_policy as policy, web_lfs
from scripts.install_multicancer_revision import calculate, sha, write
from scripts.reconcile_screening_tracks import app_row
from scripts.r3_december.import_reviews import read, DEST, VERSION
import meta_analysis as engine

COMBINED = ROOT/'combined'
WEB = COMBINED/'provisional_ui'
BASES = {
    'ibd': COMBINED/'ibd_extension_2026-10-24/policy_views'/VERSION,
    'nonmalignant': COMBINED/'nonmalignant_extension_2026-09-10/interim_views'/VERSION,
    'web': WEB, 'canonical': COMBINED
}
HIERARCHY = read(ROOT/'data/exposure_hierarchy.json')
PARENTS = {parent: set(policy.descendants(parent,HIERARCHY))
           for parent in {p for values in HIERARCHY.values() for p in values}}
PREPRINT = '32814947|Red meat|Colorectal cancer'


def checkpoint():
    with gzip.open(DEST/'records.json.gz') as stream:
        return json.load(stream)


def website_row(record, index=None):
    """One study per direct context. Retain alternatives in the full evidence."""
    candidates = [record['extraction'] or {}, *record['additional_extractions']]
    def rank(item):
        i,e = item
        # Preserve the chosen primary whenever usable. If it is unusable,
        # prefer an adjusted alternative over an unadjusted one.
        return (not e.get('policy_poolable'), bool(i),
                not e.get('effect_is_adjusted'), e.get('effect_size') is None, i)
    idx, ex = min(enumerate(candidates), key=rank)
    if index is not None:
        idx, ex = index, candidates[index]
    row = app_row(dict(source_record=record, extraction=ex, pair_index=idx,
                       source='astra63_ultra' if record.get('provisional_review_id') else 'r3_astra63',
                       source_estimate_index=idx,
                       requires_key_review=False, key_differences=[], nonkey_fills=[], p_resolution=None))
    row['r3_chatgpt_fallback'] = record['r3_chatgpt_fallback']
    row['r3_source_location'] = ex.get('source_location')
    row['r3_additional_estimate_count'] = len(candidates)-1
    if record.get('provisional_review_id'):
        row['provisional_review_id'] = record['provisional_review_id']
        row['manual_review_pending'] = True
        if record['provisional_review_id'] == 'C2264':
            row['sex_pair_unverified'] = True
    if row['Quality Score']=='Fair' and ex.get('policy_poolable'):
        row['display_only_reason'] = 'Eligible study; JBI Fair is below the default pooling threshold.'
    if (engine.is_nonmalignant_disease(record['cancer']) and engine.baseline_risk_for_disease(record['cancer']) is None
            and row['Effect Type'] not in ('RR','IRR')):
        row.update(policy_poolable=False,manual_poolable=False,final_status='ELIGIBLE_NOT_POOLABLE',
                   display_only_reason='No reference risk is available for effect-size conversion.')
    if record.get('astra_pooling_hold'):
        row.update(policy_poolable=False,manual_poolable=False,scientific_hold=True,
                   display_only_reason=record['astra_pooling_hold'],final_status='ELIGIBLE_NOT_POOLABLE')
    return engine.add_estimated_cases_to_row(row,record['cancer'])


def website_rows(record):
    if record.get('provisional_review_id') in ('C2264','C1093'):
        return [website_row(record, i) for i in (0,1)]
    return [website_row(record)]


def totals(folder):
    counts = Counter(contexts=0,visible_rows=0,pooling_rows=0)
    for path in folder.glob('*/*_incidence_true_all.json'):
        rows = read(path)['studies']
        counts.update(contexts=1,visible_rows=len(rows),pooling_rows=len(policy.pooling_rows(rows)))
    return dict(counts)


def update_caches(base, records, cancer, *, revision=None):
    direct = base if cancer else base/'Cached_results'
    exemplar = read(next(direct.glob('*/*_incidence_true_all.json')))
    scopes = defaultdict(set)
    fresh = defaultdict(list)
    seen = set()
    for r in records.values():
        scopes[r['cancer']].add(r['exposure'])
        if r['final_status'] != 'EXCLUDE':
            fresh[r['cancer'],r['exposure']].extend(website_rows(r))
    suffixes = ('true_all','true_core') if cancer else ('true_all','true_core','false_all','false_core')
    def save_packets(folder, exposure, disease, rows, mode=None):
        directory = folder/policy.key(exposure)
        prefix = policy.key(disease)+'_incidence_'
        source = directory/(prefix+'true_all.json')
        if source.exists():
            packet = read(source)
        else:
            if not rows:
                return
            packet = {key:exemplar[key] for key in ('canonical_track','publication_metadata','screening_coverage','combined_reconciliation') if key in exemplar}
            packet.update(exposure=exposure, cancer=disease, disease=disease, endpoint='Incidence', outcome='Incidence')
        assert (packet['exposure'],packet['cancer'])==(exposure,disease)
        packet['r3_revision'] = VERSION
        if revision:
            packet['provisional_review_revision'] = revision
        if mode:
            packet['include_subexposures'] = mode
        if 'requires_key_review' in packet:
            packet['requires_key_review'] = any(r.get('requires_key_review') for r in rows)
        previous = packet.get('multicancer_revision_version')
        # Modes sharing identical populations can reuse the same analysis.
        sig = tuple((r.get('Record ID'),r.get('subexposure_pooling_selected')) for r in rows)
        if sig not in calculations:
            try:
                calc = calculate(packet,rows)
            except ValueError as exc:
                raise ValueError((exposure,disease,mode,str(exc)[:250])) from exc
            calculations[sig] = {k:calc.get(k) for k in ('headline','screening_stats','summary_html','plot_url','funnel_plot_url','baujat_plot_url')}
        packet.update(calculations[sig],studies=rows)
        for suffix in suffixes:
            write(directory/(prefix+suffix+'.json'), packet)
        if not mode:
            current = [r for r in rows if r.get('context_id') in records]
            assert len(current)==len({(r['context_id'],r.get('combined_source_estimate_index')) for r in current})
            seen.update(r['context_id'] for r in current)
    for disease, names in sorted(scopes.items()):
        print(base.name, disease,len(names),flush=True)
        sources = {}
        for path in direct.glob('*/'+policy.key(disease)+'_incidence_true_all.json'):
            packet = read(path)
            sources[packet['exposure']] = packet['studies']
        targets = names | {parent for parent,children in PARENTS.items() if children & names}
        for exposure in sorted(targets):
            calculations = {}
            if exposure in names:
                keep = [r for r in sources.get(exposure,[]) if r.get('context_id') not in records]
                rows = keep + fresh[disease,exposure]
                rows = policy.project_rows({exposure:rows},exposure,HIERARCHY,False)
                save_packets(direct,exposure,disease,rows)
                sources[exposure] = rows
        for exposure in sorted(targets):
            calculations = {}
            for mode in ('no','yes'):
                rows = policy.project_rows(sources,exposure,HIERARCHY,mode=='yes')
                save_packets(base/'subexposure_views'/mode/'Cached_results',exposure,disease,rows,mode)
    assert seen=={k for k,r in records.items() if r['final_status']!='EXCLUDE'}
    for mode in ('yes','no'):
        view = base/'subexposure_views'/mode
        cache = view/'Cached_results'
        counts = totals(cache)
        print(base.name,mode,counts,flush=True)
        for path in [view/'manifest.json',cache/'_subexposure_manifest.json']:
            if path.exists():
                write(path,dict(read(path),counts=counts,r3_revision=VERSION))


def update_effective(base, records):
    path = base/'effective_results.json'
    value = read(path)
    assert set(records)<={r['context_id'] for r in value['results']}
    value.update(r3_revision=VERSION,results=[records.get(r['context_id'],r) for r in value['results']])
    write(path,value)


def seal():
    entries = checkpoint()
    records = {e['record']['context_id']:e['record'] for e in entries
               if not e['protected'] and e['record']['context_id']!=PREPRINT}
    path = WEB/'pending_manifest.json'
    pending = read(path)
    pending['rows'] = [r for r in pending['rows'] if (r.get('source_row') or {}).get('Context ID') not in records]
    write(path,pending)
    audit = [r for r in read(WEB/'review_audit.json') if r.get('context_id') not in records]
    write(WEB/'review_audit.json',audit)
    manifest = read(WEB/'manifest.json')
    manifest.update(r3_revision=VERSION,r3_reviewed_contexts=len(entries),
                    pending_rows=len(pending['rows']),frozen_pending_rows=len(pending['rows']),
                    supplemental_pending_rows=0,pending_manifest_sha256=sha(path),
                    reason_counts=dict(Counter(r.get('reason') for r in audit)))
    manifest['subexposure_modes'] = {mode:read(WEB/'subexposure_views'/mode/'manifest.json')['counts'] for mode in ('yes','no')}
    counts = totals(WEB)
    manifest['materialization'].update(cache_files=counts['contexts']*2,
                                       displayed_rows=counts['visible_rows'],pooling_rows=counts['pooling_rows'],errors=[])
    for source in [COMBINED/'effective_results.json',DEST/'records.json.gz',DEST/'decisions.json.gz']:
        manifest['protected_source_hashes'][str(source.relative_to(ROOT))] = sha(source)
    write(WEB/'manifest.json',manifest)
    from scripts.provisional_ui_runtime import ready
    assert ready(ROOT)
    print('Sources verified. Packaging release.',flush=True)
    web_lfs.package(ROOT)


def run(target):
    if target=='seal':
        return seal()
    cancer = target in ('web','canonical')
    domain = 'cancer' if cancer else target
    records = {e['record']['context_id']:e['record'] for e in checkpoint()
               if e['domain']==domain and not e['protected'] and e['record']['context_id']!=PREPRINT}
    base = BASES[target]
    update_caches(base,records,cancer)
    if cancer:
        update_effective(base,records)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('target',choices=[*BASES,'seal'])
    run(parser.parse_args().target)
