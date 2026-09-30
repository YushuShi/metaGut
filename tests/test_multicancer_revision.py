import copy
import hashlib
import json
from pathlib import Path
import sys

import pytest
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts import multicancer_revision as revision
from scripts import subexposure_policy as policy
from scripts import reconcile_screening_tracks as reconcile


def records():
    return {e['context_id']:e['record'] for e in revision.load(ROOT/'combined')['entries']}


def test_source_bound_packet_replay_is_idempotent_and_keeps_unrelated_evidence():
    original={'unrelated':{'context_id':'unrelated','unchanged':True}}
    first,audit=revision.apply_records(original,ROOT/'combined')
    second,audit2=revision.apply_records(first,ROOT/'combined')
    assert first==second and audit==audit2 and first['unrelated']==original['unrelated']
    assert first is not original
    for cid,row in records().items():
        assert row['context_id']==cid
        assert row.get('combined_manual_authority')
        assert row['manual_review']['authority']=='assistant_source_review'


def test_source_checksum_and_quality_gate_fail_closed(tmp_path):
    source=tmp_path/'source.json';source.write_text('{}')
    good=next(copy.deepcopy(r) for r in records().values() if r['final_status']=='INCLUDE_META')
    def save(record):
        packet={'version':revision.VERSION,'source_documents':[{'path':'source.json','sha256':hashlib.sha256(b'{}').hexdigest()}],
                'entries':[{'context_id':record['context_id'],'record':record,'record_sha256':revision.digest(record)}]}
        path=tmp_path/'combined'/revision.CHECKPOINT;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(packet));revision._packet.cache_clear()
    save(good)
    assert revision.load(tmp_path/'combined')['entries']
    source.write_text('changed')
    with pytest.raises(ValueError,match='checksum'):revision.load(tmp_path/'combined')
    source.write_text('{}');good['jbi']['grade']='Fair';save(good)
    with pytest.raises(ValueError,match='quality gate'):revision.load(tmp_path/'combined')


def test_fair_quality_overlap_and_correlated_alternatives_cannot_pool():
    for record in records().values():
        rows=[reconcile.app_row(item) for item in revision.candidates_for_record(record)]
        for row in rows:
            raw=row['combined_source_extraction']
            if record['pmid']=='19640186':
                assert row['Quality Score']=='Fair' and row['Quality %']==40
                assert not policy.eligible_for_selection(row)
            if raw.get('pooling_hold_reason'):
                assert not policy.eligible_for_selection(row)
            if record['exposure']=='Calcium' and raw['exposure_subtype']!='Dietary calcium':
                assert not policy.eligible_for_selection(row)
        if record['pmid']=='19237724' and any(policy.eligible_for_selection(r) for r in rows):
            selected=policy.project_rows({record['exposure']:rows},record['exposure'],{},False)
            assert {r['Gender'] for r in policy.pooling_rows(selected)}=={'Male','Female'}
            assert len(policy.pooling_rows(selected))==2


def test_saved_direct_and_projected_rows_reconcile_with_reviewed_contexts():
    reviewed=records()
    for base in [ROOT/'combined',ROOT/'combined/provisional_ui']:
        for cid,record in reviewed.items():
            for mode in [None,'yes','no']:
                cache=base if mode is None else base/'subexposure_views'/mode/'Cached_results'
                path=cache/policy.key(record['exposure'])/(policy.key(record['cancer'])+'_incidence_true_all.json')
                packet=json.loads(path.read_text())
                rows=[r for r in packet['studies'] if r.get('context_id')==cid]
                expected=revision.candidates_for_record(record)
                assert len(rows)==len(expected),(path,cid)
                for row in rows:
                    assert row['multicancer_revision_version']==revision.VERSION
                    assert row['effect_inverted'] is False
                    raw=row['combined_source_extraction']
                    assert [row[k] for k in ['Effect Size','Lower CI','Upper CI']]==[raw[k] for k in ['effect_size','ci_lower','ci_upper']]
        assert json.loads((base/'effective_results.json').read_text())['multicancer_revision_version']==revision.VERSION


