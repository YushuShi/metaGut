"""Parsed R3 response quarantine is opt-in, immutable, and scientifically inert."""
import copy
import os
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from scripts import monthly_evidence_update as monthly
from test_ibd_r3_code_alias import configure
from test_downstream_hardening import CompletePmcContractTests, write_sealed_abstract_pipeline


@pytest.fixture(autouse=True)
def isolated_profile():
    monthly.clear_screening_profile()
    with patch.dict(os.environ, {}, clear=True):
        yield
    monthly.clear_screening_profile()


def audit_response(tmp_path, payload):
    return monthly.persist_full_text_response_audit(
        tmp_path, payload, input_digest="a" * 64, model="gpt-6-luna",
        exposure="Tea", pmcid="PMC123", usage={"calls": 9}, prompt="bound prompt",
        source_manifest={"PMC123": {"receipt_sha256": "b" * 64}},
        expected_context_ids=["123|Tea|IBD"],
    )


def test_legacy_writes_no_response_audit(tmp_path):
    assert audit_response(tmp_path, {"results": []}) is None
    assert not (tmp_path / "full_text_response_audit").exists()


def test_response_is_immutable_and_bound_to_request_and_payload(tmp_path):
    configure()
    payload = {"results": [{"context_id": "123|Tea|IBD", "status": "EXCLUDE"}]}
    path = audit_response(tmp_path, payload)
    packet = monthly.load_json(path, {})
    assert packet["payload"] == payload
    assert packet["payload_sha256"] == monthly.digest_json(payload)
    assert packet["usage_call_ordinal"] == 9
    assert packet["request_parameters"] == {"reasoning_effort": "high", "drop_params": False}
    assert packet["prompt_contract_digest"] == monthly.prompt_contract_digest("full_text")
    assert packet["pmc_source_receipt_sha256"] == "b" * 64
    assert audit_response(tmp_path, payload) == path
    old_bytes = path.read_bytes()
    assert path.read_bytes() == old_bytes
    changed = copy.deepcopy(payload)
    changed["results"][0]["status"] = "ELIGIBLE_NOT_POOLABLE"
    assert audit_response(tmp_path, changed) != path
    packet["payload"] = {"tampered": True}
    monthly.save_json(path, packet)
    with pytest.raises(RuntimeError, match="Immutable full-text response audit changed"):
        audit_response(tmp_path, payload)


@pytest.mark.parametrize("bad_fields,gate,message", [
    ({"status": "ELIGIBLE_NOT_POOLABLE", "reason": "", "reaffirms_r2_estimate": False},
     "reason", "lacks a reason"),
    ({"status": "ELIGIBLE_NOT_POOLABLE", "reason": "A result.", "reaffirms_r2_estimate": "false"},
     "reaffirms_r2_estimate", "must be a JSON boolean"),
    ({"status": "ELIGIBLE_NOT_POOLABLE", "reason": "A result.", "reaffirms_r2_estimate": True,
      "r2_estimate_identity_digest": "wrong", "extraction": {"effect_size": 0.8, "needs_inversion": False}},
     "estimate_bundle", "does not bind the exact R2 estimate"),
    ({"status": "EXCLUDE", "reason": "Wrong exposure.", "exclusion_code": "UNKNOWN"},
     "exclusion_code_or_reason", "Invalid full-text exclusion code"),
])
def test_native_invalid_response_is_preserved_before_normalization(tmp_path, bad_fields, gate, message):
    configure()
    original_empty_usage = monthly.empty_usage
    with patch.object(monthly, "empty_usage", side_effect=lambda model: {
        **original_empty_usage(model), "request_parameters": {"reasoning_effort": "high", "drop_params": False}
    }):
        cid = write_sealed_abstract_pipeline(tmp_path, exposure="Tomato", gated=True)
    monthly.persist_verified_pmc_source(tmp_path / "full_text", pmcid="PMC123", pmid="123",
                                      xml_bytes=CompletePmcContractTests()._xml())
    bad = {"results": [{"context_id": cid, **bad_fields}]}
    good = {"results": [{"context_id": cid, "status": "EXCLUDE", "exclusion_code": "S2-EXPOSURE-MISMATCH",
                         "reason": "No direct tomato estimate is separable."}]}
    originals = copy.deepcopy([bad, good])
    real_exact = monthly.exact_model_results

    def exact_after_receipt(payload, expected):
        saved = [monthly.load_json(p, {})["payload"] for p in (tmp_path / "full_text_response_audit").glob("*.response.json")]
        assert payload in saved
        return real_exact(payload, expected)

    with ExitStack() as stack:
        stack.enter_context(patch.object(monthly, "load_runtime_environment"))
        stack.enter_context(patch.object(monthly, "configure_entrez", return_value="synthetic"))
        stack.enter_context(patch.object(monthly, "configure_cornell", return_value=(object(), "gpt-6-luna")))
        model = stack.enter_context(patch.object(monthly, "cornell_json_call", side_effect=[bad, good]))
        stack.enter_context(patch.object(monthly, "exact_model_results", side_effect=exact_after_receipt))
        stack.enter_context(patch.object(monthly, "fetch_pmc_full_text", side_effect=AssertionError("No network")))
        stack.enter_context(patch.object(monthly, "write_run_cost_report"))
        packet = monthly.full_text_review(tmp_path)
    assert model.call_count == 2
    assert packet["results"][0]["full_text_status"] == "EXCLUDE"
    receipts = list((tmp_path / "full_text_response_audit").glob("*.response.json"))
    assert len(receipts) == 2
    assert {monthly.digest_json(monthly.load_json(p, {})["payload"]) for p in receipts} == {monthly.digest_json(p) for p in originals}
    diagnostics = [monthly.load_json(p, {}) for p in (tmp_path / "full_text_response_audit").glob("*.validation.json")]
    failed = next(d for d in diagnostics if not d["group_accepted"])
    assert failed["errors"][0]["context_id"] == cid
    assert failed["errors"][0]["gate"] == gate
    assert message in failed["errors"][0]["error"]
    assert failed["errors"][0]["error_type"] == "ValueError"
    monthly.validate_full_text_screen_packet(monthly.load_json(tmp_path / "second_screen.json", {}), packet)
