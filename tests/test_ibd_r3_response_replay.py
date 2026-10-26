import copy
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from scripts import monthly_evidence_update as m
from scripts import ibd_r3_response_replay as replay
from test_ibd_r3_code_alias import configure
from test_downstream_hardening import canonical_extraction, write_sealed_abstract_pipeline, CompletePmcContractTests


@pytest.fixture(autouse=True)
def isolated_profile():
    m.clear_screening_profile()
    with patch.dict(os.environ, {}, clear=True):
        yield
    m.clear_screening_profile()


def mismatch_item(r2):
    raw = {key: copy.deepcopy(r2.get(key)) for key in m.ESTIMATE_IDENTITY_FIELDS}
    raw.update(ci_lower=0.7, ci_upper=0.92, needs_inversion=False,
               comparison_group="Expanded highest intake label", design="cohort",
               exposure_measurement_type="dietary_intake", supporting_text="Full standalone source.")
    return {"reaffirms_r2_estimate": True, "r2_estimate_identity_digest": m.estimate_identity_digest(r2),
            "extraction": raw, "reason": "The full text reports a separable estimate.",
            "status": "INCLUDE_META", "exclusion_code": None,
            "jbi": {"checklist_type": "cohort", "answers": {f"q{i}": "Yes" if i <= 7 else "No" for i in range(1,12)}}}


def test_profile_fallback_uses_only_complete_raw_r3_bundle(tmp_path):
    configure()
    r2 = canonical_extraction(adjusted_model="R2 model", p_value=0.01)
    item = mismatch_item(r2)
    item["extraction"]["p_value"] = None
    path = tmp_path / "response.json"
    m.save_json(path, {"payload": item})
    result, source, reaffirmed, metadata = m.merge_full_text_estimate(r2, item, reaffirmed=True, response_audit=path)
    standalone, _ = m.merge_r3_estimate_bundle(r2, item["extraction"], reaffirms_r2_estimate=False,
                                             claimed_r2_identity_digest=item["r2_estimate_identity_digest"])
    assert result == standalone
    assert result["p_value"] != r2["p_value"]
    assert source == "r3_new_estimate" and reaffirmed is False
    assert metadata["r3_reaffirmation_reported"] is True
    assert metadata["r3_estimate_normalization"]["identity_mismatch_fields"] == ["comparison_group"]
    assert metadata["r3_response_audit_sha256"] == m.artifact_sha256(path)


def test_exact_reaffirmation_keeps_existing_merge_behavior(tmp_path):
    configure()
    r2 = canonical_extraction()
    item = mismatch_item(r2)
    item["extraction"]["comparison_group"] = r2["comparison_group"]
    expected, source = m.merge_r3_estimate_bundle(r2, item["extraction"],
        reaffirms_r2_estimate=True, claimed_r2_identity_digest=item["r2_estimate_identity_digest"])
    actual, actual_source, reaffirmed, metadata = m.merge_full_text_estimate(r2,item,reaffirmed=True,response_audit=None)
    assert (actual,actual_source)==(expected,source)
    assert reaffirmed is True and metadata=={}


@pytest.mark.parametrize("mutation", ["legacy", "spoof", "missing", "bad_bool", "bad_number", "no_receipt"])
def test_fallback_rejects_legacy_spoofed_incomplete_or_malformed(tmp_path, mutation):
    configure()
    r2 = canonical_extraction()
    item = mismatch_item(r2)
    path = tmp_path / "response.json"
    m.save_json(path, {"payload": item})
    if mutation == "legacy": m.clear_screening_profile()
    if mutation == "spoof": item["r2_estimate_identity_digest"] = "spoof"
    if mutation == "missing": item["extraction"].pop("unit")
    if mutation == "bad_bool": item["extraction"]["needs_inversion"] = "false"
    if mutation == "bad_number": item["extraction"]["effect_size"] = "not a number"
    if mutation == "no_receipt": path = None
    with pytest.raises(ValueError):
        m.merge_full_text_estimate(r2, item, reaffirmed=True, response_audit=path)