def test_release_manifest_is_ready_and_protects_review_packet():
    from scripts import provisional_ui_runtime
    assert provisional_ui_runtime.ready(ROOT)
    manifest=json.loads((ROOT/'combined/provisional_ui/manifest.json').read_text())
    assert 'combined/'+revision.CHECKPOINT in manifest['protected_source_hashes']
    pending=json.loads((ROOT/'combined/provisional_ui/pending_manifest.json').read_text())
    assert not set(records()).intersection((r.get('source_row') or {}).get('Context ID') for r in pending['rows'])


def test_source_specific_corrections_and_null_results():
    reviewed=records()
    ultra='Ultra-processed food intake'
    lung=next((r for r in reviewed.values() if r['pmid']=='36889863' and r['cancer']=='Lung and bronchus cancer'),None)
    if lung:
        assert lung['extraction']['effect_size']==.85
        male=reviewed['23011480|Processed meat intake|Lung and bronchus cancer']['extraction']
        assert male['manual_poolable'] is False
        assert reviewed['23011480|Processed meat intake|Lung and bronchus cancer']['additional_extractions'][0]['manual_poolable'] is True
    else:
        assert reviewed[f'36889863|{ultra}|Colorectal cancer']['final_status']=='EXCLUDE'
        assert reviewed[f'36889863|{ultra}|Liver and intrahepatic bile duct cancer']['final_status']=='EXCLUDE'
        assert reviewed[f'36889863|{ultra}|Liver hepatocellular carcinoma']['extraction']['effect_size']==.99
        assert reviewed[f'36880051|{ultra}|Pancreatic cancer']['extraction']['effect_size']==1.02
        for exposure in ['Red meat','Processed meat intake']:
            row=reviewed[f'19640186|{exposure}|Colorectal cancer']['extraction']
            assert row['total_n']==2393 and row['cases']==361
        for exposure in ['Sugar-sweetened beverage intake','Non-nutritive sweetener intake']:
            row=reviewed[f'29463332|{exposure}|Colorectal cancer']['extraction']
            assert row['total_n']==35593 and row['cases']==1055
            assert '/day' in row['comparison_group'] and 'Table 4' in row['adjusted_model']
        assert not any(r['pmid'] in ['36880051','36889863'] and r['cancer'] in ['Colon adenocarcinoma','Rectum adenocarcinoma','Gallbladder adenocarcinoma','Intrahepatic cholangiocarcinoma'] for r in reviewed.values())


@pytest.mark.parametrize('receipt', [float('nan'), None, 1.0, ''])
def test_dataframe_missing_retraction_receipts_do_not_break_saved_summary_rebuild(receipt):
    from scripts.trend_ci_review import synchronize_decision
    decision={'extraction':{'effect_size':1.2,'ci_lower':1.0,'ci_upper':1.4}}
    original=copy.deepcopy(decision)
    assert synchronize_decision(decision, {'p_value_ci_retraction':receipt}) is False
    assert decision==original


def test_artificially_sweetened_drinks_are_selectable_separately_from_sugary_drinks():
    import app
    client=app.app.test_client()
    names=client.get('/api/exposures').get_json()
    asb='Non-nutritive sweetener intake'
    ssb='Sugar-sweetened beverage intake'
    assert asb in names and ssb in names
    aliases=client.get('/api/synonyms').get_json()
    assert 'artificially sweetened beverage' in aliases[asb]['core']
    assert 'artificially sweetened beverage' not in aliases[ssb]['core']
    available=client.get('/api/config').get_json()['cached_exposures']
    assert policy.key(asb) in available and policy.key(ssb) in available
    paths=[]
    with app.app.test_request_context('/?include_subexposures=no'):
        for exposure in [asb,ssb]:
            path=Path(app.get_cache_path('Colorectal cancer',exposure,'Incidence',True))
            assert path.exists() and path.parent.name==policy.key(exposure)
            paths.append(path)
    assert paths[0]!=paths[1]
    for path,expected,subtype in [(paths[0],.79,'Artificially sweetened soft drinks'),(paths[1],1.28,'Sugar-sweetened soft drinks')]:
        row=next(r for r in json.loads(path.read_text())['studies'] if r['PMID']=='29463332')
        assert row['Effect Size']==expected and row['exposure_subtype']==subtype
