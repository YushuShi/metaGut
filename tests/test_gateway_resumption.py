import io
import hashlib
import json
import os
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from tempfile import TemporaryDirectory

from scripts import monthly_evidence_update as monthly
from scripts.screening_usage import empty_usage


class GatewayProfileTests(unittest.TestCase):
    def test_stage_profiles_disable_sdk_retries_and_set_explicit_timeouts(self):
        expected = {
            "first": (90.0, 4096, "gpt-5.6-luna"),
            "second": (120.0, 8192, "gpt-5.6-sol"),
            "full_text": (180.0, 8192, "gpt-5.6-luna"),
        }
        environment = {
            "CORNELL_API_KEY": "test-only-key",
            "CORNELL_API_BASE_URL": "https://gateway.invalid/",
        }
        with patch.object(monthly, "load_runtime_environment"), patch.dict(
            os.environ, environment, clear=True
        ):
            for stage, (read_timeout, token_cap, expected_model) in expected.items():
                with self.subTest(stage=stage):
                    client, model = monthly.configure_cornell(stage)
                    try:
                        self.assertEqual(client.max_retries, 0)
                        self.assertEqual(client.timeout.connect, 10.0)
                        self.assertEqual(client.timeout.read, read_timeout)
                        self.assertEqual(client.timeout.write, 30.0)
                        self.assertEqual(client.timeout.pool, 10.0)
                        self.assertEqual(model, expected_model)
                        self.assertEqual(
                            monthly.screening_gateway_profile(stage)[
                                "max_completion_tokens"
                            ],
                            token_cap,
                        )
                    finally:
                        client.close()

    def test_json_call_retries_exactly_once_caps_output_and_logs_elapsed(self):
        calls = []

        def create(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise TimeoutError("simulated timeout")
            response = SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='{"results":[]}')
                    )
                ],
                usage=None,
            )
            return SimpleNamespace(parse=lambda: response, headers={})

        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    with_raw_response=SimpleNamespace(create=create)
                )
            )
        )
        output = io.StringIO()
        with patch.object(monthly.time, "sleep"), redirect_stdout(output):
            result = monthly.cornell_json_call(
                client,
                "gpt-5.6-luna",
                "system",
                "prompt",
                empty_usage("gpt-5.6-luna"),
                exposure="Tomato",
                stage="first",
            )

        self.assertEqual(result, {"results": []})
        self.assertEqual(len(calls), 2)
        self.assertEqual(
            [call["max_completion_tokens"] for call in calls], [4096, 4096]
        )
        log = output.getvalue()
        self.assertEqual(log.count("Gateway first start"), 2)
        self.assertIn("Gateway first error", log)
        self.assertIn("Gateway first complete", log)
        self.assertIn("elapsed=", log)

    def test_sol_second_screen_uses_responses_strict_structured_outputs(self):
        calls = []

        def create(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                output_text='{"results":[]}',
                usage=SimpleNamespace(
                    input_tokens=101,
                    output_tokens=17,
                    input_tokens_details=SimpleNamespace(cached_tokens=11),
                    output_tokens_details=SimpleNamespace(reasoning_tokens=3),
                ),
            )

        client = SimpleNamespace(
            responses=SimpleNamespace(create=create),
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    with_raw_response=SimpleNamespace(
                        create=lambda **_kwargs: self.fail(
                            "Sol R2 must not use Chat Completions"
                        )
                    )
                )
            ),
        )
        usage = empty_usage("gpt-5.6-sol")
        result = monthly.cornell_json_call(
            client,
            "gpt-5.6-sol",
            "system",
            "prompt",
            usage,
            exposure="Vitamin B2",
            stage="second",
        )

        self.assertEqual(result, {"results": []})
        self.assertEqual(len(calls), 1)
        request = calls[0]
        self.assertEqual(request["model"], "gpt-5.6-sol")
        self.assertEqual(request["instructions"], "system")
        self.assertFalse(request["store"])
        self.assertEqual(request["text"]["format"]["type"], "json_schema")
        self.assertTrue(request["text"]["format"]["strict"])
        self.assertFalse(
            request["text"]["format"]["schema"]["additionalProperties"]
        )
        self.assertIn("OUTPUT CONTRACT", request["input"])
        self.assertEqual(usage["calls"], 1)
        self.assertEqual(usage["input_tokens"], 101)
        self.assertEqual(usage["cached_input_tokens"], 11)
        self.assertEqual(usage["output_tokens"], 17)
        self.assertEqual(usage["reasoning_tokens"], 3)

    def test_second_screen_lineage_names_responses_and_schema(self):
        inputs = {
            "candidates_sha256": "a" * 64,
            "first_screen_sha256": "b" * 64,
        }
        legacy_payload = {
            "stage": "second",
            "model": "gpt-5.6-sol",
            "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
            "inputs": inputs,
        }
        legacy_digest = hashlib.sha256(
            json.dumps(
                legacy_payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        current_digest = monthly.stage_input_digest(
            "second", "gpt-5.6-sol", inputs
        )
        self.assertNotEqual(current_digest, legacy_digest)

        usage = empty_usage("gpt-5.6-sol")
        packet = {
            "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
            "model": "gpt-5.6-sol",
            "usage": usage,
        }
        self.assertFalse(monthly.screen_packet_is_reusable(packet, "second"))
        packet.update(
            {
                "stage_protocol_version": (
                    monthly.SECOND_SCREEN_STAGE_PROTOCOL_VERSION
                ),
                "api_style": monthly.SECOND_SCREEN_API_STYLE,
                "structured_output_version": (
                    monthly.SECOND_SCREEN_STRUCTURED_OUTPUT_VERSION
                ),
                "response_schema_digest": (
                    monthly.second_screen_response_schema_digest()
                ),
            }
        )
        self.assertTrue(monthly.screen_packet_is_reusable(packet, "second"))

    def test_force_archives_stale_r2_without_touching_r1(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            first = output / "first_screen.json"
            first.write_text('{"r1":"preserve exactly"}', encoding="utf-8")
            old_progress = output / "second_screen_progress.json"
            old_errors = output / "second_screen_errors.json"
            old_progress.write_text(
                json.dumps(
                    {
                        "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
                        "model": "gpt-5.6-sol",
                        "input_digest": "legacy-chat-digest",
                        "usage": empty_usage("gpt-5.6-sol"),
                    }
                ),
                encoding="utf-8",
            )
            old_errors.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
                        "stage": "second",
                        "failures": [{"status": "unresolved"}],
                    }
                ),
                encoding="utf-8",
            )
            first_bytes = first.read_bytes()
            progress_bytes = old_progress.read_bytes()
            errors_bytes = old_errors.read_bytes()

            with self.assertRaisesRegex(RuntimeError, "cannot be resumed"):
                monthly.archive_stale_second_screen_generation(
                    output,
                    current_input_digest="responses-digest",
                    force=False,
                )
            self.assertEqual(first.read_bytes(), first_bytes)
            self.assertEqual(old_progress.read_bytes(), progress_bytes)
            self.assertEqual(old_errors.read_bytes(), errors_bytes)

            migration = monthly.archive_stale_second_screen_generation(
                output,
                current_input_digest="responses-digest",
                force=True,
            )
            self.assertIsNotNone(migration)
            self.assertEqual(first.read_bytes(), first_bytes)
            self.assertFalse(old_progress.exists())
            self.assertFalse(old_errors.exists())
            archive_dir = next(
                (output / "superseded_second_screen_generations").iterdir()
            )
            self.assertEqual(
                (archive_dir / old_progress.name).read_bytes(), progress_bytes
            )
            self.assertEqual(
                (archive_dir / old_errors.name).read_bytes(), errors_bytes
            )
            manifest = json.loads(
                (archive_dir / "migration_manifest.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertTrue(manifest["r1_preserved"])
            self.assertEqual(
                manifest["new_lineage"]["api_style"], "responses"
            )

    def test_prepare_second_screen_migration_is_offline_and_preserves_r1(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            candidates = output / "candidates.json"
            first = output / "first_screen.json"
            candidates.write_text('{"articles":[]}', encoding="utf-8")
            candidates_sha = monthly.artifact_sha256(candidates)
            monthly.save_json(
                first,
                {
                    "input_digest": "first-input",
                    "source_candidates_sha256": candidates_sha,
                },
            )
            first_bytes = first.read_bytes()
            migration = {"files": [{"active_name": "second_screen_progress.json"}]}

            def digest(stage, _model, _inputs):
                return "first-input" if stage == "first" else "second-input"

            with patch.object(
                monthly, "stage_input_digest", side_effect=digest
            ), patch.object(
                monthly, "validate_first_screen_packet"
            ), patch.object(
                monthly,
                "archive_stale_second_screen_generation",
                return_value=migration,
            ) as archive, patch.object(
                monthly, "load_runtime_environment"
            ) as load_environment, patch.object(
                monthly, "configure_cornell"
            ) as configure:
                packet = monthly.prepare_second_screen_responses_migration(output)

            load_environment.assert_not_called()
            configure.assert_not_called()
            archive.assert_called_once_with(
                output,
                current_input_digest="second-input",
                force=True,
            )
            self.assertEqual(first.read_bytes(), first_bytes)
            self.assertEqual(packet["network_calls"], 0)
            self.assertFalse(packet["credentials_loaded"])
            self.assertTrue(packet["legacy_generation_archived"])

    def test_bounded_executor_does_not_start_queued_jobs_after_failure(self):
        started = []

        def worker(job):
            started.append(job)
            raise RuntimeError("stop")

        with self.assertRaisesRegex(RuntimeError, "stop"):
            list(
                monthly.bounded_thread_results(
                    range(20), worker, max_workers=1
                )
            )
        self.assertEqual(started, [0])

    def test_bounded_executor_checkpoints_inflight_success_before_failure(self):
        both_running = threading.Barrier(2)
        started = []

        def worker(job):
            started.append(job)
            both_running.wait(timeout=1)
            if job == 1:
                raise RuntimeError("first failed")
            if job == 2:
                # Keep this call in flight long enough for the executor to
                # observe job 1's failure and enter its drain path.
                time.sleep(0.05)
                return 20
            return job * 10

        yielded = []
        with self.assertRaisesRegex(RuntimeError, "first failed"):
            for item in monthly.bounded_thread_results(
                [1, 2, 3], worker, max_workers=2
            ):
                yielded.append(item)

        self.assertEqual(yielded, [(2, 20)])
        self.assertCountEqual(started, [1, 2])

    def test_deferred_screening_finishes_other_jobs_before_retrying_failure(self):
        attempts = {}
        execution_order = []
        failures = []

        def worker(job):
            execution_order.append(job)
            attempts[job] = attempts.get(job, 0) + 1
            if job == 2 and attempts[job] == 1:
                raise RuntimeError("temporary article failure")
            return job * 10

        results = list(
            monthly.deferred_screening_results(
                [1, 2, 3],
                worker,
                max_workers=1,
                label="Test screen",
                on_failure=lambda job, error, deferred_pass: failures.append(
                    (job, str(error), deferred_pass)
                ),
                max_deferred_passes=1,
                retry_delay_seconds=0,
            )
        )

        self.assertEqual(execution_order, [1, 2, 3, 2])
        self.assertEqual(results, [(1, 10), (3, 30), (2, 20)])
        self.assertEqual(failures, [(2, "temporary article failure", 0)])

    def test_deferred_screening_records_all_failures_before_bounded_exit(self):
        execution_order = []
        failures = []

        def worker(job):
            execution_order.append(job)
            raise RuntimeError(f"failed {job}")

        with self.assertRaisesRegex(
            monthly.DeferredScreeningError,
            "3 unresolved batch",
        ):
            list(
                monthly.deferred_screening_results(
                    [1, 2, 3],
                    worker,
                    max_workers=1,
                    label="Test screen",
                    on_failure=lambda job, error, deferred_pass: failures.append(
                        (job, str(error), deferred_pass)
                    ),
                    max_deferred_passes=1,
                    retry_delay_seconds=0,
                )
            )

        self.assertEqual(execution_order, [1, 2, 3, 1, 2, 3])
        self.assertEqual(
            failures,
            [
                (1, "failed 1", 0),
                (2, "failed 2", 0),
                (3, "failed 3", 0),
                (1, "failed 1", 1),
                (2, "failed 2", 1),
                (3, "failed 3", 1),
            ],
        )

    def test_failure_audit_records_location_and_marks_recovery(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "first_screen_errors.json"
            cid_one = "101|Tomato|Stomach cancer"
            cid_two = "102|Tomato|Stomach cancer"
            job = (
                7,
                "Tomato",
                [
                    (
                        {"pmid": "101", "pmcid": "PMC101"},
                        [{"exposure": "Tomato", "cancer": "Stomach cancer"}],
                    ),
                    (
                        {"pmid": "102", "pmcid": "PMC102"},
                        [{"exposure": "Tomato", "cancer": "Stomach cancer"}],
                    ),
                ],
            )
            error = monthly.ScreeningBatchError("omitted one context", [cid_two])

            packet = monthly.record_screening_failure(
                path, "first", job, error, 0
            )
            failure = packet["failures"][0]
            self.assertEqual(packet["unresolved_count"], 1)
            self.assertEqual(failure["batch_number_this_run"], 7)
            self.assertEqual(failure["exposure"], "Tomato")
            self.assertEqual(failure["pmids"], ["101", "102"])
            self.assertEqual(failure["context_ids"], [cid_one, cid_two])
            self.assertEqual(failure["failed_context_ids"], [cid_two])

            packet = monthly.resolve_screening_failures(
                path,
                "first",
                {cid_one: {"decision": "PASS"}, cid_two: {"decision": "FAIL"}},
            )
            self.assertEqual(packet["unresolved_count"], 0)
            self.assertEqual(packet["failures"][0]["status"], "resolved")


class DiscoveryResumeTests(unittest.TestCase):
    def test_discovery_resumes_by_exposure_scope_key(self):
        with TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            real_bounded = monthly.bounded_thread_results

            def interrupt_after_first(jobs, worker, *, max_workers):
                first_job = list(jobs)[0]
                yield first_job, worker(first_job)
                raise RuntimeError("simulated interruption")

            def fetched_records(pmids):
                records = {
                    pmid: {
                        "pmid": pmid,
                        "published_date": "2026-01-15",
                        "journal_publication_date": "2026-01-15",
                        "electronic_publication_date": "Unknown",
                    }
                    for pmid in pmids
                }
                return records, 1

            def search_result(query, *_args):
                pmid = "101" if "stomach-query" in query else "102"
                periods = [
                    {
                        "period_label": "2026-2026",
                        "period_start": "2026-01-01",
                        "period_end": "2026-01-31",
                        "reported_count": 1,
                        "retrieved_count": 1,
                        "esearch_requests": 1,
                        "recursive_split_required": False,
                    }
                ]
                return (
                    [pmid],
                    1,
                    {
                        "search_periods": periods,
                        "total_period_reported_matches": 1,
                        "total_period_retrieved_matches": 1,
                        "unique_pmid_count": 1,
                        "cross_period_duplicate_occurrences": 0,
                        "cross_period_duplicate_pmids": [],
                        "cross_period_duplicate_counts": {},
                    },
                )

            common_patches = (
                patch.object(monthly, "CANCER_QUERIES", {
                    "Stomach cancer": "stomach-query",
                    "Pancreatic cancer": "pancreas-query",
                }),
                patch.object(monthly, "write_protocol_artifacts", return_value={}),
                patch.object(monthly, "exposure_terms", return_value={"Tomato": ["tomato"]}),
                patch.object(monthly, "exposure_excluded_terms", return_value={"Tomato": []}),
                patch.object(monthly, "configure_entrez", return_value="working"),
                patch.object(monthly, "saved_contexts", return_value=set()),
                patch.object(monthly, "write_run_cost_report"),
            )
            with common_patches[0], common_patches[1], common_patches[2], common_patches[3], common_patches[4], common_patches[5], common_patches[6], patch.object(
                monthly,
                "entrez_search",
                side_effect=search_result,
            ) as search, patch.object(
                monthly, "bounded_thread_results", side_effect=interrupt_after_first
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
                    monthly.discover("2026-01-01", "2026-01-31", output_dir)

            progress_path = output_dir / "discovery_progress.json"
            progress = json.loads(progress_path.read_text(encoding="utf-8"))
            self.assertEqual(
                list(progress["completed_queries"]), ["Tomato|Stomach cancer"]
            )
            self.assertEqual(
                progress["schema_version"],
                monthly.DISCOVERY_PROGRESS_SCHEMA_VERSION,
            )
            self.assertEqual(
                progress["completed_queries"]["Tomato|Stomach cancer"]
                ["retrieved_count"],
                1,
            )
            self.assertEqual(search.call_count, 1)

            with common_patches[0], common_patches[1], common_patches[2], common_patches[3], common_patches[4], common_patches[5], common_patches[6], patch.object(
                monthly,
                "entrez_search",
                side_effect=search_result,
            ) as resumed_search, patch.object(
                monthly, "_entrez_fetch_batch", side_effect=fetched_records
            ), patch.object(monthly, "bounded_thread_results", real_bounded):
                packet = monthly.discover(
                    "2026-01-01", "2026-01-31", output_dir
                )

            self.assertEqual(resumed_search.call_count, 1)
            self.assertEqual(packet["discovery_resumed_queries"], 1)
            self.assertEqual(packet["esearch_executed_this_run"], 1)
            self.assertEqual(packet["ncbi_requests"]["esearch"], 2)
            self.assertEqual(packet["candidate_pmids"], 2)
            self.assertFalse(progress_path.exists())
            period_artifact = json.loads(
                Path(packet["protocol_artifacts"]["pubmed_search_periods"])
                .read_text(encoding="utf-8")
            )
            self.assertEqual(
                period_artifact["esearch_protocol_version"],
                monthly.ESEARCH_PROTOCOL_VERSION,
            )
            self.assertEqual(period_artifact["period_count"], 1)
            self.assertIn("cross_period_duplicate_rule", period_artifact)
            audit = json.loads(
                Path(packet["protocol_artifacts"]["esearch_audit"])
                .read_text(encoding="utf-8")
            )
            self.assertEqual(audit["logical_exposure_scope_queries"], 2)
            self.assertEqual(audit["fixed_period_executions_expected"], 2)
            self.assertEqual(audit["actual_esearch_requests"], 2)
            self.assertEqual(
                audit["match_totals"],
                {
                    "total_period_reported_matches": 2,
                    "total_period_retrieved_matches": 2,
                    "sum_query_unique_pmids": 2,
                },
            )
            self.assertEqual(
                audit["cross_period_duplicates"],
                {
                    "queries_with_duplicates": 0,
                    "duplicate_occurrences": 0,
                    "duplicate_pmids": [],
                },
            )
            self.assertEqual(
                len(audit["queries"]["Tomato|Stomach cancer"]["search_periods"]),
                1,
            )


if __name__ == "__main__":
    unittest.main()
