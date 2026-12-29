"""Check field coverage and compare the frozen R3 records with the published views."""
import argparse
from collections import Counter
import csv
import gzip
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts.r3_december.materialize import BASES, DEST, PREPRINT, VERSION, checkpoint, policy, read, sha, write
from scripts import provisional_ui_runtime, web_lfs
from scripts.poolability_policy import issues
from scripts.wald_interval import complete_ratio_row


def rows_in(cache, ids):
    result = {}
    for path in cache.glob('*/*_incidence_true_all.json'):
        data = read(path)
        for row in data['studies']:
            cid = row.get('context_id')
            if cid not in ids or row.get('subexposure_inherited'):
                continue
            assert cid == '|'.join([str(row['PMID']),data['exposure'],data['cancer']]), (path,cid)
            assert cid not in result, (path,cid)
            result[cid] = row
    return result


def verify(csv_path=None):
    assert provisional_ui_runtime.ready(ROOT)
    data = checkpoint()
    with gzip.open(DEST/'decisions.json.gz') as stream:
        decisions = json.load(stream)
    unresolved = {k for k,d in decisions.items() if d[3]=='Unresolved'}
    assert len(data)==2722 and len(decisions)==29483 and len(unresolved)==69
    assert {k for e in data for k in e['record']['r3_chatgpt_fallback']}==unresolved
    assert len({e['record']['context_id'] for e in data}) == len(data)
    counts = Counter()
    protected = []
    table = []
    for target,base in BASES.items():
        cancer = target in ('canonical','web')
        group = 'cancer' if cancer else target
        recs = {e['record']['context_id']:e['record'] for e in data if e['domain']==group}
        deferred = {e['record']['context_id'] for e in data if e['protected']}
        ids = set(recs) - deferred - {PREPRINT}
        displayed = {cid for cid in ids if recs[cid]['final_status']!='EXCLUDE'}
        direct = rows_in(base if cancer else base/'Cached_results', ids)
        assert set(direct)==displayed, (target,sorted(set(direct)^displayed)[:10])
        for mode in ('yes','no'):
            projected = rows_in(base/'subexposure_views'/mode/'Cached_results',ids)
            assert set(projected)==displayed, (target,mode,sorted(set(projected)^displayed)[:10])
            for cid,row in projected.items():
                for k in ['Record ID','Effect Size','Lower CI','Upper CI','Sample Size','Cases','Quality Score',
                          'policy_poolable','subexposure_pooling_selected','r3_chatgpt_fallback']:
                    assert row[k]==direct[cid][k], (cid,k,mode)
        if cancer:
            effective = read(base/'effective_results.json')['results']
            current = {r['context_id']:r for r in effective if r['context_id'] in ids}
            assert current=={cid:recs[cid] for cid in ids}
            del effective, current
        if target=='canonical':
            continue
        for cid,r in recs.items():
            row = direct.get(cid,{})
            if cid in deferred:
                protected.append(cid)
                outcome = 'Prior manual decision retained'
            elif cid==PREPRINT:
                outcome = 'Preprint option only'
            elif cid not in displayed:
                outcome = 'Excluded'
            else:
                assert row['decision_origin']==VERSION and row['r3_chatgpt_fallback']==r['r3_chatgpt_fallback']
                ex = [r['extraction'],*r['additional_extractions']][row['combined_source_estimate_index']]
                for k,field in [('Sample Size','total_n'),('Cases','cases'),('Original Effect Size','effect_size'),
                                ('Original Lower CI','ci_lower'),('Original Upper CI','ci_upper')]:
                    assert row.get(k)==ex.get(field), (cid,k,row.get(k),ex.get(field))
                assert r['jbi']['grade']==row['Quality Score']
                # Reconcile the December 21 counts against the sealed screen.
                # Check the current projection independently of those counts.
                selected = bool(policy.pooling_rows([row]))
                wald_hold = (r['final_status']=='INCLUDE_META' and
                             issues(ex) == ['confidence_interval_or_exact_target_p_value'])
                if wald_hold:
                    checked = complete_ratio_row(row)
                    assert checked.get('ci_verification_failed') and not policy.pooling_rows([checked]), cid
                    if not selected:
                        assert row.get('ci_verification_failed') and row['ui_display_only']
                        assert not row['policy_poolable'] and not row['subexposure_pooling_selected']
                if selected or wald_hold:
                    assert not issues(ex,sealed_p_required_n=True) and ex['policy_poolable']
                    assert wald_hold or not issues(ex), cid
                    assert row['Quality Score'] in ('Moderate','Good')
                    assert 0 < row['Lower CI'] <= row['Effect Size'] <= row['Upper CI']
                    assert row['Lower CI']<row['Upper CI']
                    assert r['final_status']=='INCLUDE_META'
                    outcome = 'Selected for pooling'
                    if row['Sample Size'] is None:
                        counts['Selected with missing N'] += 1
                elif r['final_status']=='INCLUDE_META':
                    assert row.get('display_only_reason','').startswith('No reference risk'), cid
                    outcome = 'Displayed, no reference risk for conversion'
                elif row['Quality Score']=='Fair':
                    outcome = 'Displayed, Fair'
                else:
                    outcome = 'Displayed, quantitative or scope restriction'
            counts[outcome] += 1
            table.append([r['pmid'],r['exposure'],r['cancer'],outcome,row.get('Quality Score'),
                          row.get('Effect Type'),row.get('Effect Size'),row.get('Lower CI'),row.get('Upper CI'),
                          row.get('Sample Size'),row.get('Cases'),len(r['r3_chatgpt_fallback']),
                          ' | '.join(decisions[k][1] for k in r['r3_chatgpt_fallback'])])
    assert len(table)==2722
    if csv_path:
        with csv_path.open('w',encoding='utf-8-sig',newline='') as file:
            writer = csv.writer(file)
            writer.writerow(['PMID','Exposure','Disease','Direct website result','JBI grade','Measure','Effect',
                             'Lower CI','Upper CI','Sample size','Cases','Provisional ChatGPT fields','Field names'])
            writer.writerows(sorted(table,key=lambda row:(int(row[0]),row[1],row[2])))
    for relative,meta in web_lfs.load_manifest(ROOT)['files'].items():
        assert sha(ROOT/relative)==meta['sha256']
        assert sha(ROOT/meta['bundle'])==meta['bundle_sha256']
    report = dict(version=VERSION, paired_contexts=len(data), pmids=len({row[0] for row in table}),
                  reviewed_fields=len(decisions), chatgpt_fallback_fields=len(unresolved),
                  chatgpt_fallback_pmids=len({row[0] for row in table if row[-2]}),
                  protected_contexts=sorted(protected), preprint_only=PREPRINT,
                  counts=dict(counts), counts_basis='Direct website contexts before optional cohort, subgroup, and case filters. Missing N is a subset of selected contexts.',
                  checkpoint_sha256={f.name:sha(f) for f in sorted(DEST.glob('*.json.gz'))})
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--csv',type=Path)
    parser.add_argument('--write',action='store_true')
    options = parser.parse_args()
    report = verify(options.csv)
    web = BASES['web']
    release = read(web/'manifest.json')
    summaries = {}
    for mode in ('yes','no'):
        root = web/'subexposure_views'/mode/'Plot'
        scopes = read(root/'summary_manifest.json')['scopes']
        files = {filename for scope in scopes.values() for plot in scope['plots'].values()
                 if plot['available'] for filename in plot['locales'].values()}
        assert all((root/name).is_file() for name in files)
        summaries[mode] = dict(scopes=len(scopes),pdfs=len(files))
    if options.write:
        write(web/'manifest.json',dict(release,summary_modes=summaries))
        write(DEST/'application.json',report)
    else:
        assert release['summary_modes']==summaries
        assert read(DEST/'application.json')==report
    print(json.dumps(report,indent=2))