def make_run(root):
    configure()
    original = m.empty_usage
    with patch.object(m, "empty_usage", side_effect=lambda model: {
        **original(model), "request_parameters": {"reasoning_effort":"high", "drop_params":False}}):
        target = write_sealed_abstract_pipeline(root, exposure="Tea", gated=True)
    candidates = m.load_json(root / "candidates.json", {})
    candidates["articles"][0]["candidate_contexts"].append({"exposure":"Tomato", "cancer":"Stomach cancer"})
    m.save_json(root / "candidates.json", candidates)
    cmap = m.candidate_context_map(candidates)
    existing_id = next(cid for cid in cmap if cid != target)
    candidate_sha = m.artifact_sha256(root / "candidates.json")
    first = m.load_json(root / "first_screen.json", {})
    first["results"].append({**first["results"][0], **{key:cmap[existing_id][key] for key in first["results"][0] if key in cmap[existing_id]}})
    first.update(source_candidates_sha256=candidate_sha, source_contexts=2, pass_=2)
    first["pass"] = 2; first.pop("pass_",None)
    first["input_digest"] = m.stage_input_digest("first", "gpt-6-luna", {"candidates_sha256":candidate_sha})
    m.seal_stage_packet(first, stage="first", results=first["results"], expected_context_ids=cmap)
    m.save_json(root / "first_screen.json", first)
    second = m.load_json(root / "second_screen.json", {})
    second["results"].append({**second["results"][0], **m._candidate_final_metadata(cmap[existing_id])})
    first_sha = m.artifact_sha256(root / "first_screen.json")
    second.update(source_candidates_sha256=candidate_sha, source_first_screen_sha256=first_sha,
                  source_first_screen_pass=2, include=2, needs_full_text=2, pmcid_full_text_candidates=2)
    second["input_digest"] = m.stage_input_digest("second", "gpt-6.1-sol", {"candidates_sha256":candidate_sha,"first_screen_sha256":first_sha})
    m.seal_stage_packet(second, stage="second", results=second["results"], expected_context_ids=cmap)
    m.save_json(root / "second_screen.json", second)
    expected = m.expected_full_text_contexts(second)
    m.persist_verified_pmc_source(root / "full_text", pmcid="PMC123", pmid="123", xml_bytes=CompletePmcContractTests()._xml())
    texts, sources = m.full_text_source_manifest(root / "full_text", {"PMC123":"123"}, expected_identities=m.full_text_source_identities(candidates, expected.values()))
    input_digest = m.stage_input_digest("full_text", "gpt-6-luna", m.full_text_input_material(m.artifact_sha256(root / "second_screen.json"), sources, {}))
    usage = m.empty_stage_usage("full_text")
    response_paths = []
    for index in range(2):
        fake = SimpleNamespace(model="gpt-6-luna", usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20))
        m.add_usage(usage, fake, None, exposure="Tea")
        raw = {"context_id":target, **mismatch_item(expected[target]["extraction"])}
        if index: raw["jbi"]["answers"] = {"q1":"Yes"}
        path = m.persist_full_text_response_audit(root, {"results":[raw]}, input_digest=input_digest,
            model="gpt-6-luna", exposure="Tea", pmcid="PMC123", usage=usage,
            prompt=replay._prompt(m,[expected[target]],texts["PMC123"]), source_manifest=sources, expected_context_ids=[target])
        m.persist_full_text_validation_audit(path, errors=[{"context_id":target,"gate":"estimate_bundle","error_type":"ValueError","error":"R3 changed an estimate it claimed to reaffirm"}], normalized_context_ids=[], group_accepted=False)
        response_paths.append(path)
    old_row = {**expected[existing_id], "full_text_status":"EXCLUDE", "exclusion_code":"S2-EXPOSURE-MISMATCH",
               "reason":m.context_specific_exclusion_reason("No direct exposure estimate.", "Tomato", "Stomach cancer"),
               "extraction":None,"jbi":None,"pmc_source_status":"full_text",
               "pmc_source_receipt_sha256":sources["PMC123"]["receipt_sha256"]}
    progress={"protocol_version":m.SCREENING_PROTOCOL_VERSION,"model":"gpt-6-luna","input_digest":input_digest,
              "source_second_screen_sha256":m.artifact_sha256(root / "second_screen.json"),"source_manifest":sources,
              "usage":usage,"results_by_context":{existing_id:old_row},"unresolved_failures":1}
    m.seal_stage_packet(progress,stage="full_text",results=[old_row],expected_context_ids=expected,progress=True)
    m.save_json(root / "full_text_review_progress.json",progress)
    m.save_json(root / "full_text_review_errors.json",{"stage":"full_text","unresolved_count":1,"failures":[{"status":"unresolved","failed_context_ids":[target]}]})
    return target,existing_id,response_paths


