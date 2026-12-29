"""Apply December 28 Astra 6.3 decisions and temporary ChatGPT fallbacks.

The frozen input contains only the requested contexts. The original manual,
ChatGPT, Astra and R3 review files remain historical evidence.
"""
from collections import Counter
from hashlib import sha256
from pathlib import Path
import argparse
import json
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import poolability_policy, provisional_ui_runtime, web_lfs
from scripts.r3_december import materialize as site
from scripts.r3_december.import_reviews import read
from scripts.install_multicancer_revision import sha, write
from scripts.wald_interval import verified_interval
from scripts.astra_review_priority import reconcile

VERSION = 'chatgpt_review_2026-12-28'
DEST = ROOT / 'combined' / VERSION
CHOICES = DEST / 'choices.json'
SCOPE_SHA = '6ced22027533eabf782b9b752d0361ae75f15b3cc1df416a566094d33c9eccef'


def choices():
    data = read(CHOICES)
    keys = [(r['review_id'], r['context_id']) for r in data]
    if sha256(json.dumps(keys, ensure_ascii=False).encode()).hexdigest() != SCOPE_SHA:
        raise ValueError('The review ID and article context list changed')
    return data


def normalize(raw, location):
    ex = poolability_policy.normalize(raw)
    if location and not ex.get('source_location'):
        ex['source_location'] = location
    issues = poolability_policy.issues(ex)
    ci = ex.get('ci_provenance')
    if isinstance(ci, dict) and any(ci.get(k) is False for k in ('same_model','same_estimate','same_stratum')):
        issues.append('inconsistent_ci_provenance')
    if not verified_interval(ex):
        # Preserve the historical computation only in the source checkpoint.
        # It cannot serve as a reported interval in a downstream analysis.
        for field in ('ci_lower', 'ci_upper', 'ci_level', 'ci_level_imputed', 'ci_method', 'ci_source_p_value'):
            ex.pop(field, None)
        issues.append('unverified_wald_interval')
    ex['policy_poolable'] = not issues
    if issues:
        ex['missing_key_fields'] = issues
    return ex


def records():
    historical = {r['record']['context_id']:r for r in site.checkpoint()}
    result = {}
    for item in choices():
        cid = item['context_id']
        pmid, exposure, disease = cid.split('|')
        prior = historical.get(cid, {})
        if prior.get('protected') or cid == site.PREPRINT:
            raise ValueError('Protected decision: ' + cid)
        original = item['status']
        # Preserve the earlier Astra 6.3 field decisions where Ultra confirms
        # the same direct result or still requires the missing source.
        if prior:
            assert item['review_id'].startswith('R')
            result[cid] = prior['record']
            continue
        estimates, jbi, hold = reconcile(item)
        variants = [normalize(x, item.get('source_location')) for x in estimates]
        pool = (not hold and jbi and jbi['grade'] in ('Moderate', 'Good')
                and any(e['policy_poolable'] for e in variants))
        final = 'INCLUDE_META' if pool else 'ELIGIBLE_NOT_POOLABLE'
        entry = dict(item['publication'], context_id=cid, pmid=pmid, exposure=exposure,
                     direct_exposure=exposure, cancer=disease, disease=disease, outcome='Incidence',
                     reason=item['astra63']['finding'], eligibility='PENDING_MANUAL_REVIEW' if hold else 'INCLUDE',
                     final_status=final, full_text_status=final, exclusion_code=None,
                     poolable_after_policy=bool(pool), decision_origin='astra63_ultra_2026-12-28', manual_review_pending=True,
                     provisional_review_id=item['review_id'], review_status_before_ci_policy=original,
                     astra_pooling_hold=hold, r3_chatgpt_fallback=[],
                     jbi=jbi, extraction=variants[0],
                     additional_extractions=variants[1:])
        result[cid] = entry
    return result


def by_target(target, all_records):
    domain = 'cancer' if target in ('canonical', 'web') else target
    return {r['context_id']:all_records[r['context_id']] for r in choices() if r['domain'] == domain}


