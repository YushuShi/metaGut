"""Offline checks for isolated model/effort contracts and gateway requests."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts import monthly_evidence_update as monthly
from scripts import run_claude_gemini_parallel_review as review
from scripts import screening_usage as accounting


MODELS = {"first": "gpt-6-luna", "second": "gpt-6.1-sol", "full_text": "gpt-6-luna"}
EFFORTS = {stage: "high" for stage in MODELS}
REVIEW_MODELS = {"claude_r2": "claude-opus-5-5", "gemini_r3": "gemini-3.8-flash"}


class ScreeningProfileTests(unittest.TestCase):
    def setUp(self):
        monthly.clear_screening_profile()
        review.clear_screening_profile()
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()

    def tearDown(self):
        monthly.clear_screening_profile()
        review.clear_screening_profile()
        self.environment.stop()

    def configure(self, effort="high"):
        monthly.configure_screening_profile(models=MODELS, efforts={s: effort for s in MODELS})
        review.configure_screening_profile(models=REVIEW_MODELS, efforts={s: effort for s in REVIEW_MODELS})

    def test_historical_digest_and_default_are_unchanged(self):
        payload = {"stage": "first", "model": "gpt-5.6-luna",
                   "protocol_version": monthly.SCREENING_PROTOCOL_VERSION, "inputs": {"test": 1}}
        expected = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                             separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(monthly.stage_input_digest("first", "gpt-5.6-luna", {"test": 1}), expected)
        self.assertEqual(monthly.configured_screening_model("second"), "gpt-5.6-sol")
        self.assertEqual(review.screening_request_parameters("claude_r2"), {})
        self.assertEqual(review.CLAUDE_R2_MODEL, "claude-opus-5")
        self.assertEqual(review.GEMINI_R3_MODEL, "gemini-3.7-flash")

    def test_new_models_require_explicit_complete_profile(self):
        with self.assertRaises(ValueError):
            monthly.configure_screening_profile(models={"first": "gpt-6-luna"}, efforts=EFFORTS)
        self.configure()
        self.assertEqual(monthly.configured_screening_model("second"), "gpt-6.1-sol")
        self.assertEqual(review.CLAUDE_R2_MODEL, "claude-opus-5-5")
        self.assertEqual(review.GEMINI_R3_MODEL, "gemini-3.8-flash")
        with self.assertRaisesRegex(RuntimeError, "approved exact model"):
            monthly.configured_screening_model("second", {"MONTHLY_SECOND_SCREEN_MODEL": "gpt-5.6-sol"})
        with self.assertRaises(ValueError):
            monthly.configure_screening_profile(models=MODELS, efforts={s: "none" for s in MODELS})

    def test_effort_changes_invalidate_primary_and_comparison_lineage(self):
        self.configure("high")
        high = (monthly.stage_input_digest("first", MODELS["first"], {}),
                monthly.prompt_contract_digest("first"),
                review._work_unit_key("gemini_r3", ["context"]),
                review._r3_lineage({}, []))
        self.configure("medium")
        medium = (monthly.stage_input_digest("first", MODELS["first"], {}),
                  monthly.prompt_contract_digest("first"),
                  review._work_unit_key("gemini_r3", ["context"]),
                  review._r3_lineage({}, []))
        for old, new in zip(high, medium):
            self.assertNotEqual(old, new)

    def test_profile_usage_preserves_requested_and_reported_effort(self):
        self.configure()
        usage = monthly.empty_stage_usage("first")
        response = SimpleNamespace(usage=SimpleNamespace(input_tokens=100, output_tokens=20),
                                   reasoning_effort="high")
        accounting.add_usage(usage, response, {}, exposure="Fiber")
        rebuilt = accounting.reconcile_usage_from_ledger(usage)
        self.assertEqual(rebuilt["request_parameters"]["reasoning_effort"], "high")
        self.assertEqual(rebuilt["call_ledger"][0]["reasoning_effort_reported"], "high")
        rebuilt["call_ledger"][0]["request_parameters"] = {"reasoning_effort": "medium"}
        with self.assertRaisesRegex(ValueError, "reasoning contract"):
            accounting.reconcile_usage_from_ledger(rebuilt)

    def test_primary_transports_send_effort_without_sampling_parameters(self):
        self.configure()
        chat_response = SimpleNamespace(model="gpt-6-luna", choices=[SimpleNamespace(message=SimpleNamespace(content='{"results":[]}'))])
        raw = SimpleNamespace(parse=lambda: chat_response, headers={})
        create_chat = Mock(return_value=raw)
        create_responses = Mock(return_value=SimpleNamespace(model="gpt-6.1-sol", output_text='{"results":[]}'))
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            with_raw_response=SimpleNamespace(create=create_chat))),
            responses=SimpleNamespace(create=create_responses))
        with patch.object(monthly, "add_usage"):
            for stage in ("first", "second", "full_text"):
                monthly.cornell_json_call(client, MODELS[stage], "system", "prompt", {},
                                         exposure="Fiber", stage=stage)
        self.assertEqual(create_responses.call_args.kwargs["reasoning"], {"effort": "high"})
        self.assertEqual(create_chat.call_args.kwargs["reasoning_effort"], "high")
        for call in create_chat.call_args_list + create_responses.call_args_list:
            self.assertEqual(call.kwargs["extra_body"], {"drop_params": False})
            self.assertNotIn("temperature", call.kwargs)
            self.assertNotIn("top_p", call.kwargs)

    def test_wrong_primary_model_is_billed_but_never_accepted_or_retried(self):
        self.configure()
        response = SimpleNamespace(model="gpt-5.6-luna", usage=SimpleNamespace(input_tokens=100, output_tokens=20),
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"results":[]}'))])
        create = Mock(return_value=SimpleNamespace(parse=lambda: response, headers={}))
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            with_raw_response=SimpleNamespace(create=create))))
        usage = monthly.empty_stage_usage("first")
        with self.assertRaises(monthly.ScreeningResponseContractError):
            monthly.cornell_json_call(client, MODELS["first"], "system", "prompt", usage,
                                     exposure="Fiber", stage="first")
        self.assertEqual(create.call_count, 1)
        self.assertEqual(usage["calls"], 1)
        self.assertEqual(usage["call_ledger"][0]["model_reported"], "gpt-5.6-luna")

    def test_comparison_sends_effort_and_records_known_gemini_alias(self):
        self.configure()
        alias_models = {**REVIEW_MODELS, "gemini_r3": "gemini-3.7-flash"}
        review.configure_screening_profile(models=alias_models, efforts={s: "high" for s in alias_models})
        response = SimpleNamespace(model="gemini-3.8-flash", usage=None,
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"results":[{"context_id":"context"}]}'))])
        create = Mock(return_value=SimpleNamespace(parse=lambda: response, headers={}))
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            with_raw_response=SimpleNamespace(create=create))))
        with tempfile.TemporaryDirectory() as temporary, patch.object(review, "_write_cost_files"):
            output = Path(temporary)
            results = review._call_gateway_json(client, output_dir=output, stage="gemini_r3",
                model="gemini-3.7-flash", system="system", prompt="prompt",
                context_ids=["context"], exposure_weights={"Fiber": 1},
                validator=lambda payload: payload["results"])
            self.assertEqual(results, [{"context_id": "context"}])
            receipt = review.load_json(output / "gateway_receipts.json", {})["receipts"][0]
            self.assertEqual(receipt["model_requested"], "gemini-3.7-flash")
            self.assertEqual(receipt["model_reported"], "gemini-3.8-flash")
            self.assertEqual(receipt["request_parameters"]["reasoning_effort"], "high")
            self.assertIsNone(receipt["reasoning_effort_reported"])
            self.assertEqual(review.audit_model_cache_acceptance(output)["valid_accepted"], 1)
        self.assertEqual(create.call_args.kwargs["reasoning_effort"], "high")
        self.assertEqual(create.call_args.kwargs["extra_body"], {"drop_params": False})
        review.clear_screening_profile()
        self.assertFalse(review.gateway_model_matches("gemini_r3", "gemini-3.7-flash", "gemini-3.8-flash"))

    def test_final_comparison_models_are_requested_and_recorded_exactly(self):
        self.configure()
        for stage, model in REVIEW_MODELS.items():
            with self.subTest(stage=stage):
                response = SimpleNamespace(model=model, usage=None, reasoning_effort="high",
                    choices=[SimpleNamespace(message=SimpleNamespace(
                        content='{"results":[{"context_id":"context"}]}'))])
                create = Mock(return_value=SimpleNamespace(parse=lambda: response, headers={}))
                client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
                    with_raw_response=SimpleNamespace(create=create))))
                with tempfile.TemporaryDirectory() as temporary, patch.object(review, "_write_cost_files"):
                    output = Path(temporary)
                    review._call_gateway_json(client, output_dir=output, stage=stage,
                        model=model, system="system", prompt="prompt", context_ids=["context"],
                        exposure_weights={"Fiber": 1}, validator=lambda payload: payload["results"])
                    receipt = review.load_json(output / "gateway_receipts.json", {})["receipts"][0]
                    self.assertEqual(receipt["model_requested"], model)
                    self.assertEqual(receipt["model_reported"], model)
                    self.assertEqual(receipt["request_parameters"]["reasoning_effort"], "high")
                    self.assertEqual(receipt["reasoning_effort_reported"], "high")
                    self.assertEqual(review.audit_model_cache_acceptance(output)["valid_accepted"], 1)
                self.assertEqual(create.call_args.kwargs["model"], model)
                self.assertEqual(create.call_args.kwargs["reasoning_effort"], "high")
                self.assertEqual(create.call_args.kwargs["extra_body"], {"drop_params": False})
                self.assertNotIn("thinking", create.call_args.kwargs)
                self.assertNotIn("temperature", create.call_args.kwargs)

    def test_new_cost_rates_include_long_context_and_cache_writes(self):
        self.assertAlmostEqual(accounting.calculated_cost_usd("gpt-6-luna", 100_000, 100_000), 0.06)
        self.assertAlmostEqual(accounting.calculated_cost_usd("gpt-6.1-sol", 100_000, 100_000), 1.2)
        self.assertAlmostEqual(accounting.calculated_cost_usd("gpt-6.1-sol", 1_000_000, 1_000_000), 19)
        self.assertAlmostEqual(accounting.calculated_cost_usd("gpt-6-luna", 100_000, 0,
                              cache_write_tokens=100_000), 0.0125)


if __name__ == "__main__":
    unittest.main()
