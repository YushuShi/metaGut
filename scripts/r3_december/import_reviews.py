"""Freeze the field-level R3 decisions. Uses only the offline paired-review archives."""
from __future__ import annotations
import argparse
from collections import Counter, defaultdict
from copy import deepcopy
from functools import lru_cache
import gzip
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts import poolability_policy as policy
from scripts.astra_fulltext_common import is_human
from scripts.r3_december.corrections import apply_bundle
from scripts.r3_december.scalars import apply_scalar
from scripts.r3_december.overrides import adjust

DEST = ROOT / 'combined/r3_2026-12-21'
VERSION = 'r3_2026-12-21'
STATUS = 'Eligibility or poolability'
PRIMARY = 'Primary estimate selection'
SINGLE = 'Primary extraction'
ADD = 'Additional extraction'
UNMATCHED = 'Unmatched additional extraction'
JBI = 'JBI threshold'
EXCLUDED = 'EXCLUDE'
POOL = 'INCLUDE_META'
DISPLAY = 'ELIGIBLE_NOT_POOLABLE'
META = ('pmid', 'pmcid', 'published_date', 'title', 'authors', 'journal', 'pubmed_url')
LIMIT = {'case_control': 10, 'cohort': 11, 'cross_sectional': 8, 'rct': 13}


def read(path):
    return json.loads(path.read_bytes())


def save(name, value):
    DEST.mkdir(exist_ok=True)
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    (DEST / name).write_bytes(gzip.compress(raw, compresslevel=6, mtime=0))


def metadata(outputs, ids):
    sources = {}
    protected = set()
    for r in read(ROOT / 'combined/provisional_ui/effective_results.json')['results']:
        cid = r['context_id']
        if cid in ids:
            sources[cid] = ('cancer', {k:r.get(k) for k in META})
            if is_human(r):
                protected.add(cid)
    for group, folder in [('ibd', 'ibd_extension_2026-10-24'),
                          ('nonmalignant', 'nonmalignant_extension_2026-09-10/operational_continuations/r2_completed_subset_2026-09-14')]:
        for file in ['second_screen.json', 'validation/claude_r2_results.json']:
            rr = read(outputs.parent / 'data/monthly_updates' / folder / file)['results']
            for r in rr.values() if isinstance(rr, dict) else rr:
                if r['context_id'] in ids:
                    sources.setdefault(r['context_id'], (group, {k:r.get(k) for k in META}))
    assert ids == set(sources), sorted(ids - set(sources))[:10]
    return sources, protected


def quality(jbi, correction):
    if correction and correction['pick'] == 'JBI':
        typ, codes = correction['value'].split()
        assert len(codes) == LIMIT[typ]
        mapping = dict(Y='Yes', U='Unclear', N='No', X='NA')
        answers = {'q'+str(i+1):mapping[ch] for i,ch in enumerate(codes.ljust(13,'X'))}
    elif jbi:
        typ, answers = jbi['checklist_type'], jbi['answers']
    else:
        return None
    n = LIMIT[typ]
    count = sum(answers['q'+str(i+1)] == 'Yes' for i in range(n))
    score = 100 * count / n
    return dict(checklist_type=typ, answers=answers, score_percent=round(score, 2),
                grade='Good' if score > 80 else ('Moderate' if score >= 51 else 'Fair'))


def selection(x):
    return 'A' if x['pick'] == 'Unresolved' else x['pick']


def name(i):
    return 'Additional '+str(i) if i else 'Primary'


def clean(raw):
    ex = deepcopy(raw)
    # Retain the source locator and numerical provenance, not article text.
    for obj in [ex, ex.get('ci_provenance'), ex.get('p_value_provenance')]:
        if isinstance(obj, dict):
            obj.pop('supporting_text', None)
    return ex


def normalize(raw):
    ex = policy.normalize(clean(raw))
    issues = policy.issues(ex)
    ci = ex.get('ci_provenance') or {}
    if ex.get('ci_lower') is not None and any(ci.get(k) is False for k in ['same_estimate','same_model','same_stratum']):
        issues.append('inconsistent_ci_provenance')
    ex['policy_poolable'] = not issues
    if issues:
        ex['missing_key_fields'] = issues
    model = str(ex.get('adjusted_model') or '')
    if re.search(r'\b(adjusted|multivaria\w+|controlled for)\b', model, re.I) and not re.search(r'\b(not adjusted|unadjusted|crude|univariate)\b', model, re.I):
        ex['effect_is_adjusted'] = True
    return ex