def test_replay_selects_first_valid_without_quality_choice_and_is_idempotent(tmp_path):
    target, old_id, paths = make_run(tmp_path)
    before = m.load_json(tmp_path / "full_text_review_progress.json", {})
    immutable = {p:m.artifact_sha256(p) for p in (tmp_path / "full_text_response_audit").glob("*.json")}
    with patch.object(m,"configure_cornell",side_effect=AssertionError("No gateway configuration")), patch.object(m,"cornell_json_call",side_effect=AssertionError("No model calls")):
        dry = replay.replay_cached_responses(tmp_path,m,context_ids=[target])
        assert m.load_json(tmp_path / "full_text_review_progress.json",{}) == before
        assert not (tmp_path / "full_text_response_replay").exists()
        decision = replay.replay_cached_responses(tmp_path,m,context_ids=[target],apply=True)
        assert decision["selected"][0]["call"] == 1
        assert decision["additional_gateway_calls"] == 0
        after = m.load_json(tmp_path / "full_text_review_progress.json",{})
        assert after["usage"] == before["usage"]
        assert after["results_by_context"][old_id] == before["results_by_context"][old_id]
        row = after["results_by_context"][target]
        assert row["reaffirms_r2_estimate"] is False
        assert row["r3_reaffirmation_reported"] is True
        assert replay.replay_cached_responses(tmp_path,m,context_ids=[target],apply=True) == decision
    assert all(m.artifact_sha256(p)==sha for p,sha in immutable.items())


@pytest.mark.parametrize("tamper", ["payload", "ledger_model", "prompt", "source", "effort"])
def test_replay_rejects_broken_bindings_without_writes(tmp_path,tamper):
    target,_,paths=make_run(tmp_path)
    if tamper == "ledger_model":
        p=m.load_json(tmp_path / "full_text_review_progress.json",{})
        p["usage"]["call_ledger"][0]["model_reported"]="wrong-model"
        m.seal_stage_packet(p,stage="full_text",results=list(p["results_by_context"].values()),expected_context_ids=m.expected_full_text_contexts(m.load_json(tmp_path / "second_screen.json",{})),progress=True)
        m.save_json(tmp_path / "full_text_review_progress.json",p)
    else:
        d=m.load_json(paths[0],{})
        if tamper == "payload": d["payload"]["results"][0]["reason"]="changed"
        if tamper == "prompt": d["request_prompt_sha256"]="changed"
        if tamper == "source": d["pmc_source_receipt_sha256"]="changed"
        if tamper == "effort": d["request_parameters"]["reasoning_effort"]="medium"
        d["receipt_digest"]=m.digest_json(replay._unsigned(d))
        m.save_json(paths[0],d)
    before=m.artifact_sha256(tmp_path / "full_text_review_progress.json")
    with pytest.raises(RuntimeError): replay.replay_cached_responses(tmp_path,m,context_ids=[target],apply=True)
    assert before==m.artifact_sha256(tmp_path / "full_text_review_progress.json")
    assert not (tmp_path / "full_text_response_replay").exists()
