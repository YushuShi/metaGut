import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import monthly_evidence_update as monthly
from scripts import run_claude_gemini_parallel_review as review


def complete_extraction():
    return monthly.normalize_and_apply_inversion(
        {
            "effect_size": 0.84,
            "effect_type": "RR",
            "ci_lower": 0.72,
            "ci_upper": 0.98,
            "p_value": 0.04,
            "total_n": 12000,
            "cases": 420,
            "comparison_type": "highest versus lowest intake",
            "comparison_direction": "higher_vs_lower",
            "comparison_group": "highest intake",
            "reference_group": "lowest intake",
            "unit": None,
            "scale": None,
            "adjusted_model": "multivariable-adjusted model",
            "subgroup": None,
            "stratum": None,
            "design": "cohort",
            "timing": "prediagnostic",
            "continent": "Europe",
            "exposure_measurement_type": "dietary_intake",
            "needs_inversion": False,
            "supporting_text": "The adjusted cohort estimate is reported.",
        }
    )


def gateway_cache_record(
    context_id="1|Vitamin B6|Colorectal cancer",
    *,
    stage="gemini_r3",
    model=None,
    model_reported=None,
    input_digest="input-digest",
    status="valid",
):
    model = model or (
        review.GEMINI_R3_MODEL
        if stage == "gemini_r3"
        else review.CLAUDE_R2_MODEL
    )
    model_reported = model if model_reported is None else model_reported
    unit_key = review._work_unit_key(stage, [context_id], "a" * 64 if stage == "gemini_r3" else "")
    dispatch_key = review._work_unit_key(stage, [context_id])
    output_text = json.dumps({"results": [{"context_id": context_id}]})
    record = {
        "schema_version": 1,
        "receipt_id": "receipt-1",
        "requested_at": "2026-09-03T00:00:00+00:00",
        "received_at": "2026-09-03T00:00:01+00:00",
        "stage": stage,
        "api_style": "chat_completions",
        "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
        "response_format_omitted": True,
        "model_requested": model,
        "model_reported": model_reported,
        "work_unit_key": unit_key,
        "dispatch_work_unit_key": dispatch_key,
        "attempt": 1,
        "context_ids": [context_id],
        "exposure_weights": {"Vitamin B6": 1},
        "input_digest": input_digest,
        "request_id": "request-1",
        "usage": {
            "input_tokens": 10,
            "cached_input_tokens": 0,
            "output_tokens": 2,
            "reasoning_tokens": 0,
        },
        "token_provenance": "provider_reported_via_cornell_gateway_response_usage",
        "response_cost_usd": "0.25",
        "cost_header_status": "validated_finite_nonnegative_gateway_header",
        "cost_provenance": "cornell_gateway_x-litellm-response-cost",
        "validation_status": status,
        "scientific_result_accepted": status == "valid",
        "validation_error": "bad response" if status == "invalid" else "",
        "safe_gateway_headers": {},
        "output_sha256": review.hashlib.sha256(output_text.encode()).hexdigest(),
        "output_text": output_text,
    }
    if status == "valid":
        record["validated_results"] = [{"context_id": context_id}]
    return record