def estimates(compare, a, b, questions):
    aa, bb = map(compare.estimates, (a, b))
    fields = defaultdict(list)
    main = {}
    for key,q,x in questions:
        field = q['field']
        if field in (STATUS, SINGLE, PRIMARY, JBI, 'Exclusion reason'):
            main[field] = (key,x)
        else:
            fields[q['estimate'].split(' | ')[0]].append((key,field,x))
    result = []

    def add(row, src, first=False):
        if row:
            entry = dict(row)
            if not entry.get('source_location'):
                entry['source_location'] = src.get('source_location')
            if first:
                result.insert(0,entry)
            else:
                result.append(entry)

    def bundle(k,x,row):
        if selection(x) == 'Omit':
            return None
        if x['pick'] == 'Corrected':
            return dict(apply_bundle(row, x['value'], key=k), source_location=x['loc'])
        return row

    if not aa or not bb:
        vals, src, side = (aa,a,'A') if aa else (bb,b,'B')
        for i, row in enumerate(vals):
            if i:
                [(k,_,x)] = fields.pop(name(i))
            else:
                k,x = main[SINGLE]
            if selection(x) in (side, 'Corrected'):
                add(bundle(k,x,row),src)
    else:
        matched, left, right = compare.match(aa,bb)
        k, primary = main.get(PRIMARY, ('', {'pick':'A'}))
        choice = selection(primary)
        aligned = set()
        for i,j in matched:
            label = ('ChatGPT '+name(i)+' / Claude '+name(j)) if i or j else 'Primary'
            diff = fields.pop(label, [])
            if any(x['pick']=='Both distinct' for _,_,x in diff):
                add(aa[i],a,i==0 and choice!='B')
                add(bb[j],b,j==0 and choice=='B')
            else:
                prefer_b = not j and choice=='B'
                row = bb[j] if prefer_b else aa[i]
                for key,field,x in diff:
                    row = apply_scalar(row,field,x,aa[i],bb[j],key=key)
                add(row,b if prefer_b else a,prefer_b or (not i and choice!='B'))
            aligned.update([('A',i),('B',j)])
        if PRIMARY in main:
            for side, vals, src in [('A',aa,a),('B',bb,b)]:
                if (side,0) in aligned and choice!='Corrected':
                    continue
                if choice in (side,'Both distinct') or (side=='A' and choice in ('Equivalent','Corrected')):
                    add(bundle(k,primary,vals[0]),src,choice!='Both distinct' or side=='A')
        primary_fields = fields.pop('Primary',[])
        if result:
            for key,field,x in primary_fields:
                result[0] = apply_scalar(result[0],field,x,aa[0],bb[0],key=key)
        duplicates = []
        for who, side, vals, src, indices in [('ChatGPT','A',aa,a,left),('Claude','B',bb,b,right)]:
            for i in indices:
                if not i:
                    continue
                [(k,_,x)] = fields.pop(who+' '+name(i))
                if selection(x) in (side, 'Corrected','Equivalent'):
                    add(bundle(k,x,vals[i]),src)
                elif x['pick']=='Duplicate':
                    duplicates.append((k,x,vals[i],src))
        # Some synonymous extractions are both marked duplicates. Keep a
        # single copy if there is no corresponding numerical row yet.
        for k,x,row,src in duplicates:
            if k=='20023':
                row = dict(apply_bundle(row,x['value'],key=k),source_location=x['loc'])
            if row.get('effect_size') and not any(compare.numeric(row)==compare.numeric(other) or
                    (other.get('effect_size')==row['effect_size'] and other.get('effect_type')==row.get('effect_type')
                     and not all(row.get(n) for n in ('ci_lower','ci_upper'))) for other in result):
                if any(src is not t and compare.numeric(row)==compare.numeric(r) for _,_,r,t in duplicates) or k=='20023':
                    add(row,src)
    assert not fields, (a['context_id'],list(fields)[:3])
    sk, sx = main.get(STATUS, ('', {}))
    if sx.get('pick')=='Corrected' and SINGLE not in main and PRIMARY not in main:
        if sk in ('1157','1171'):
            add(dict(apply_bundle({},sx['value'],key=sk), adjusted_model='Matched univariate', source_location='Table II'),a)
            add(dict(effect_type='OR',effect_size=3.4,ci_lower=.8,ci_upper=14.6, total_n=None,cases=None,
                     adjusted_model='Adjusted',source_location='Table IV',comparison_group='Alcohol consumption'),a,True)
        elif sk=='3664':
            add(apply_bundle({},sx['value'],key=sk),a,True)
        elif len(sx['value'].split())>1 and result:
            result[0] = bundle(sk,sx,result[0])
    if a['context_id']=='11075886|Vitamin C|Stomach cancer' and not any(r.get('effect_size')==.6 and r.get('ci_lower')==.3 for r in result):
        add(dict(effect_type='OR', effect_size=.6,ci_lower=.3,ci_upper=1.,total_n=None,cases=None,
                 comparison_group='Highest',reference_group='Lowest',adjusted_model='Adjusted vitamin C marginal',source_location='Table 6'),a,True)
    return [normalize(r) for r in result]


