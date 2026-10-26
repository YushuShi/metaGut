"""Verified record iterables share the native publisher without giant JSON loads."""
import copy
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pandas  # Keep native extension dependencies outside the module patch.

from scripts import run_nonmalignant_extension as runner
from scripts import monthly_evidence_update as monthly
from scripts.nonmalignant_reconciliation import digest


DISEASE = "Ulcerative colitis (UC)"
NAMESPACE = "ibd_extension_2026-10-24/policy_views/source_skips_2026-10-25"


def record(pmid, *, effect_type="RR", display=True, exposure="Child"):
    return {"context_id":f"{pmid}|{exposure}|{DISEASE}","pmid":str(pmid),"exposure":exposure,
            "disease":DISEASE,"cancer":DISEASE,"outcome":"Incidence","title":"Synthetic evidence",
            "authors":["Example A"],"published_date":"2025-01-01","display":display,"pool":True,
            "final_status":"INCLUDE_META","final_classification":"include","selected_pipeline":"chatgpt",
            "final_decision_source":"astra_full_text","reconciliation":{"synthetic":True},
            "extraction":{"effect_size":0.8,"effect_type":effect_type,"ci_lower":0.7,"ci_upper":0.9,
                          "total_n":1000,"cases":100,"comparison_direction":"higher_vs_lower",
                          "comparison_type":"highest versus lowest","comparison_group":"highest",
                          "reference_group":"lowest","needs_inversion":False,"design":"cohort",
                          "exposure_measurement_type":"dietary_intake"},
            "jbi":{"grade":"Moderate","score_percent":70,"answers":{}}}


class Once:
    def __init__(self, records): self.records,self.iterations=records,0
    def __iter__(self):
        self.iterations += 1
        assert self.iterations == 1
        yield from self.records


def fake_meta(frame, *_args, **kwargs):
    return {"success":True,"plot_url":kwargs.get("plot_url_prefix", "static")+"/forest.png",
            "headline":{"n_studies":len(frame)},"summary_html":"synthetic summary"}


def setup(stack, root):
    stack.enter_context(patch.object(runner,"ROOT",root))
    stack.enter_context(patch.object(runner,"RUN_NAME","ibd_extension_2026-10-24"))
    stack.enter_context(patch.object(runner,"campaign_diseases",return_value=(DISEASE,)))
    stack.enter_context(patch.object(runner,"poolable",return_value=True))
    stack.enter_context(patch.object(monthly,"exposure_hierarchy",return_value={"Child":["Parent"]}))
    stack.enter_context(patch.dict("sys.modules",{"meta_analysis":SimpleNamespace(perform_meta_analysis=fake_meta)}))


def test_iterable_publication_keeps_existing_science_layout_and_isolates_artifacts(tmp_path):
    run=tmp_path/"run";run.mkdir()
    original_report=run/"publication_report.json";original_report.write_text('original report')
    old=tmp_path/"combined/ibd_extension_2026-10-24/Cached_results/old.json"
    old.parent.mkdir(parents=True);old.write_text('original cache')
    records=[record(1),record(2,effect_type="OR"),record(3,display=False,exposure="Excluded only")]
    before=copy.deepcopy(records);supplied=Once(records)
    report=run/"policy_generations/source_skips_2026-10-25/publication_report.json"
    metadata={"generation":"source_skips_2026-10-25","policy_receipt_sha256":"b"*64}
    with ExitStack() as stack:
        setup(stack,tmp_path)
        with patch.object(runner,"read",side_effect=AssertionError("No reconciliation JSON reads")):
            result=runner.publish_records(run,SimpleNamespace(candidate_context_map=True),supplied,
                artifact_namespace=NAMESPACE,source_digest="a"*64,report_path=report,publication_metadata=metadata)
    assert supplied.iterations==1 and records==before
    assert original_report.read_text()=='original report' and old.read_text()=='original cache'
    assert result["displayed_rows"]==2 and result["pooling_rows"]==1
    assert runner.read(report)==result and result["publication_metadata"]==metadata
    destination=tmp_path/"combined"/NAMESPACE
    assert not (destination/"Cached_results/excluded_only").exists()
    for view in ('yes','no'):
        base=destination/"subexposure_views"/view/"Cached_results"
        cache=runner.read(base/"child/ulcerative_colitis_uc_incidence_true_core.json")
        assert len(cache["studies"])==2
        assert {r["PMID"] for r in cache["studies"] if r["policy_poolable"]}=={'1'}
        assert cache["combined_reconciliation"]=={"campaign":"ibd_extension_2026-10-24","source_digest":"a"*64}
        assert cache["publication_metadata"]==metadata
        assert cache["plot_url"].startswith('static/'+NAMESPACE+'/'+view+'/')
        parent=runner.read(base/"parent/ulcerative_colitis_uc_incidence_true_core.json")
        assert len(parent["studies"])==(2 if view=='yes' else 0)
        assert len(list((base/"child").glob('*.json')))==4
    assert len(list((destination/"Cached_results/child").glob('*.json')))==4