def apply(target):
    base = site.BASES[target]
    selected = by_target(target, records())
    cancer = target in ('web', 'canonical')
    if cancer:
        existing = read(base/'effective_results.json')['results']
        matches = [r for r in existing if r['context_id'] in selected]
        if len(matches) != len(selected) or any(r.get('manual_review') for r in matches):
            raise ValueError('Missing or manually adjudicated target')
        del existing
    # Excluded extension records are already absent. Leave their scopes alone.
    changed = {k:r for k,r in selected.items() if cancer or r['final_status'] != 'EXCLUDE'}
    if changed:
        site.update_caches(base, changed, cancer, revision=VERSION)
    if cancer:
        site.update_effective(base, selected)
    print(target, Counter(r['final_status'] for r in selected.values()))


def seal():
    base = site.BASES['web']
    manifest = read(base/'manifest.json')
    manifest['astra63_priority_review'] = dict(version=VERSION, articles=47, contexts=56,
                                                  source=str(CHOICES.relative_to(ROOT)))
    for source in (CHOICES, site.COMBINED/'effective_results.json'):
        manifest['protected_source_hashes'][str(source.relative_to(ROOT))] = sha(source)
    for mode in ('yes','no'):
        manifest['subexposure_modes'][mode] = read(base/'subexposure_views'/mode/'manifest.json')['counts']
    counts = site.totals(base)
    manifest['materialization'].update(cache_files=counts['contexts']*2, displayed_rows=counts['visible_rows'],
                                       pooling_rows=counts['pooling_rows'], errors=[])
    write(base/'manifest.json',manifest)
    if not provisional_ui_runtime.ready(ROOT):
        raise ValueError('Website manifest verification failed')
    web_lfs.package(ROOT)


def verify():
    selected = records()
    inputs = {x['context_id']: x for x in choices()}
    outcomes = []
    for target,base in site.BASES.items():
        subset = by_target(target,selected)
        cancer = target in ('canonical','web')
        if cancer:
            saved = {r['context_id']:r for r in read(base/'effective_results.json')['results']
                     if r['context_id'] in subset}
            assert saved == subset, target
        folders = [base if cancer else base/'Cached_results']
        folders += [base/'subexposure_views'/m/'Cached_results' for m in ('yes','no')]
        for cid,record in subset.items():
            key = site.policy.key
            p = key(record['cancer']) + '_incidence_'
            excluded = record['final_status'] == 'EXCLUDE'
            expected = [] if excluded else site.website_rows(record)
            suffixes = ['true_all','true_core'] if cancer else ['true_all','true_core','false_all','false_core']
            for folder in folders:
                for suffix in suffixes:
                    path = folder/key(record['exposure'])/(p + suffix + '.json')
                    rows = read(path)['studies'] if path.exists() else []
                    hits = [r for r in rows if r.get('context_id') == cid]
                    assert len(hits) == len(expected), (cid,path,len(hits))
                    for actual, required in zip(hits, expected):
                        for name in ('combined_source','Record ID','Effect Size','Lower CI','Upper CI','Cases',
                                     'Quality Score','Sample Size','decision_origin','provisional_review_id','Gender'):
                            assert actual.get(name) == required.get(name), (cid, name, path)
                    assert len(site.policy.pooling_rows(hits)) == len(site.policy.pooling_rows(expected)), (cid,path)
            if target == 'canonical':
                continue
            item = inputs[cid]
            if excluded:
                result = 'pending_eligibility'
            elif len(expected) == 2 and site.policy.pooling_rows(expected):
                result = 'sex_specific_only'
            else:
                result = 'eligible' if site.policy.pooling_rows(expected) else 'display_only'
            outcomes.append(dict(review_id=item['review_id'], context_id=cid, view=target,
                                 chatgpt_status=item['status'], astra_status=item['astra63']['status'], website=result,
                                 reason=(expected[0].get('display_only_reason') if expected else
                                         'Incidence eligibility remains unresolved.')))
    assert len(outcomes)==56 and len({r['context_id'].split('|')[0] for r in outcomes})==47
    counts = Counter(r['website'] for r in outcomes)
    report = dict(version=VERSION, choices_sha256=sha(CHOICES), articles=47, contexts=56,
                  counts=counts, basis='Direct website contexts before user filters or cohort selection.',
                  comparisons=sorted(outcomes,key=lambda x:x['review_id']))
    print(report['counts'])
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=[*site.BASES, 'seal', 'verify', 'report'])
    args = parser.parse_args()
    if args.action == 'seal':
        seal()
    elif args.action == 'verify':
        assert verify() == read(DEST/'application.json')
    elif args.action == 'report':
        write(DEST/'application.json', verify())
    else:
        apply(args.action)