class ClaudeGeminiParallelReviewTests(unittest.TestCase):
    def test_safe_error_redacts_credentials_and_cookie_values(self):
        secrets = [
            "bearer-example-value",
            "quoted-api-example",
            "plain-token-example",
            "session-cookie-example",
            "cookie-header-example",
            "sk-notarealtoken1234",
        ]
        value = "\n".join(
            [
                "safe prefix",
                f"Authorization: Bearer {secrets[0]}",
                f'"api_key": "{secrets[1]}"',
                f"access_token={secrets[2]}",
                f"session_cookie={secrets[3]}",
                f"Cookie: session={secrets[4]}; Path=/",
                secrets[5],
                "safe suffix",
            ]
        )
        redacted = review.safe_error(value)
        self.assertIn("safe prefix", redacted)
        self.assertIn("[REDACTED]", redacted)
        for secret in secrets:
            self.assertNotIn(secret, redacted)

    def test_cornell_gateway_url_is_exact_https_host_and_known_base(self):
        self.assertEqual(
            review._validated_cornell_base_url(
                "https://api.ai.it.cornell.edu/"
            ),
            "https://api.ai.it.cornell.edu",
        )
        self.assertEqual(
            review._validated_cornell_base_url(
                "https://api.ai.it.cornell.edu:443/v1/"
            ),
            "https://api.ai.it.cornell.edu/v1",
        )
        for value in (
            "http://api.ai.it.cornell.edu",
            "https://api.ai.it.cornell.edu.evil.example/v1",
            "https://user:password@api.ai.it.cornell.edu/v1",
            "https://api.ai.it.cornell.edu:444/v1",
            "https://api.ai.it.cornell.edu/other",
            "https://api.ai.it.cornell.edu/v1?redirect=evil",
            "https://api.ai.it.cornell.edu/v1?",
            "https://api.ai.it.cornell.edu/v1#fragment",
        ):
            with self.subTest(value=value):
                with self.assertRaisesRegex(RuntimeError, "approved HTTPS host"):
                    review._validated_cornell_base_url(value)

    def test_local_credential_loading_is_allowlisted_and_never_exported(self):
        with tempfile.TemporaryDirectory() as temporary:
            credentials = Path(temporary) / "mykey.env"
            credentials.write_text(
                "Cornell_API_Key=file-cornell-key\n"
                "API_Base_URI=https://api.ai.it.cornell.edu/v1\n"
                "NCBI_API_KEY=file-ncbi-key\n"
                "NCBI_EMAIL=reviewer@example.edu\n"
                "deepseek_api_key=must-not-load\n"
                "PASSWORD=must-not-export\n",
                encoding="utf-8",
            )
            environment = {
                "CORNELL_API_KEY": "ambient-cornell-key",
                "CORNELL_API_BASE_URL": "https://evil.example/v1",
                "UNCHANGED_VALUE": "preserved",
            }
            with patch.dict(os.environ, environment, clear=True):
                before = dict(os.environ)
                values = review._allowed_credential_values(credentials)
                self.assertEqual(dict(os.environ), before)
                with self.assertRaisesRegex(RuntimeError, "non-allowlisted"):
                    review._allowed_credential_values(
                        credentials, names=("deepseek_api_key",)
                    )
        self.assertEqual(values["Cornell_API_Key"], "file-cornell-key")
        self.assertEqual(
            values["API_Base_URI"], "https://api.ai.it.cornell.edu/v1"
        )
        self.assertEqual(values["NCBI_API_KEY"], "file-ncbi-key")
        self.assertNotIn("CORNELL_API_KEY", values)
        self.assertNotIn("deepseek_api_key", values)
        self.assertNotIn("PASSWORD", values)

    def test_client_uses_local_aliases_and_rejects_ambient_fallback(self):
        with tempfile.TemporaryDirectory() as temporary:
            credentials = Path(temporary) / "mykey.env"
            credentials.write_text(
                "Cornell_API_Key=test-key\n"
                "API_Base_URI=https://api.ai.it.cornell.edu/\n",
                encoding="utf-8",
            )
            expected_client = object()
            with (
                patch.object(review, "AUTHORIZED_CREDENTIAL_FILE", credentials),
                patch.object(review, "OpenAI", return_value=expected_client) as constructor,
                patch.dict(
                    os.environ,
                    {
                        "CORNELL_API_KEY": "ambient-key",
                        "CORNELL_API_BASE_URL": "https://evil.example/v1",
                    },
                    clear=True,
                ),
            ):
                before = dict(os.environ)
                client = review._configure_client()
                self.assertEqual(dict(os.environ), before)
            self.assertIs(client, expected_client)
            constructor.assert_called_once_with(
                api_key="test-key",
                base_url="https://api.ai.it.cornell.edu",
                timeout=600,
            )

            credentials.write_text(
                "NCBI_EMAIL=reviewer@example.edu\n", encoding="utf-8"
            )
            with (
                patch.object(review, "AUTHORIZED_CREDENTIAL_FILE", credentials),
                patch.dict(
                    os.environ,
                    {
                        "CORNELL_API_KEY": "ambient-key",
                        "CORNELL_API_BASE_URL": (
                            "https://api.ai.it.cornell.edu/v1"
                        ),
                    },
                    clear=True,
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "not configured"):
                    review._configure_client()

    def test_authorized_local_credential_path_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "actual.env"
            target.write_text("NCBI_EMAIL=reviewer@example.edu\n", encoding="utf-8")
            link = root / "mykey.env"
            link.symlink_to(target)
            with patch.object(review, "AUTHORIZED_CREDENTIAL_FILE", link):
                with self.assertRaisesRegex(RuntimeError, "must not be a symlink"):
                    review._authorized_credentials_file()

    def test_entrez_credentials_are_file_scoped_and_environment_unchanged(self):
        entrez = review.monthly_evidence_update.Entrez
        previous = (
            getattr(entrez, "email", None),
            getattr(entrez, "api_key", None),
            getattr(entrez, "tool", None),
            getattr(entrez, "max_tries", None),
        )
        with tempfile.TemporaryDirectory() as temporary:
            credentials = Path(temporary) / "mykey.env"
            credentials.write_text(
                "NCBI_EMAIL=file-reviewer@example.edu\n"
                "NCBI_API_KEY=file-ncbi-key\n",
                encoding="utf-8",
            )
            with (
                patch.object(review, "AUTHORIZED_CREDENTIAL_FILE", credentials),
                patch.object(
                    review.monthly_evidence_update,
                    "_ENTREZ_REJECTED_KEY_DIGEST",
                    None,
                ),
                patch.dict(
                    os.environ,
                    {
                        "NCBI_EMAIL": "ambient@example.edu",
                        "NCBI_API_KEY": "ambient-key",
                        "UNCHANGED_VALUE": "preserved",
                    },
                    clear=True,
                ),
            ):
                before = dict(os.environ)
                with review._configured_local_entrez():
                    self.assertEqual(entrez.email, "file-reviewer@example.edu")
                    self.assertEqual(entrez.api_key, "file-ncbi-key")
                    self.assertEqual(dict(os.environ), before)
                self.assertEqual(dict(os.environ), before)
        self.assertEqual(
            (
                getattr(entrez, "email", None),
                getattr(entrez, "api_key", None),
                getattr(entrez, "tool", None),
                getattr(entrez, "max_tries", None),
            ),
            previous,
        )

    def test_atomic_checkpoint_source_and_cost_writes_do_not_follow_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            victim = root / "victim.txt"
            victim.write_text("do not overwrite", encoding="utf-8")

            json_path = root / "checkpoint.json"
            json_path.symlink_to(victim)
            predictable = root / "checkpoint.json.tmp"
            predictable.symlink_to(victim)
            review.save_json(json_path, {"safe": True})
            self.assertEqual(victim.read_text(encoding="utf-8"), "do not overwrite")
            self.assertFalse(json_path.is_symlink())
            self.assertEqual(json.loads(json_path.read_text()), {"safe": True})
            self.assertTrue(predictable.is_symlink())

            bytes_path = root / "source.bin"
            bytes_path.symlink_to(victim)
            review._durable_atomic_write_bytes(bytes_path, b"verified source")
            self.assertEqual(bytes_path.read_bytes(), b"verified source")
            self.assertEqual(victim.read_text(encoding="utf-8"), "do not overwrite")

            cost_path = root / "ClaudeGeminiCost.txt"
            cost_path.symlink_to(victim)
            with (
                patch.object(review, "COST_PATH", cost_path),
                patch.object(review, "catalog_exposures", return_value=["Vitamin B6"]),
            ):
                review._write_cost_files(root / "output")
            self.assertFalse(cost_path.is_symlink())
            self.assertIn("Vitamin B6", cost_path.read_text())
            self.assertEqual(victim.read_text(encoding="utf-8"), "do not overwrite")

    def test_valid_cache_requires_exact_accepted_receipt_before_reuse(self):
        context_id = "1|Vitamin B6|Colorectal cancer"
        stage = "claude_r2"
        unit_key = review._work_unit_key(stage, [context_id])
        output_text = json.dumps({"results": [{"context_id": context_id}]})
        output_sha256 = review.hashlib.sha256(output_text.encode()).hexdigest()
        validated_results = [{"context_id": context_id, "marker": "cached"}]
        _contracted, current_input_digest = review._gateway_prompt_contract(
            stage=stage,
            model=review.CLAUDE_R2_MODEL,
            system="system",
            prompt="prompt",
            schema=review._response_schema(stage),
            last_feedback="",
        )
        shared = {
            "schema_version": 1,
            "receipt_id": "receipt-1",
            "requested_at": "2026-09-02T00:00:00+08:00",
            "received_at": "2026-09-02T00:00:01+08:00",
            "stage": stage,
            "api_style": "chat_completions",
            "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
            "response_format_omitted": True,
            "model_requested": review.CLAUDE_R2_MODEL,
            "model_reported": review.CLAUDE_R2_MODEL,
            "work_unit_key": unit_key,
            "dispatch_work_unit_key": unit_key,
            "attempt": 1,
            "context_ids": [context_id],
            "exposure_weights": {"Vitamin B6": 1},
            "input_digest": current_input_digest,
            "request_id": "request-1",
            "usage": {
                "input_tokens": 10,
                "cached_input_tokens": 0,
                "output_tokens": 2,
                "reasoning_tokens": 0,
            },
            "token_provenance": "provider_reported_via_cornell_gateway_response_usage",
            "output_sha256": output_sha256,
            "response_cost_usd": "0.25",
            "cost_header_status": "validated_finite_nonnegative_gateway_header",
            "cost_provenance": "cornell_gateway_x-litellm-response-cost",
            "validation_status": "valid",
            "scientific_result_accepted": True,
            "validation_error": "",
            "safe_gateway_headers": {},
        }

        class MustNotCall:
            @property
            def chat(self):
                raise AssertionError("gateway must not be called")

        def write_pair(output, cache_changes=None, receipt_changes=None):
            review.save_json(output / "active_dispatch.json", {"schema_version": 1, "process_id": None, "active_units": []})
            cache = {
                **shared,
                "output_text": output_text,
                "validated_results": validated_results,
                **(cache_changes or {}),
            }
            receipt = {
                **shared,
                **(receipt_changes or {}),
            }
            cache_dir = output / "model_response_cache" / stage
            cache_path = cache_dir / f"{unit_key}_0001.json"
            review.save_json(cache_path, cache)
            review.save_json(
                output / "gateway_receipts.json",
                {"schema_version": 1, "receipt_count": 1, "receipts": [receipt]},
            )
            return cache_path

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            write_pair(output)
            results = review._call_gateway_json(
                MustNotCall(),
                output_dir=output,
                stage=stage,
                model=review.CLAUDE_R2_MODEL,
                system="system",
                prompt="prompt",
                context_ids=[context_id],
                exposure_weights={"Vitamin B6": 1},
                validator=lambda _payload: validated_results,
            )
            self.assertEqual(results, validated_results)
            self.assertTrue(review.audit_model_cache_acceptance(output)["consistent"])

        mismatch_cases = (
            (
                "cache_false",
                {"scientific_result_accepted": False},
                {},
            ),
            (
                "cache_missing_acceptance",
                {"scientific_result_accepted": None},
                {},
            ),
            (
                "raw_sha",
                {"output_text": output_text + " tampered"},
                {},
            ),
            (
                "receipt_status",
                {},
                {
                    "validation_status": "invalid",
                    "scientific_result_accepted": False,
                },
            ),
            (
                "receipt_identity",
                {},
                {"input_digest": "other-input"},
            ),
            (
                "receipt_usage",
                {},
                {
                    "usage": {
                        "input_tokens": 999,
                        "cached_input_tokens": 0,
                        "output_tokens": 2,
                        "reasoning_tokens": 0,
                    }
                },
            ),
            (
                "receipt_exposure_weights",
                {},
                {"exposure_weights": {"Vitamin B6": 2}},
            ),
            (
                "context_coverage",
                {"validated_results": [{"context_id": "different"}]},
                {},
            ),
        )
        for name, cache_changes, receipt_changes in mismatch_cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                output = Path(temporary)
                write_pair(output, cache_changes, receipt_changes)
                with self.assertRaises(RuntimeError):
                    review._call_gateway_json(
                        MustNotCall(),
                        output_dir=output,
                        stage=stage,
                        model=review.CLAUDE_R2_MODEL,
                        system="system",
                        prompt="prompt",
                        context_ids=[context_id],
                        exposure_weights={"Vitamin B6": 1},
                        validator=lambda _payload: [],
                    )

    def test_cache_request_binding_and_exact_reported_model_are_fail_closed(self):
        context_id = "1|Vitamin B6|Colorectal cancer"
        _prompt, input_digest = review._gateway_prompt_contract(
            stage="gemini_r3",
            model=review.GEMINI_R3_MODEL,
            system="system",
            prompt="prompt",
            schema=review._response_schema("gemini_r3"),
            last_feedback="",
        )
        record = gateway_cache_record(context_id, input_digest=input_digest)
        cache_path = Path(
            f"{record['work_unit_key']}_{record['attempt']:04d}.json"
        )
        arguments = {
            "stage": "gemini_r3",
            "model": review.GEMINI_R3_MODEL,
            "base_unit_key": record["work_unit_key"],
            "dispatch_work_unit_key": record["dispatch_work_unit_key"],
            "context_ids": [context_id],
            "exposure_weights": {"Vitamin B6": 1},
            "input_digest": input_digest,
        }
        self.assertTrue(
            review._cache_matches_current_request(cache_path, record, **arguments)
        )
        self.assertFalse(
            review._cache_matches_current_request(
                cache_path, record, **{**arguments, "input_digest": "stale"}
            )
        )

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            wrong = gateway_cache_record(
                context_id,
                input_digest=input_digest,
                model_reported="not-gemini-3.7-flash",
            )
            cache_dir = output / "model_response_cache" / "gemini_r3"
            review.save_json(
                cache_dir / f"{wrong['work_unit_key']}_0001.json", wrong
            )
            review.save_json(
                output / "gateway_receipts.json",
                {
                    "schema_version": 1,
                    "receipt_count": 1,
                    "receipts": [review._gateway_receipt_from_cache(wrong)],
                },
            )
            with self.assertRaisesRegex(RuntimeError, "exact approved provider model"):
                review.audit_model_cache_acceptance(output)

    def test_orphan_cache_reconstructs_receipt_and_advances_received_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            record = gateway_cache_record()
            cache_path = (
                output
                / "model_response_cache"
                / "gemini_r3"
                / f"{record['work_unit_key']}_0001.json"
            )
            review.save_json(cache_path, record)
            review._write_active_dispatch(
                output,
                stage="gemini_r3",
                model=review.GEMINI_R3_MODEL,
                units=[
                    {
                        "work_unit_key": record["dispatch_work_unit_key"],
                        "context_ids": list(record["context_ids"]),
                    }
                ],
            )
            active = review.load_json(output / "active_dispatch.json", {})
            active["process_id"] = 999999999
            review.save_json(output / "active_dispatch.json", active)
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                recovered = review.recover_interrupted_active_dispatch(
                    output,
                    stage="gemini_r3",
                    model=review.GEMINI_R3_MODEL,
                    expected={record["context_ids"][0]: {"exposure": "Vitamin B6"}},
                    completed_context_ids=[],
                )
                review._reconcile_gateway_cache_receipt(output, cache_path, record)
            self.assertEqual(recovered, 0)
            self.assertFalse((output / "unknown_billing_receipts.json").exists())
            receipt = review.load_json(output / "gateway_receipts.json", {})[
                "receipts"
            ][0]
            self.assertEqual(receipt["validation_status"], "valid")
            self.assertTrue(receipt["scientific_result_accepted"])

            receipt["validation_status"] = "received"
            receipt["scientific_result_accepted"] = False
            review.save_json(
                output / "gateway_receipts.json",
                {"schema_version": 1, "receipt_count": 1, "receipts": [receipt]},
            )
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                review._reconcile_gateway_cache_receipt(output, cache_path, record)
            repaired = review.load_json(output / "gateway_receipts.json", {})[
                "receipts"
            ][0]
            self.assertEqual(repaired["validation_status"], "valid")
            self.assertTrue(repaired["scientific_result_accepted"])

    def test_live_cache_first_window_stays_strict_and_is_not_reconciled(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            record = gateway_cache_record()
            cache_path = (
                output
                / "model_response_cache"
                / "gemini_r3"
                / f"{record['work_unit_key']}_0001.json"
            )
            review.save_json(cache_path, record)
            receipt = review._gateway_receipt_from_cache(record)
            receipt["validation_status"] = "received"
            receipt["scientific_result_accepted"] = False
            review.save_json(
                output / "gateway_receipts.json",
                {"schema_version": 1, "receipt_count": 1, "receipts": [receipt]},
            )
            review._write_active_dispatch(
                output,
                stage="gemini_r3",
                model=review.GEMINI_R3_MODEL,
                units=[
                    {
                        "work_unit_key": record["dispatch_work_unit_key"],
                        "context_ids": list(record["context_ids"]),
                    }
                ],
            )

            with self.assertRaisesRegex(RuntimeError, "acceptance differs"):
                review.audit_model_cache_acceptance(output)
            with self.assertRaisesRegex(
                review.OperationalProblem, "live parallel-review writer"
            ), patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                review._reconcile_all_gateway_cache_receipts(output)
            with patch.object(
                review,
                "prepare_r1_lineage",
                side_effect=AssertionError("must stop before preparation"),
            ), self.assertRaisesRegex(
                review.OperationalProblem, "live parallel-review writer"
            ):
                review.run_r2(output, client=object())
            with patch.object(
                review,
                "_sealed_complete_r2_for_r3",
                side_effect=AssertionError("must stop before R2 inspection"),
            ), self.assertRaisesRegex(
                review.OperationalProblem, "live parallel-review writer"
            ):
                review.run_r3(output, client=object())
            unchanged = review.load_json(output / "gateway_receipts.json", {})[
                "receipts"
            ][0]
            self.assertEqual(unchanged["validation_status"], "received")
            self.assertFalse(unchanged["scientific_result_accepted"])

            dispatch = review.load_json(output / "active_dispatch.json", {})
            dispatch["process_id"] = 999999999
            review.save_json(output / "active_dispatch.json", dispatch)
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                self.assertEqual(
                    review._reconcile_all_gateway_cache_receipts(output), 1
                )
            self.assertTrue(review.audit_model_cache_acceptance(output)["consistent"])

    def test_worker_may_reconcile_only_its_exact_current_dispatch_cache(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            record = gateway_cache_record()
            cache_path = (
                output
                / "model_response_cache"
                / "gemini_r3"
                / f"{record['work_unit_key']}_0001.json"
            )
            review.save_json(cache_path, record)
            review.save_json(
                output / "gateway_receipts.json",
                {
                    "schema_version": 1,
                    "receipt_count": 1,
                    "receipts": [review._gateway_receipt_from_cache(record)],
                },
            )
            review._write_active_dispatch(
                output,
                stage=record["stage"],
                model=record["model_requested"],
                units=[
                    {
                        "work_unit_key": record["dispatch_work_unit_key"],
                        "context_ids": list(record["context_ids"]),
                    }
                ],
            )
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                review._reconcile_gateway_cache_receipt(
                    output,
                    cache_path,
                    record,
                    allow_current_dispatch=True,
                )

            dispatch = review.load_json(output / "active_dispatch.json", {})
            dispatch["active_units"][0]["context_ids"] = ["different-context"]
            review.save_json(output / "active_dispatch.json", dispatch)
            with self.assertRaisesRegex(
                review.OperationalProblem, "live parallel-review writer"
            ), patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                review._reconcile_gateway_cache_receipt(
                    output,
                    cache_path,
                    record,
                    allow_current_dispatch=True,
                )

    def test_pdf_pow_cookie_and_solution_are_not_retained(self):
        challenge = {"algorithm": "sha256", "difficulty": 1, "nonce": "public"}
        cookie_value = "secret-solved-pow-value"
        sent_cookies = []

        def exact_get(_url, *, accept, cookie=""):
            sent_cookies.append(cookie)
            if len(sent_cookies) == 1:
                return b"challenge", {
                    "status": 200,
                    "content_type": "text/html",
                    "cookie_sent": False,
                }
            return b"%PDF verified", {
                "status": 200,
                "content_type": accept,
                "cookie_sent": True,
            }

        with (
            patch.object(review, "_exact_pmc_get", side_effect=exact_get),
            patch.object(review, "validate_pow_challenge", return_value=challenge),
            patch.object(review, "solve_pow_challenge", return_value="secret-solution"),
            patch.object(review, "pow_cookie_value", return_value=cookie_value),
        ):
            _pdf, receipt = review._download_official_pmc_pdf_once(
                "https://pmc.ncbi.nlm.nih.gov/articles/PMC1/pdf/article.pdf"
            )
        serialized = json.dumps(receipt, sort_keys=True)
        self.assertEqual(
            sent_cookies,
            ["", f"{review.POW_COOKIE_NAME}={cookie_value}"],
        )
        self.assertNotIn(cookie_value, serialized)
        self.assertNotIn("secret-solution", serialized)
        self.assertNotIn("solution", receipt)
        self.assertTrue(receipt["pow_solved"])
        self.assertEqual(
            receipt["cookie_value_sha256"],
            review.hashlib.sha256(sent_cookies[1].encode()).hexdigest(),
        )

    def test_dense_r2_and_r3_contexts_are_split_deterministically(self):
        expected = {
            f"1|Exposure {index:02d}|Colorectal cancer": {
                "pmid": "1",
                "exposure": f"Exposure {index:02d}",
            }
            for index in range(25)
        }
        articles = {"1": {"pmid": "1"}}
        units = review._make_r2_units(expected, articles, set(), batch_size=1)
        self.assertEqual([len(unit["context_ids"]) for unit in units], [12, 12, 1])
        self.assertEqual(
            units,
            review._make_r2_units(expected, articles, set(), batch_size=1),
        )
        completed = set(units[0]["context_ids"])
        remaining = review._make_r2_units(
            expected, articles, completed, batch_size=1
        )
        self.assertEqual(sum(len(unit["context_ids"]) for unit in remaining), 13)

        gated = {
            context_id: {
                "context_id": context_id,
                "pmid": "1",
                "pmcid": "pmc123",
            }
            for context_id in expected
        }
        r3_units = review._make_r3_units(gated, set())
        self.assertEqual([len(unit["context_ids"]) for unit in r3_units], [8, 8, 8, 1])
        self.assertTrue(all(unit["pmcid"] == "PMC123" for unit in r3_units))

    def test_blank_titles_are_repaired_from_official_pubmed_without_optional_fields(self):
        parsed_book = review.monthly_evidence_update.book_article_record(
            {
                "BookDocument": {
                    "PMID": "123",
                    "ArticleTitle": "",
                    "Book": {"BookTitle": "Official indexed book title"},
                },
                "PubmedBookData": {},
            }
        )
        self.assertEqual(parsed_book["title"], "Official indexed book title")
        candidates = {
            "articles": [
                {
                    "pmid": "123",
                    "title": "",
                    "abstract": "legacy abstract",
                    "mesh": ["legacy"],
                    "candidate_contexts": [],
                }
            ]
        }
        official = {
            "123": {
                "pmid": "123",
                "title": "Official PubMed title",
                "abstract": "",
                "mesh": [],
                "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/123/",
            }
        }
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            with patch.object(
                review,
                "_configured_local_entrez",
                return_value=contextlib.nullcontext(),
            ), patch.object(
                review.monthly_evidence_update,
                "entrez_fetch",
                return_value=(official, 1),
            ) as fetch:
                repaired, receipt = review._r2_candidates_with_official_metadata(
                    output, candidates
                )
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(repaired["articles"][0]["title"], "Official PubMed title")
            self.assertEqual(repaired["articles"][0]["abstract"], "legacy abstract")
            self.assertEqual(repaired["articles"][0]["mesh"], ["legacy"])
            self.assertEqual(
                receipt["repairs"][0]["officially_absent_optional_fields"],
                ["abstract", "mesh"],
            )
            with patch.object(
                review.monthly_evidence_update,
                "entrez_fetch",
                side_effect=AssertionError("cached repair must be reused"),
            ):
                cached, cached_receipt = review._r2_candidates_with_official_metadata(
                    output, candidates
                )
            self.assertEqual(cached, repaired)
            self.assertEqual(cached_receipt, receipt)

    def test_split_pmcid_units_share_one_exact_canonical_source_proof(self):
        text = "Complete official article text. " * 220
        normalized = text.rstrip() + "\n"
        base = {
            "schema_version": 2,
            "pmcid": "PMC123",
            "pmid": "123",
            "status": "verified_full_text",
            "source_route": "efetch",
            "source_format": "jats_xml",
            "identity_verified": True,
            "direct_article_body_verified": True,
            "minimum_characters_required": 5000,
            "characters": len(normalized),
            "raw_sha256": "a" * 64,
            "text_sha256": review.hashlib.sha256(normalized.encode()).hexdigest(),
        }
        first_receipt = review._finalize_source_receipt(base)
        equivalent_receipt = review._finalize_source_receipt(
            {**base, "raw_sha256": "b" * 64}
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            first = review._register_r3_source(
                output, "PMC123", "123", text, first_receipt
            )
            second = review._register_r3_source(
                output, "pmc123", "123", text, first_receipt
            )
            self.assertEqual(second, first)
            with self.assertRaises(review.OperationalProblem):
                review._register_r3_source(
                    output, "pmc123", "123", text, equivalent_receipt
                )
            row = {
                "context_id": "123|Vitamin B6|Colorectal cancer",
                "pmid": "123",
                "pmcid": "PMC123",
                "source_identifier": "PMC123",
                **review._r3_source_binding(first),
            }
            review._validate_r3_source_proofs(
                [row], {"PMC123": first}, exact_coverage=True
            )
            changed = normalized + "scientific change"
            changed_receipt = review._finalize_source_receipt(
                {
                    **base,
                    "characters": len(changed.rstrip() + "\n"),
                    "text_sha256": review.hashlib.sha256(
                        (changed.rstrip() + "\n").encode()
                    ).hexdigest(),
                }
            )
            with self.assertRaises(review.OperationalProblem):
                review._register_r3_source(
                    output, "PMC123", "123", changed, changed_receipt
                )

    def test_catalog_union_and_cost_file_have_one_row_per_exposure(self):
        exposures = review.catalog_exposures()
        self.assertEqual(len(exposures), 447)
        self.assertEqual(len(set(exposures)), 447)
        self.assertNotIn("Diet pills", exposures)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                review._write_cost_files(root / "parallel")
            rows = (root / "ClaudeGeminiCost.txt").read_text(
                encoding="utf-8"
            ).splitlines()
        self.assertEqual(len(rows), 447)
        self.assertEqual([row.split("\t", 1)[0] for row in rows], exposures)
        self.assertTrue(all("claude_r2_calls=0" in row for row in rows))
        self.assertTrue(all("gemini_r3_calls=0" in row for row in rows))

    def test_prepared_lineage_has_exact_precedence_counts_and_hashes(self):
        output = review.OUTPUT_DIR
        manifest = json.loads(
            (output / "r1_precedence_manifest.json").read_text(encoding="utf-8")
        )
        candidates = json.loads(
            (output / "r1_pass_candidates.json").read_text(encoding="utf-8")
        )
        first_packet = json.loads(
            (output / "r1_pass_packet.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["catalog_exposure_count"], 447)
        self.assertTrue(manifest["source_scope_union_matches_current_catalogs"])
        self.assertEqual(manifest["source_scope_union_exposures"], 447)
        self.assertEqual(len(manifest["exposure_dispositions"]), 447)
        self.assertEqual(
            manifest["exposure_disposition_summary"],
            {"no_candidate": 44, "pass_and_fail": 321, "fail_only": 82},
        )
        self.assertEqual(manifest["selected_contexts"], 264044)
        self.assertEqual(manifest["selected_pass"], 21757)
        self.assertEqual(manifest["selected_fail"], 242287)
        self.assertEqual(manifest["decision_conflict_count"], 26)
        self.assertEqual(len(candidates["articles"]), 11584)
        self.assertEqual(
            sum(len(article["candidate_contexts"]) for article in candidates["articles"]),
            21757,
        )
        queue = manifest["prepared_r1_queue"]
        self.assertEqual(
            queue["r1_pass_candidates_payload_sha256"],
            review.stable_digest(candidates),
        )
        self.assertEqual(
            queue["r1_pass_packet_payload_sha256"],
            review.stable_digest(first_packet),
        )
        expected = review._expected_contexts(candidates)
        review._validate_prepared_r1_queue(
            output, candidates, first_packet, expected
        )
        with self.assertRaisesRegex(RuntimeError, "candidate queue digest mismatch"):
            review._validate_prepared_r1_queue(
                output,
                {**candidates, "catalog_exposure_count": 448},
                first_packet,
                expected,
            )
        self.assertEqual(
            [source["source"] for source in manifest["sources"]],
            [source["name"] for source in review.R1_SOURCES],
        )
        self.assertEqual(
            [
                (
                    source["selected_contexts_after_precedence"],
                    source["selected_pass_after_precedence"],
                    source["selected_fail_after_precedence"],
                )
                for source in manifest["sources"]
            ],
            [
                (156015, 16197, 139818),
                (105411, 4944, 100467),
                (135, 18, 117),
                (2483, 598, 1885),
            ],
        )
        expected_hashes = {
            "1900-01-01_2026-08-16_all-exposures_v4": (
                "60a5ab50cf7f4c42aa8d4ef7beb67ab6c92b17026ce8f9068f6a45a9cca2cfb0",
                "4d673e15c9159be36395d916a9f06fe83081e5274ad33cfbf61de363ceb78b89",
            ),
            "all_history_through_2026-08-29": (
                "3b5890178c31e369dedc982a5e675d44f3276645067d308768d7d17f11536477",
                "aa80a1eec0fc1001a1918195997f71e19087ce810eda33d5f7e516bbdcb7d147",
            ),
            "bacterial_alias_delta_through_2026-08-29": (
                "3daacc44ab6e4c1ec4775ab5c720efd4eef507b58eb9ae77117cce28d8e7f263",
                "9968b02baeb067282b7259e30c4d7607c4fa2eee7057fe0ebb4a21c968c29d4f",
            ),
            "vitamin_b6_plp_diet_v2_all_history_through_2026-08-29": (
                "e79850f8d233d1bb767c3cbb32fecb1cd2ab49e22651501299112340fff7ab13",
                "7a8eecfd0c27dbe757343e9d61d4321b9c5ddf4aa41947b642c18902405e192d",
            ),
        }
        self.assertEqual(
            {
                source["source"]: (
                    source["candidate_sha256"],
                    source["first_screen_sha256"],
                )
                for source in manifest["sources"]
            },
            expected_hashes,
        )

    def test_r2_prompt_article_evidence_is_title_abstract_mesh_only(self):
        articles = [
            {
                "pmid": "1",
                "title": "Title",
                "abstract": "Abstract",
                "mesh": ["Term"],
                "authors": ["Must Not Be Sent"],
                "journal": "Must Not Be Sent",
            }
        ]
        expected = {
            "1|Vitamin B6|Colorectal cancer": {
                "pmid": "1",
                "exposure": "Vitamin B6",
                "cancer": "Colorectal cancer",
            }
        }
        prompt = review._r2_prompt(articles, expected)
        payload = json.loads(prompt.split("ARTICLES:\n", 1)[1])
        self.assertEqual(
            set(payload[0]), {"pmid", "title", "abstract", "mesh", "contexts"}
        )
        self.assertNotIn("Must Not Be Sent", prompt)

    def test_post_wald_gate_is_fair_or_missing_not_ambiguity(self):
        base = {
            "eligibility": "INCLUDE",
            "pmcid": "PMC1",
            "extraction": complete_extraction(),
            "jbi": {"grade": "Moderate"},
            "needs_full_text": True,
            "exposure_classification_ambiguous": True,
        }
        gated = review.apply_parallel_r3_gate(base)
        self.assertEqual(gated["parallel_r3_gate_reasons"], [])
        self.assertFalse(gated["needs_full_text"])
        self.assertFalse(gated["full_text_eligible"])

        fair = review.apply_parallel_r3_gate(
            {**base, "jbi": {"grade": "Fair"}}
        )
        self.assertTrue(fair["needs_full_text"])
        self.assertTrue(fair["full_text_eligible"])

        invalid = complete_extraction()
        invalid["ci_lower"] = 1.4
        missing = review.apply_parallel_r3_gate(
            {**base, "pmcid": "", "extraction": invalid}
        )
        self.assertTrue(missing["needs_full_text"])
        self.assertFalse(missing["full_text_eligible"])
        self.assertIn("invalid_quantitative_bundle", missing["parallel_r3_gate_reasons"][0])

    def test_sealed_r2_recomputes_gate_and_defers_malformed_pmcid(self):
        context_id = "1|Vitamin B6|Colorectal cancer"
        row = {
            "context_id": context_id,
            "pmid": "1",
            "pmcid": "not-a-pmcid",
            "title": "Eligible cohort",
            "exposure": "Vitamin B6",
            "cancer": "Colorectal cancer",
            "eligibility": "INCLUDE",
            "extraction": complete_extraction(),
            "jbi": {"grade": "Fair"},
            "needs_full_text": True,
            # This was truthy under the earlier route and must now be corrected.
            "full_text_eligible": True,
            "parallel_r3_gate_reasons": [
                "JBI remains Fair after Claude R2"
            ],
            "wald_completed_before_parallel_r3_gate": True,
        }
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review.save_json(
                output / "r1_pass_packet.json", {"input_digest": "r1", "pass": 1}
            )
            review.save_json(
                output / "claude_r2_results.json",
                {
                    "status": "complete",
                    "source_first_input_digest": "r1",
                    "expected_contexts": 1,
                    "completed_contexts": 1,
                    "results": [row],
                },
            )
            _sealed, routed = review._sealed_complete_r2_for_r3(output)
        self.assertFalse(routed[0]["full_text_eligible"])
        self.assertEqual(routed[0]["pmcid"], "")
        self.assertEqual(routed[0]["pmcid_input"], "not-a-pmcid")
        self.assertEqual(routed[0]["r3_source_deferral_code"], "INVALID_PMCID")

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review.save_json(
                output / "r1_pass_packet.json", {"input_digest": "r1", "pass": 1}
            )
            review.save_json(
                output / "claude_r2_progress.json", {"results": [row]}
            )
            with self.assertRaisesRegex(RuntimeError, "Claude R2 final packet"):
                review._sealed_complete_r2_for_r3(output)

    def test_r3_schema_and_exact_wrong_exposure_alias_use_canonical_code(self):
        code_schema = review._r3_response_schema()["schema"]["properties"][
            "results"
        ]["items"]["properties"]["exclusion_code"]
        self.assertEqual(
            code_schema["enum"],
            [None, *sorted(monthly.EXCLUSION_CODES)],
        )
        context_id = "1|Vitamin B6|Colorectal cancer"
        expected = {
            context_id: {
                "context_id": context_id,
                "pmid": "1",
                "pmcid": "PMC1",
                "title": "Wrong exposure report",
                "exposure": "Vitamin B6",
                "cancer": "Colorectal cancer",
            }
        }
        results = review._normalise_r3_payload(
            {
                "results": [
                    {
                        "context_id": context_id,
                        "status": "EXCLUDE",
                        "exclusion_code": "EXCLUDE_WRONG_EXPOSURE",
                        "reason": "The article evaluates a different exposure.",
                    }
                ]
            },
            expected,
            pmcid="PMC1",
            source_sha256="a" * 64,
            full_text_characters=6000,
        )
        self.assertEqual(results[0]["exclusion_code"], "S2-EXPOSURE-MISMATCH")

    def test_wald_completion_occurs_before_parallel_gate(self):
        extraction = complete_extraction()
        extraction["p_value"] = None
        extraction["ci_provenance"] = {
            "level": 95,
            "two_sided": True,
            "same_estimate": True,
            "same_model": True,
            "same_stratum": True,
            "method": "Wald",
            "kind": "confidence interval",
            "supporting_text": "The same adjusted estimate has a 95% Wald CI.",
        }
        holder = {"extraction": extraction}
        self.assertTrue(monthly.add_wald_p_value(holder))
        item = {
            "eligibility": "INCLUDE",
            "pmcid": "PMC1",
            "extraction": extraction,
            "jbi": {"grade": "Moderate"},
        }
        self.assertEqual(review.r3_gate_reasons(item), [])

    def test_strict_jats_requires_exact_pmcid_pmid_and_direct_body(self):
        body = (
            "This cohort reports digestive cancer incidence and quantitative evidence. "
            * 20
        )
        valid = f"""
        <pmc-articleset><article><front><article-meta>
          <article-id pub-id-type="pmc">PMC123</article-id>
          <article-id pub-id-type="pmid">456</article-id>
        </article-meta></front><body><sec><p>{body}</p></sec></body></article>
        </pmc-articleset>
        """.encode()
        text, receipt = review._validate_pmc_jats(
            valid, expected_pmcid="PMC123", expected_pmid="456"
        )
        self.assertIn("digestive cancer incidence", text)
        self.assertTrue(receipt["identity_verified"])
        self.assertTrue(receipt["direct_article_body_verified"])
        with self.assertRaises(review.OperationalProblem):
            review._validate_pmc_jats(
                valid, expected_pmcid="PMC123", expected_pmid="999"
            )
        nested_body = valid.replace(b"<body>", b"<sub-article><body>").replace(
            b"</body>", b"</body></sub-article>"
        )
        with self.assertRaises(review.OperationalProblem):
            review._validate_pmc_jats(
                nested_body, expected_pmcid="PMC123", expected_pmid="456"
            )

    def test_cached_pmc_xml_is_revalidated_without_network(self):
        body = "This direct body contains substantive digestive cancer evidence. " * 100
        raw = f"""
        <article><front><article-meta>
          <article-id pub-id-type="pmc">123</article-id>
          <article-id pub-id-type="pmid">456</article-id>
        </article-meta></front><body><sec><p>{body}</p></sec></body></article>
        """.encode()
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review._save_bytes(
                output / "verified_pmc_sources" / "PMC123" / "article.xml", raw
            )
            with patch.object(
                review.monthly_evidence_update,
                "fetch_pmc_full_text",
                side_effect=AssertionError("network must not be used"),
            ):
                text, receipt = review._verified_pmc_text(output, "PMC123", "456")
        self.assertTrue(text.startswith("This direct body"))
        self.assertEqual(receipt["source_route"], "cached_jats_revalidation")

    def test_completed_r3_source_is_revalidated_from_raw_artifacts_on_resume(self):
        body = "This direct body contains substantive digestive cancer evidence. " * 100
        raw = f"""
        <article><front><article-meta>
          <article-id pub-id-type="pmc">123</article-id>
          <article-id pub-id-type="pmid">456</article-id>
        </article-meta></front><body><sec><p>{body}</p></sec></body></article>
        """.encode()
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            source_dir = output / "verified_pmc_sources" / "PMC123"
            review._save_bytes(source_dir / "article.xml", raw)
            text, receipt = review._verified_pmc_text(output, "PMC123", "456")
            source = review._register_r3_source(
                output, "PMC123", "456", text, receipt
            )
            row = {
                "context_id": "456|Vitamin B6|Colorectal cancer",
                "pmid": "456",
                "pmcid": "PMC123",
                "source_identifier": "PMC123",
                **review._r3_source_binding(source),
            }
            manifest = {"PMC123": source}
            review._revalidate_completed_r3_sources(output, [row], manifest)
            review._save_bytes(source_dir / "body.txt", b"tampered\n")
            with self.assertRaises(review.OperationalProblem):
                review._revalidate_completed_r3_sources(output, [row], manifest)

    def test_source_order_falls_back_from_jats_to_verified_official_html(self):
        abstract = "Abstract evidence. " * 350
        main = "Complete methods, results, and discussion evidence. " * 350
        url = "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/"
        html = f"""<html><head>
        <link rel="canonical" href="{url}">
        <meta name="citation_pmid" content="123">
        <meta name="citation_title" content="Complete PMC article">
        <meta name="citation_fulltext_html_url" content="{url}">
        </head><body><div class="pmc-article-section"
        data-article-db="pmc" data-article-id="PMC123">
        <main id="main-content"><article><section class="body main-article-body">
        <section class="abstract"><h2>Abstract</h2><p>{abstract}</p></section>
        <section id="methods"><h2>Methods</h2><p>{main}</p>
        <p>{main}</p><p>{main}</p></section>
        </section></article></main></div></body></html>""".encode()
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            with patch.object(
                review,
                "_configured_local_entrez",
                return_value=contextlib.nullcontext(),
            ), patch.object(
                review.monthly_evidence_update,
                "fetch_pmc_full_text",
                side_effect=RuntimeError("JATS unavailable"),
            ), patch.object(
                review.monthly_evidence_update,
                "fetch_pmc_html_full_text",
                return_value=(html, 1),
            ):
                text, receipt = review._verified_pmc_text(output, "PMC123", "123")
            self.assertIn("Complete methods", text)
            self.assertEqual(receipt["source_format"], "pmc_html")
            self.assertEqual(receipt["source_route"], "canonical_official_pmc_html")
            with patch.object(
                review.monthly_evidence_update,
                "fetch_pmc_full_text",
                side_effect=AssertionError("cached source must avoid network"),
            ):
                cached_text, cached_receipt = review._verified_pmc_text(
                    output, "PMC123", "123"
                )
            self.assertEqual(cached_text, text)
            self.assertEqual(cached_receipt, receipt)

    def test_source_order_uses_identity_verified_pdf_only_after_html_failure(self):
        url = "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/"
        link_html = f"""<html><head>
        <link rel="canonical" href="{url}">
        <meta name="citation_pmid" content="123">
        <meta name="citation_title" content="Complete PMC article">
        <meta name="citation_doi" content="10.1000/example">
        <meta name="citation_fulltext_html_url" content="{url}">
        <meta name="citation_pdf_url" content="{url}pdf/article.pdf">
        </head><body><div class="pmc-article-section"
        data-article-id="PMC123"></div></body></html>""".encode()
        pdf = b"%PDF mocked exact bytes"
        text = "Complete verified PDF scientific article evidence. " * 140
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review.save_json(
                output / "r2_input_candidates.json",
                {
                    "articles": [
                        {
                            "pmid": "123",
                            "title": "Complete PMC article",
                            "doi": "10.1000/example",
                        }
                    ]
                },
            )
            with patch.object(
                review,
                "_configured_local_entrez",
                return_value=contextlib.nullcontext(),
            ), patch.object(
                review.monthly_evidence_update,
                "fetch_pmc_full_text",
                side_effect=RuntimeError("JATS unavailable"),
            ), patch.object(
                review.monthly_evidence_update,
                "fetch_pmc_html_full_text",
                return_value=(link_html, 1),
            ), patch.object(
                review,
                "_download_official_pmc_pdf_once",
                side_effect=[(pdf, {"attempt": 1}), (pdf, {"attempt": 2})],
            ) as download, patch.object(
                review,
                "validate_and_extract_pmc_pdf",
                return_value=(text, {"receipt_sha256": "a" * 64}),
            ):
                loaded, receipt = review._verified_pmc_text(
                    output, "PMC123", "123"
                )
            self.assertEqual(download.call_count, 2)
            self.assertEqual(loaded, text.rstrip() + "\n")
            self.assertEqual(receipt["source_format"], "pmc_pdf")
            self.assertEqual(
                receipt["source_route"],
                "canonical_pmc_html_declared_verified_pdf",
            )

    def test_operational_problem_is_not_an_exclusion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            output.mkdir()
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                review._record_problem(
                    output,
                    stage="claude_r2",
                    model=review.CLAUDE_R2_MODEL,
                    work_unit_key="unit",
                    context_ids=["1|Vitamin B6|Colorectal cancer"],
                    error="gateway timeout Authorization: secret",
                )
                review.write_outputs_and_state(output, stopped_reason="test")
            exclusions = json.loads(
                (output / "exclusions.json").read_text(encoding="utf-8")
            )
            errors = json.loads(
                (output / "claude_r2_errors.json").read_text(encoding="utf-8")
            )
        self.assertEqual(exclusions["exclusions"], [])
        self.assertEqual(errors["unresolved_count"], 1)
        self.assertNotIn("secret", json.dumps(errors))

    def test_bounded_fake_chat_gateway_writes_receipt_cost_and_no_response_format(self):
        class RawResponse:
            headers = {
                "x-request-id": "request-1",
                "x-litellm-response-cost": "0.25",
                "authorization": "must-not-be-saved",
            }

            def parse(self):
                payload = {
                    "results": [
                        {
                            "context_id": "1|Vitamin B6|Colorectal cancer",
                            "eligibility": "EXCLUDE",
                            "exclusion_code": "S2-WRONG-OUTCOME",
                            "reason": "The report does not evaluate incident colorectal cancer.",
                            "is_mendelian_randomization": False,
                            "abstract_sufficient_for_meta": False,
                            "exposure_classification_ambiguous": False,
                            "missing_quantitative_fields": [],
                            "needs_full_text": False,
                            "extraction": None,
                            "jbi": None,
                        }
                    ]
                }
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content=json.dumps(payload))
                        )
                    ],
                    usage=SimpleNamespace(
                        input_tokens=100,
                        output_tokens=20,
                        input_tokens_details=SimpleNamespace(cached_tokens=10),
                        output_tokens_details=SimpleNamespace(reasoning_tokens=5),
                    ),
                    model=review.CLAUDE_R2_MODEL,
                    _request_id="request-1",
                )

        class RawAPI:
            def __init__(self):
                self.calls = []

            def create(self, **kwargs):
                self.calls.append(kwargs)
                return RawResponse()

        raw_api = RawAPI()
        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(with_raw_response=raw_api)
            )
        )
        candidates = {
            "articles": [
                {
                    "pmid": "1",
                    "pmcid": "",
                    "title": "A non-incidence report",
                    "abstract": "No incidence outcome.",
                    "mesh": [],
                    "candidate_contexts": [
                        {
                            "exposure": "Vitamin B6",
                            "cancer": "Colorectal cancer",
                        }
                    ],
                }
            ]
        }
        first = {"input_digest": "first", "pass": 1}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            review.save_json(output / "r1_pass_candidates.json", candidates)
            review.save_json(output / "r1_pass_packet.json", first)
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                packet = review.run_r2(
                    output, batch_size=1, workers=1, max_units=1, client=client
                )
                cost = (root / "ClaudeGeminiCost.txt").read_text(encoding="utf-8")
            receipts = json.loads(
                (output / "gateway_receipts.json").read_text(encoding="utf-8")
            )
        self.assertEqual(packet["status"], "complete")
        self.assertEqual(receipts["receipt_count"], 1)
        self.assertEqual(
            receipts["receipts"][0]["dispatch_work_unit_key"],
            review._work_unit_key(
                "claude_r2", ["1|Vitamin B6|Colorectal cancer"]
            ),
        )
        self.assertNotIn(
            "authorization", receipts["receipts"][0]["safe_gateway_headers"]
        )
        vitamin_b6 = next(
            row for row in cost.splitlines() if row.startswith("Vitamin B6\t")
        )
        self.assertIn("claude_r2_input_tokens=100", vitamin_b6)
        self.assertIn("claude_r2_cost_usd=0.2500000000", vitamin_b6)
        self.assertEqual(len(raw_api.calls), 1)
        self.assertNotIn("response_format", raw_api.calls[0])
        self.assertNotIn("text", raw_api.calls[0])

    def test_cost_missing_or_invalid_is_na_never_estimated(self):
        for raw in ("NaN", "Infinity", "-0.01", "not-a-number"):
            value, status = review._validated_gateway_cost(
                {"x-litellm-response-cost": raw}
            )
            self.assertIsNone(value)
            self.assertTrue(status.startswith("unavailable_"))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            review.save_json(
                output / "gateway_receipts.json",
                {
                    "receipts": [
                        {
                            "stage": "claude_r2",
                            "exposure_weights": {"Vitamin B6": 1},
                            "usage": {"input_tokens": 12, "output_tokens": 3},
                            "response_cost_usd": None,
                        }
                    ]
                },
            )
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                review._write_cost_files(output)
            row = next(
                line
                for line in (root / "ClaudeGeminiCost.txt").read_text(
                    encoding="utf-8"
                ).splitlines()
                if line.startswith("Vitamin B6\t")
            )
        self.assertIn("claude_r2_cost_usd=NA", row)
        self.assertIn("claude_r2_cost_unavailable_calls=1", row)

    def test_gateway_exception_is_retained_as_unknown_billing(self):
        class FailingRawAPI:
            def create(self, **_kwargs):
                raise TimeoutError("provider response timed out")

        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(with_raw_response=FailingRawAPI())
            )
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                with self.assertRaises(review.OperationalProblem):
                    review._call_gateway_json(
                        client,
                        output_dir=output,
                        stage="gemini_r3",
                        model=review.GEMINI_R3_MODEL,
                        system="system",
                        prompt="prompt",
                        context_ids=["1|Vitamin B6|Colorectal cancer"],
                        exposure_weights={"Vitamin B6": 1},
                        validator=lambda _payload: [],
                        source_sha256="a" * 64,
                    )
            unknown = review.load_json(
                output / "unknown_billing_receipts.json", {}
            )
            row = next(
                line
                for line in (root / "ClaudeGeminiCost.txt").read_text().splitlines()
                if line.startswith("Vitamin B6\t")
            )
            billing_status = review._problem_billing_status(
                output,
                review._work_unit_key(
                    "gemini_r3", ["1|Vitamin B6|Colorectal cancer"]
                ),
            )
        self.assertEqual(unknown["receipt_count"], 1)
        self.assertEqual(
            unknown["receipts"][0]["billing_status"],
            "unknown_after_gateway_exception",
        )
        self.assertEqual(
            billing_status,
            "unknown_after_gateway_exception",
        )
        self.assertIn("gemini_r3_calls=1", row)
        self.assertIn("gemini_r3_cost_usd=NA", row)

    def test_invalid_model_response_receipt_and_cost_are_retained(self):
        class RawResponse:
            def __init__(self, content, cost, request_id):
                self.headers = {
                    "x-request-id": request_id,
                    "x-litellm-response-cost": cost,
                }
                self.content = content
                self.request_id = request_id

            def parse(self):
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))],
                    usage=SimpleNamespace(input_tokens=10, output_tokens=2),
                    model=review.CLAUDE_R2_MODEL,
                    _request_id=self.request_id,
                )

        class RawAPI:
            def __init__(self):
                self.calls = 0

            def create(self, **_kwargs):
                self.calls += 1
                if self.calls == 1:
                    return RawResponse("{}", "0.10", "invalid-response")
                return RawResponse('{"accepted":true}', "0.20", "valid-response")

        raw_api = RawAPI()
        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(with_raw_response=raw_api)
            )
        )

        def validator(payload):
            if payload != {"accepted": True}:
                raise ValueError("not accepted")
            return [{"context_id": "1|Vitamin B6|Colorectal cancer"}]

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            output.mkdir()
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                results = review._call_gateway_json(
                    client,
                    output_dir=output,
                    stage="claude_r2",
                    model=review.CLAUDE_R2_MODEL,
                    system="system",
                    prompt="prompt",
                    context_ids=["1|Vitamin B6|Colorectal cancer"],
                    exposure_weights={"Vitamin B6": 1},
                    validator=validator,
                )
                costs = review.load_json(output / "cost_accounting.json", {})
            receipts = review.load_json(output / "gateway_receipts.json", {})[
                "receipts"
            ]
            cache_acceptance = [
                review.load_json(path, {}).get("scientific_result_accepted")
                for path in sorted(
                    (output / "model_response_cache" / "claude_r2").glob(
                        "*.json"
                    )
                )
            ]
            cache_audit = review.audit_model_cache_acceptance(output)
        self.assertEqual(results[0]["context_id"], "1|Vitamin B6|Colorectal cancer")
        self.assertEqual(len(receipts), 2)
        self.assertEqual(
            [receipt["scientific_result_accepted"] for receipt in receipts],
            [False, True],
        )
        self.assertEqual(cache_acceptance, [False, True])
        self.assertTrue(cache_audit["consistent"])
        row = next(item for item in costs["rows"] if item["exposure"] == "Vitamin B6")
        self.assertEqual(row["claude_r2_calls"], 2)
        self.assertEqual(row["claude_r2_cost_usd"], "0.3000000000")
        self.assertEqual(costs["invalid_or_unaccepted_receipts_retained_for_cost"], 1)

    def test_dispatch_is_bounded_and_keyboard_interrupt_is_not_swallowed(self):
        active_counts = []
        completed = []

        def process(unit):
            self.assertTrue(active_counts and active_counts[-1] > 0)
            return str(unit), [{"context_id": str(unit)}]

        review._run_units(
            list(range(7)),
            process,
            lambda key, _results: completed.append(key),
            lambda _unit, error: self.fail(f"unexpected error: {error}"),
            workers=2,
            on_active=lambda values: active_counts.append(len(values)),
        )
        self.assertEqual(sorted(completed), [str(value) for value in range(7)])
        self.assertLessEqual(max(active_counts), 2)
        with self.assertRaises(KeyboardInterrupt):
            review._run_units(
                [1],
                lambda _unit: (_ for _ in ()).throw(KeyboardInterrupt()),
                lambda _key, _results: None,
                lambda _unit, _error: self.fail("interrupt was swallowed"),
                workers=1,
            )

    def test_exact_budget_rejection_stops_single_worker_replacements(self):
        attempted = []
        errors = []
        budget_error = review.InfrastructureBudgetExhausted(
            "claude_r2 gateway budget exhausted before model execution: "
            "Error code: 429 - {'error': {'message': 'Budget has been exceeded! "
            "Current cost: 1000.3, Max budget: 1000.0', "
            "'type': 'budget_exceeded', 'code': '429'}}"
        )

        def process(unit):
            attempted.append(unit)
            raise budget_error

        stopped = review._run_units(
            [1, 2, 3],
            process,
            lambda _key, _results: self.fail("unexpected success"),
            lambda unit, error: errors.append((unit, error)),
            workers=1,
        )
        self.assertTrue(stopped)
        self.assertEqual(attempted, [1])
        self.assertEqual([unit for unit, _error in errors], [1])

    def test_problem_resolution_uses_context_coverage_not_batch_key(self):
        contexts = [
            "1|Vitamin B6|Colorectal cancer",
            "2|Vitamin B6|Colorectal cancer",
        ]
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review._record_problem(
                output,
                stage="claude_r2",
                model=review.CLAUDE_R2_MODEL,
                work_unit_key="old-batch",
                context_ids=contexts,
                error="timeout",
            )
            review._resolve_problems_by_completed_contexts(
                output, stage="claude_r2", completed_context_ids=contexts
            )
            ledger = json.loads(
                (output / "screening_problem_ledger.json").read_text(
                    encoding="utf-8"
                )
            )
        self.assertEqual(ledger["unresolved_count"], 0)
        self.assertEqual(ledger["events"][-1]["event"], "resolved")

    def test_no_pmcid_gate_is_decision_free_deferral(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            review.save_json(output / "r1_pass_packet.json", {"input_digest": "r1", "pass": 1})
            review.save_json(
                output / "claude_r2_results.json",
                {
                    "status": "complete",
                    "expected_contexts": 1,
                    "completed_contexts": 1,
                    "source_first_input_digest": "r1",
                    "results": [
                        {
                            "context_id": "1|Vitamin B6|Colorectal cancer",
                            "pmid": "1",
                            "pmcid": "",
                            "exposure": "Vitamin B6",
                            "cancer": "Colorectal cancer",
                            "eligibility": "INCLUDE",
                            "extraction": complete_extraction(),
                            "jbi": {"grade": "Fair"},
                            "needs_full_text": True,
                            "full_text_eligible": False,
                            "parallel_r3_gate_reasons": [
                                "JBI remains Fair after Claude R2"
                            ],
                            "wald_completed_before_parallel_r3_gate": True,
                        }
                    ],
                },
            )
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                state = review.write_outputs_and_state(output, stopped_reason="test")
            deferrals = json.loads(
                (output / "r3_source_deferrals.json").read_text(encoding="utf-8")
            )
        self.assertEqual(
            state["status"], "complete_with_decision_free_source_deferrals"
        )
        self.assertEqual(deferrals["decision_free_no_pmcid_count"], 1)
        self.assertEqual(
            deferrals["deferrals"][0]["disposition"],
            "decision_free_deferred_no_pmcid",
        )

    def test_final_state_requires_exact_gated_ids_and_matching_lineage(self):
        context_id = "1|Vitamin B6|Colorectal cancer"
        r2_row = {
            "context_id": context_id,
            "pmid": "1",
            "pmcid": "PMC1",
            "exposure": "Vitamin B6",
            "cancer": "Colorectal cancer",
            "eligibility": "INCLUDE",
            "extraction": complete_extraction(),
            "jbi": {"grade": "Fair"},
            "needs_full_text": True,
            "full_text_eligible": True,
            "parallel_r3_gate_reasons": [
                "JBI remains Fair after Claude R2"
            ],
            "wald_completed_before_parallel_r3_gate": True,
        }
        r2 = {
            "status": "complete",
            "source_first_input_digest": "r1",
            "expected_contexts": 1,
            "completed_contexts": 1,
            "results": [r2_row],
        }
        lineage = review._r3_lineage(
            r2, review._canonical_parallel_r3_routes([r2_row])
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            review.save_json(
                output / "r1_pass_packet.json", {"input_digest": "r1", "pass": 1}
            )
            review.save_json(output / "claude_r2_results.json", r2)
            review.save_json(
                output / "gemini_r3_results.json",
                {
                    **lineage,
                    "results": [
                        {
                            "context_id": "2|Vitamin B6|Colorectal cancer",
                            "full_text_status": "ELIGIBLE_NOT_POOLABLE",
                        }
                    ],
                },
            )
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                state = review.write_outputs_and_state(output, stopped_reason="test")
        self.assertEqual(state["status"], "in_progress")
        self.assertEqual(state["gemini_r3_completed_contexts"], 1)

    def test_interrupted_active_is_unknown_billing_and_idempotent(self):
        context_id = "1|Vitamin B6|Colorectal cancer"
        work_key = review._work_unit_key("claude_r2", [context_id])
        expected = {context_id: {"exposure": "Vitamin B6"}}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            review._write_active_dispatch(
                output,
                stage="claude_r2",
                model=review.CLAUDE_R2_MODEL,
                units=[
                    {
                        "work_unit_key": work_key,
                        "context_ids": [context_id],
                        "pmids": ["1"],
                    }
                ],
            )
            active_packet = review.load_json(output / "active_dispatch.json", {})
            active_packet["process_id"] = 999999999
            review.save_json(output / "active_dispatch.json", active_packet)
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                recovered = review.recover_interrupted_active_dispatch(
                    output,
                    stage="claude_r2",
                    model=review.CLAUDE_R2_MODEL,
                    expected=expected,
                    completed_context_ids=[],
                )
                repeated = review.recover_interrupted_active_dispatch(
                    output,
                    stage="claude_r2",
                    model=review.CLAUDE_R2_MODEL,
                    expected=expected,
                    completed_context_ids=[],
                )
            unknown = json.loads(
                (output / "unknown_billing_receipts.json").read_text(encoding="utf-8")
            )
            ledger = json.loads(
                (output / "screening_problem_ledger.json").read_text(encoding="utf-8")
            )
            active = json.loads(
                (output / "active_dispatch.json").read_text(encoding="utf-8")
            )
            row = next(
                line
                for line in (root / "ClaudeGeminiCost.txt").read_text(
                    encoding="utf-8"
                ).splitlines()
                if line.startswith("Vitamin B6\t")
            )
        self.assertEqual((recovered, repeated), (1, 0))
        self.assertEqual(unknown["receipt_count"], 1)
        self.assertEqual(ledger["unresolved_count"], 1)
        self.assertEqual(
            ledger["unresolved"][0]["failure_type"],
            "process_interrupted_unknown_billing",
        )
        self.assertEqual(
            ledger["unresolved"][0]["billing_status"],
            "unknown_after_process_interruption",
        )
        self.assertEqual(active["active_count"], 0)
        self.assertIn("claude_r2_calls=1", row)
        self.assertIn("claude_r2_input_tokens=0", row)
        self.assertIn("claude_r2_cost_usd=NA", row)

    def test_live_active_dispatch_is_not_migrated(self):
        context_id = "1|Vitamin B6|Colorectal cancer"
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review._write_active_dispatch(
                output,
                stage="claude_r2",
                model=review.CLAUDE_R2_MODEL,
                units=[
                    {
                        "work_unit_key": review._work_unit_key(
                            "claude_r2", [context_id]
                        ),
                        "context_ids": [context_id],
                    }
                ],
            )
            recovered = review.recover_interrupted_active_dispatch(
                output,
                stage="gemini_r3",
                model=review.GEMINI_R3_MODEL,
                expected={},
                completed_context_ids=[],
            )
            active = review.load_json(output / "active_dispatch.json", {})
        self.assertEqual(recovered, 0)
        self.assertEqual(active["active_count"], 1)
        self.assertFalse((output / "unknown_billing_receipts.json").exists())

    def test_durable_gateway_receipt_prevents_unknown_billing_record(self):
        context_id = "1|Vitamin B6|Colorectal cancer"
        work_key = review._work_unit_key("gemini_r3", [context_id])
        source_key = review._work_unit_key(
            "gemini_r3", [context_id], "a" * 64
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            review.save_json(
                output / "gateway_receipts.json",
                {
                    "receipts": [
                        {
                            "receipt_id": "known",
                            "work_unit_key": source_key,
                            "dispatch_work_unit_key": work_key,
                            "stage": "gemini_r3",
                            "exposure_weights": {"Vitamin B6": 1},
                            "usage": {},
                            "response_cost_usd": "0",
                        }
                    ]
                },
            )
            review._write_active_dispatch(
                output,
                stage="gemini_r3",
                model=review.GEMINI_R3_MODEL,
                units=[{"work_unit_key": work_key, "context_ids": [context_id]}],
            )
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                recovered = review.recover_interrupted_active_dispatch(
                    output,
                    stage="gemini_r3",
                    model=review.GEMINI_R3_MODEL,
                    expected={context_id: {"exposure": "Vitamin B6"}},
                    completed_context_ids=[],
                )
        self.assertEqual(recovered, 0)
        self.assertFalse((output / "unknown_billing_receipts.json").exists())

    def test_budget_exhaustion_is_not_generic_429_or_unknown_billing(self):
        budget_error = RuntimeError(
            "Error code: 429 - {'error': {'message': 'Budget has been exceeded! "
            "Key=account (sk-...AbCd) Current cost: 1000.3, Max budget: 1000.0', "
            "'type': 'budget_exceeded', 'code': '429'}}"
        )

        class FailingRawAPI:
            def create(self, **_kwargs):
                raise budget_error

        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(with_raw_response=FailingRawAPI())
            )
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            with self.assertRaises(review.InfrastructureBudgetExhausted):
                review._call_gateway_json(
                    client,
                    output_dir=output,
                    stage="claude_r2",
                    model=review.CLAUDE_R2_MODEL,
                    system="system",
                    prompt="prompt",
                    context_ids=["1|Vitamin B6|Colorectal cancer"],
                    exposure_weights={"Vitamin B6": 1},
                    validator=lambda _payload: [],
                )
            self.assertFalse((output / "unknown_billing_receipts.json").exists())
        self.assertTrue(review._is_gateway_budget_exhausted(budget_error))
        self.assertFalse(
            review._is_gateway_budget_exhausted(
                "Error code: 429 - too many requests; retry later"
            )
        )
        self.assertNotIn("AbCd", review.safe_error(budget_error))

    def test_budget_failure_migration_is_exact_and_receipt_free(self):
        exact = (
            "claude_r2 gateway call failed: Error code: 429 - {'error': "
            "{'message': 'Budget has been exceeded! Key=account (sk-...AbCd) "
            "Current cost: 1000.3, Max budget: 1000.0', "
            "'type': 'budget_exceeded', 'code': '429'}}"
        )
        generic = "claude_r2 gateway call failed: Error code: 429 - rate limited"
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            rows = [
                {
                    "work_unit_key": "budget",
                    "context_ids": ["1|Vitamin B6|Colorectal cancer"],
                    "error": exact,
                    "failure_type": "model_or_validation_failure",
                },
                {
                    "work_unit_key": "rate",
                    "context_ids": ["2|Vitamin B6|Colorectal cancer"],
                    "error": generic,
                    "failure_type": "model_or_validation_failure",
                },
            ]
            review.save_json(
                output / "screening_problem_ledger.json",
                {
                    "schema_version": 1,
                    "unresolved_count": 2,
                    "unresolved": rows,
                    "events": [
                        {"event": "unresolved", **dict(row)} for row in rows
                    ],
                },
            )
            result = review.migrate_budget_exhaustion_deferrals(output)
            ledger = review.load_json(output / "screening_problem_ledger.json", {})
        migrated = {row["work_unit_key"]: row for row in ledger["unresolved"]}
        self.assertEqual(result["migrated_unresolved_units"], 1)
        self.assertEqual(
            migrated["budget"]["failure_type"],
            "infrastructure_budget_exhausted",
        )
        self.assertEqual(
            migrated["budget"]["disposition"],
            "restartable_infrastructure_deferral_not_scientific_exclusion",
        )
        self.assertNotIn("AbCd", migrated["budget"]["error"])
        self.assertEqual(
            migrated["rate"]["failure_type"], "model_or_validation_failure"
        )

    def test_budget_failure_migration_is_idempotent_after_later_retry(self):
        exact = (
            "claude_r2 gateway call failed: Error code: 429 - {'error': "
            "{'message': 'Budget has been exceeded! Current cost: 1000.3, "
            "Max budget: 1000.0', 'type': 'budget_exceeded', 'code': '429'}}"
        )
        row = {
            "work_unit_key": "budget-then-retried",
            "context_ids": ["1|Vitamin B6|Colorectal cancer"],
            "error": exact,
            "failure_type": "model_or_validation_failure",
        }
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review.save_json(
                output / "screening_problem_ledger.json",
                {
                    "schema_version": 1,
                    "unresolved_count": 1,
                    "unresolved": [dict(row)],
                    "events": [{"event": "unresolved", **dict(row)}],
                },
            )
            review.migrate_budget_exhaustion_deferrals(output)
            review.save_json(
                output / "gateway_receipts.json",
                {
                    "schema_version": 1,
                    "receipt_count": 1,
                    "receipts": [
                        {
                            "work_unit_key": "budget-then-retried",
                            "dispatch_work_unit_key": "budget-then-retried",
                            "validation_status": "valid",
                            "scientific_result_accepted": True,
                        }
                    ],
                },
            )

            result = review.migrate_budget_exhaustion_deferrals(output)
            ledger = review.load_json(output / "screening_problem_ledger.json", {})

        self.assertEqual(result["migrated_unresolved_units"], 1)
        self.assertEqual(
            ledger["unresolved"][0]["billing_status"],
            "not_billed_rejected_pre_response_budget_exhausted_no_gateway_receipt",
        )

    def test_unclassified_budget_failure_with_artifact_still_fails_closed(self):
        exact = (
            "claude_r2 gateway call failed: Error code: 429 - {'error': "
            "{'message': 'Budget has been exceeded! Current cost: 1000.3, "
            "Max budget: 1000.0', 'type': 'budget_exceeded', 'code': '429'}}"
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review.save_json(
                output / "screening_problem_ledger.json",
                {
                    "schema_version": 1,
                    "unresolved_count": 1,
                    "unresolved": [
                        {
                            "work_unit_key": "ambiguous-budget",
                            "context_ids": ["1|Vitamin B6|Colorectal cancer"],
                            "error": exact,
                            "failure_type": "model_or_validation_failure",
                        }
                    ],
                    "events": [],
                },
            )
            review.save_json(
                output / "gateway_receipts.json",
                {
                    "schema_version": 1,
                    "receipt_count": 1,
                    "receipts": [{"work_unit_key": "ambiguous-budget"}],
                },
            )
            with self.assertRaisesRegex(
                RuntimeError, "durable gateway artifact"
            ):
                review.migrate_budget_exhaustion_deferrals(output)

    def test_source_verification_failure_is_decision_free_and_migratable(self):
        error = (
            "No verified official full text for PMC123/123: "
            "jats=identity mismatch | html=identity mismatch | pdf=identity mismatch"
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            direct = review._problem_classification(
                output,
                "source-unit",
                review.SourceVerificationProblem(error),
            )
            row = {
                "work_unit_key": "source-unit",
                "stage": "gemini_r3",
                "context_ids": ["123|Vitamin B6|Colorectal cancer"],
                "error": error,
                "failure_type": "model_or_validation_failure",
                "billing_status": "no_gateway_receipt_source_or_predispatch_failure",
                "disposition": "unresolved_operational_problem_not_exclusion",
            }
            review.save_json(
                output / "screening_problem_ledger.json",
                {
                    "schema_version": 2,
                    "unresolved_count": 1,
                    "unresolved": [dict(row)],
                    "events": [{"event": "unresolved", **dict(row)}],
                },
            )
            migrated = review.migrate_source_verification_failures(output)
            ledger = review.load_json(output / "screening_problem_ledger.json", {})

        self.assertEqual(direct["failure_type"], "source_verification_failure")
        self.assertEqual(
            direct["disposition"], "decision_free_source_deferral_not_exclusion"
        )
        self.assertEqual(migrated["migrated_unresolved_units"], 1)
        self.assertEqual(migrated["migrated_historical_events"], 1)
        self.assertEqual(
            ledger["unresolved"][0]["failure_type"],
            "source_verification_failure",
        )


if __name__ == "__main__":
    unittest.main()