def test_legacy_wrapper_and_record_publisher_produce_identical_default_artifacts(tmp_path):
    records=[record(1),record(2,effect_type="OR")]
    packet={"sealed":True,"results":records}
    packet["packet_digest"]=digest(packet)
    roots=[tmp_path/"legacy",tmp_path/"shared"]
    for root in roots: root.mkdir()
    for index,root in enumerate(roots):
        run=root/"run";run.mkdir()
        with ExitStack() as stack:
            setup(stack,root)
            if index==0:
                runner.write(run/"reconciliation/combined_final_screening.json",packet)
                result=runner.publish(run,SimpleNamespace(candidate_context_map=True))
            else:
                result=runner.publish_records(run,SimpleNamespace(candidate_context_map=True),iter(records),
                    artifact_namespace="ibd_extension_2026-10-24",source_digest=packet["packet_digest"],
                    report_path=run/"publication_report.json")
        assert "publication_metadata" not in result
    for path in (roots[0]/"combined").rglob('*.json'):
        assert path.read_bytes()==(roots[1]/path.relative_to(roots[0])).read_bytes()
    assert (roots[0]/"run/publication_report.json").read_bytes()==(roots[1]/"run/publication_report.json").read_bytes()


@pytest.mark.parametrize('case',['unsealed','bad_digest','incomplete','unsafe','interim_namespace'])
def test_legacy_guards_run_before_shared_publisher(tmp_path,case):
    packet={"sealed":True,"results":[]};packet["packet_digest"]=digest(packet)
    kwargs={}
    if case=='unsealed':packet['sealed']=False
    if case=='bad_digest':packet['packet_digest']='wrong'
    if case=='incomplete':runner.write(tmp_path/'coverage_manifest.json',{'publication_allowed':False})
    if case=='unsafe':kwargs['artifact_namespace']='../escape'
    if case=='interim_namespace':kwargs.update(interim=True,artifact_namespace='ordinary')
    runner.write(tmp_path/'reconciliation/combined_final_screening.json',packet)
    with patch.object(runner,'publish_records',side_effect=AssertionError('Guard was bypassed')):
        with pytest.raises(RuntimeError):runner.publish(tmp_path,object(),**kwargs)


def test_interim_wrapper_retains_existing_coverage_report_fields(tmp_path):
    coverage={'publication_allowed':False,'incomplete':True}
    runner.write(tmp_path/'coverage_manifest.json',coverage)
    packet={'sealed':True,'results':[]};packet['packet_digest']=digest(packet)
    runner.write(tmp_path/'reconciliation/combined_final_screening.json',packet)
    with patch.object(runner,'RUN_NAME','test'),patch.object(runner,'publish_records',return_value={'publication_version':2}) as shared:
        result=runner.publish(tmp_path,object(),artifact_namespace='test/interim_views/ready',interim=True)
    assert result['screening_coverage']==coverage
    assert result['publication_status']=='interim_screening_incomplete' and result['campaign_complete'] is False
    assert shared.call_args.kwargs['source_digest']==packet['packet_digest']
    assert runner.read(tmp_path/'publication_report.json')==result


@pytest.mark.parametrize('namespace',['../escape','/absolute','.', ''])
def test_shared_namespace_validation_precedes_writes(tmp_path,namespace):
    with pytest.raises(RuntimeError):
        runner.publish_records(tmp_path,object(),iter([]),artifact_namespace=namespace,
                               source_digest='a'*64,report_path=tmp_path/'report.json')
    assert not (tmp_path/'report.json').exists()
