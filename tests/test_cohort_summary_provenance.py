"""Latest-cohort exports remain auditable and cannot outlive their registry."""
import json
from cohort_summary_support import bind_cohort_manifest, cohort_manifest_current, cohort_summary_audit, validate_cohort_summary_file


def test_latest_summary_rejects_changed_registry_but_default_still_works(tmp_path):
    (tmp_path/'data').mkdir()
    registry=tmp_path/'data/cohort_registry.json'
    registry.write_text(json.dumps({'records':{'1':{'cohort_names':['NHS II']}}}))
    manifest=bind_cohort_manifest({'scopes':{}},tmp_path,True)
    path=tmp_path/'Plot/cohort_latest/summary_manifest.json'
    assert cohort_manifest_current(manifest,tmp_path)
    assert validate_cohort_summary_file(path,manifest,{},tmp_path,True)==manifest
    registry.write_text(json.dumps({'records':{}}))
    assert not cohort_manifest_current(manifest,tmp_path)
    assert validate_cohort_summary_file(path,manifest,{},tmp_path,True)=={}
    assert validate_cohort_summary_file(path,manifest,{},tmp_path,False)==manifest


def test_summary_audit_keeps_exposure_decisions_and_totals():
    audit={'input_rows':3,'retained_rows':2,'excluded_rows':1,'unknown_cohort_rows':1,'unknown_date_rows':0,
           'excluded':[{'pmid':'1','retained_pmid':'2'}]}
    result=cohort_summary_audit({'combined':[{'Exposure':'Coffee','cohort_selection':audit}]})
    assert result['combined']['totals']['excluded_rows']==1
    assert result['combined']['exposures']['Coffee']['excluded'][0]['retained_pmid']=='2'


def test_latest_summary_rejects_changed_record_metadata_and_policy(tmp_path):
    (tmp_path/'data').mkdir()
    sidecar=tmp_path/'data/cohort_record_metadata.json'
    sidecar.write_text('{"records":{}}')
    policy=tmp_path/'cohort_identity.py'
    policy.write_text('# saved selection policy')
    manifest=bind_cohort_manifest({'scopes':{}},tmp_path,True)
    assert cohort_manifest_current(manifest,tmp_path)
    sidecar.write_text('{"records":{"new":{}}}')
    assert not cohort_manifest_current(manifest,tmp_path)
    manifest=bind_cohort_manifest({'scopes':{}},tmp_path,True)
    assert cohort_manifest_current(manifest,tmp_path)
    policy.write_text('# changed selection policy')
    assert not cohort_manifest_current(manifest,tmp_path)