def adjudicate(qa,compare,a,b,questions,meta):
    by_field = {q['field']:(k,x) for k,q,x in questions}
    k,x = by_field.get(STATUS,by_field.get('Exclusion reason',('',{'pick':'A'})))
    src = b if selection(x)=='B' else a
    decision = qa.disposition(k,x) if STATUS in by_field and x['pick']!='Unresolved' else src['status']
    jk,jx = by_field.get(JBI,('',{}))
    if jx.get('pick')=='Omit':
        decision = EXCLUDED
        x = jx
    reason = x.get('why') if x['pick'] in ('Corrected','Omit','Both distinct') else src['reason']
    record = dict(meta,context_id=a['context_id'],pmid=a['pmid'],exposure=a['exposure'],direct_exposure=a['exposure'],
                  cancer=a['disease'],disease=a['disease'],outcome=a['outcome'],decision_origin=VERSION,
                  reason=reason,needs_full_text=False,review_status_before_ci_policy=decision,
                  r3_chatgpt_fallback=[k for k,q,x in questions if x['pick']=='Unresolved'])
    if decision == EXCLUDED:
        return dict(record,eligibility=EXCLUDED,final_status=EXCLUDED,full_text_status=EXCLUDED,
                    exclusion_code=src.get('exclusion_code'),poolable_after_policy=False,
                    extraction=None, additional_extractions=[],jbi=None)
    assert decision in (POOL,DISPLAY)
    jbi = quality(src.get('jbi') or b.get('jbi') or a.get('jbi'),jx)
    rows = estimates(compare,a,b,questions)
    good = bool(jbi and jbi['grade']!='Fair')
    usable = [r for r in rows if r['policy_poolable']]
    final = POOL if good and usable else DISPLAY
    record.update(eligibility='INCLUDE',final_status=final,full_text_status=final,jbi=jbi,
                  poolable_after_policy=final==POOL,extraction=rows[0] if rows else {},
                  additional_extractions=rows[1:])
    return record


def run(outputs):
    n = outputs/'r3_2026-12-21'
    sys.path[:0] = [str(outputs/'r3_astra63_2026-12-21'),str(outputs/'r3_2026-12-18'),str(outputs.parent/'temp')]
    import qa, compare
    ids = read(n/'pairs.json')
    index = read(n/'verified_index.json')
    decisions = qa.reviewed()
    flags = defaultdict(list)
    ledger = {}
    assert qa.Q.keys()==decisions.keys()
    for k,q in qa.Q.items():
        x = decisions[k]
        flags[q['cid']].append((k,q,x))
        ledger[k] = [q['cid'],q['field'],q['estimate'],x['pick'],x.get('value'),x.get('loc'),x.get('why')]
    all_ids = {cid for group in ids.values() for cid in group}
    assert set(flags)<=all_ids and len(all_ids)==2722
    sources, protected = metadata(outputs,all_ids)

    @lru_cache(16)
    def packet(pid,aid):
        path = outputs/('r3_'+index[aid]['folder'])/'verified'/pid/(aid+'.json')
        return {x['context_id']:x for x in read(path)['results']}

    records = []
    for pid, group in ids.items():
        for cid, pair in group.items():
            domain, meta = sources[cid]
            a,b = [packet(pid,pair[role])[cid] for role in ('luna','haiku')]
            r = adjust(adjudicate(qa,compare,a,b,flags[cid],meta))
            records.append(dict(domain=domain,protected=cid in protected,review_ids=pair,record=r))
    save('decisions.json.gz',ledger)
    save('records.json.gz',records)
    print('Protected', sorted(protected))
    print(Counter((entry['domain'],entry['record']['final_status']) for entry in records))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--outputs',required=True,type=Path)
    run(parser.parse_args().outputs.resolve())
