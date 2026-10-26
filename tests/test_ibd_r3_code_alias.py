"""An exact R3 label repair preserves scientific decisions and strict gates."""
import copy
import os
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from scripts import monthly_evidence_update as monthly
from test_downstream_hardening import CompletePmcContractTests, write_sealed_abstract_pipeline


CONTEXT = {"exposure": "Tea", "cancer": "Ulcerative colitis (UC)"}


@pytest.fixture(autouse=True)
def isolated_profile():
    monthly.clear_screening_profile()
    with patch.dict(os.environ, {}, clear=True):
        yield
    monthly.clear_screening_profile()


def configure():
    monthly.configure_screening_profile(
        models={"first": "gpt-6-luna", "second": "gpt-6.1-sol", "full_text": "gpt-6-luna"},
        efforts={stage: "high" for stage in ("first", "second", "full_text")})


def test_observed_alias_retains_original_code_and_context_specific_reason():
    configure()
    raw = {"status": "EXCLUDE", "exclusion_code": " S2-WRONG-EXPOSURE ",
           "reason": "The requested direct exposure was not measured."}
    original = copy.deepcopy(raw)
    code, reason, metadata = monthly.normalize_full_text_exclusion(raw, CONTEXT)
    assert code == "S2-EXPOSURE-MISMATCH"
    assert "Tea" in reason and "Ulcerative colitis (UC)" in reason
    assert metadata["exclusion_code_reported"] == original["exclusion_code"]
    assert metadata["exclusion_code_normalization"]["canonical"] == code
    assert raw == original


def test_legacy_alias_remains_rejected_and_canonical_record_remains_unchanged():
    with pytest.raises(ValueError, match="Invalid full-text exclusion code"):
        monthly.normalize_full_text_exclusion({"exclusion_code": "S2-WRONG-EXPOSURE", "reason": "Wrong exposure."}, CONTEXT)
    code, reason, metadata = monthly.normalize_full_text_exclusion(
        {"exclusion_code": "S2-EXPOSURE-MISMATCH", "reason": "Wrong exposure."}, CONTEXT)
    assert code == "S2-EXPOSURE-MISMATCH"
    assert reason == monthly.context_specific_exclusion_reason("Wrong exposure.", CONTEXT["exposure"], CONTEXT["cancer"])
    assert metadata == {}


@pytest.mark.parametrize("code", ["S2-UNMEASURED", "S2-WRONG-DISEASE", "EXCLUDE_WRONG_EXPOSURE", "", None])
def test_unknown_or_unobserved_aliases_still_fail_closed(code):
    configure()
    with pytest.raises(ValueError, match="Invalid full-text exclusion code"):
        monthly.normalize_full_text_exclusion({"exclusion_code": code, "reason": "Wrong exposure."}, CONTEXT)


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_alias_never_bypasses_required_exclusion_reason(reason):
    configure()
    with pytest.raises(ValueError, match="lacks an exclusion reason"):
        monthly.normalize_full_text_exclusion({"exclusion_code": "S2-WRONG-EXPOSURE", "reason": reason}, CONTEXT)


def test_alias_normalization_does_not_change_prompt_or_input_digest():
    configure()
    before = monthly.prompt_contract_digest("full_text"), monthly.stage_input_digest("full_text", "gpt-6-luna", {"source": "same"})
    monthly.normalize_full_text_exclusion({"exclusion_code": "S2-WRONG-EXPOSURE", "reason": "Wrong exposure."}, CONTEXT)
    assert before == (monthly.prompt_contract_digest("full_text"), monthly.stage_input_digest("full_text", "gpt-6-luna", {"source": "same"}))


def test_native_r3_seals_canonical_exclusion_with_label_provenance(tmp_path):
    configure()
    original_empty_usage = monthly.empty_usage

    def profile_usage(model):
        return {**original_empty_usage(model), "request_parameters": {"reasoning_effort": "high", "drop_params": False}}

    with patch.object(monthly, "empty_usage", side_effect=profile_usage):
        cid = write_sealed_abstract_pipeline(tmp_path, exposure="Tomato", gated=True)
    monthly.persist_verified_pmc_source(tmp_path / "full_text", pmcid="PMC123", pmid="123",
                                      xml_bytes=CompletePmcContractTests()._xml())
    payload = {"results": [{"context_id": cid, "status": "EXCLUDE",
                           "exclusion_code": "S2-WRONG-EXPOSURE", "reason": "No direct tomato estimate is separable."}]}
    with ExitStack() as stack:
        stack.enter_context(patch.object(monthly, "load_runtime_environment"))
        stack.enter_context(patch.object(monthly, "configure_entrez", return_value="synthetic"))
        stack.enter_context(patch.object(monthly, "configure_cornell", return_value=(object(), "gpt-6-luna")))
        model = stack.enter_context(patch.object(monthly, "cornell_json_call", return_value=payload))
        stack.enter_context(patch.object(monthly, "fetch_pmc_full_text", side_effect=AssertionError("No source network expected")))
        stack.enter_context(patch.object(monthly, "write_run_cost_report"))
        packet = monthly.full_text_review(tmp_path)
    assert model.call_count == 1
    row = packet["results"][0]
    assert row["full_text_status"] == "EXCLUDE"
    assert row["exclusion_code"] == "S2-EXPOSURE-MISMATCH"
    assert row["exclusion_code_reported"] == "S2-WRONG-EXPOSURE"
    assert row["extraction"] is None and row["jbi"] is None
    second = monthly.load_json(tmp_path / "second_screen.json", {})
    monthly.validate_full_text_screen_packet(second, packet)
    monthly.validate_full_text_lineage_and_sources(tmp_path, second)
