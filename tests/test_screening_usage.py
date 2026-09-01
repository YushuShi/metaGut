from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import monthly_evidence_update as monthly
from scripts.screening_usage import (
    add_usage,
    calculated_cost_usd,
    effective_cost,
    empty_usage,
    reconcile_usage_from_ledger,
    snapshot_usage,
)


def response(input_tokens, output_tokens, cached=0, reasoning=0):
    return SimpleNamespace(
        usage=SimpleNamespace(
            prompt_tokens=input_tokens,
            completion_tokens=output_tokens,
            prompt_tokens_details=SimpleNamespace(cached_tokens=cached),
            completion_tokens_details=SimpleNamespace(reasoning_tokens=reasoning),
        )
    )


class ScreeningUsageTests(unittest.TestCase):
    def test_published_fallback_rates_are_model_specific(self):
        self.assertAlmostEqual(
            calculated_cost_usd("gpt-5.6-luna", 1_000_000, 1_000_000), 1.40
        )
        self.assertAlmostEqual(
            calculated_cost_usd("gpt-5.6-sol", 1_000_000, 1_000_000), 35.00
        )

    def test_cached_input_uses_cached_rate(self):
        self.assertAlmostEqual(
            calculated_cost_usd("gpt-5.6-luna", 1_000_000, 0, 750_000),
            0.065,
        )

    def test_gateway_cost_is_authoritative_and_kept_by_exposure(self):
        usage = empty_usage("gpt-5.6-luna")
        add_usage(
            usage,
            response(1000, 200, cached=100, reasoning=50),
            {"x-litellm-response-cost": "0.012345"},
            exposure="Tomato",
        )
        self.assertEqual(usage["calls"], 1)
        self.assertEqual(usage["by_exposure"]["Tomato"]["calls"], 1)
        self.assertEqual(usage["cached_input_tokens"], 100)
        self.assertEqual(usage["reasoning_tokens"], 50)
        self.assertAlmostEqual(effective_cost(usage), 0.012345)
        self.assertEqual(usage["gateway_cost_calls"], 1)
        self.assertEqual(usage["fallback_cost_calls"], 0)

    def test_exposure_buckets_reconcile_to_stage_total(self):
        usage = empty_usage("gpt-5.6-sol")
        add_usage(usage, response(100, 20), {}, exposure="Tomato")
        add_usage(usage, response(200, 40), {}, exposure="Ketogenic diet")
        subtotal = sum(
            effective_cost(bucket) for bucket in usage["by_exposure"].values()
        )
        self.assertAlmostEqual(subtotal, effective_cost(usage), places=9)
        self.assertEqual(usage["fallback_cost_calls"], 2)

    def test_snapshot_is_independent_of_live_usage(self):
        usage = empty_usage("gpt-5.6-luna")
        add_usage(usage, response(100, 20), {}, exposure="Tomato")
        saved = snapshot_usage(usage)
        add_usage(usage, response(200, 40), {}, exposure="Tomato")
        self.assertEqual(saved["calls"], 1)
        self.assertEqual(len(saved["call_ledger"]), 1)
        self.assertEqual(usage["calls"], 2)

    def test_call_ledger_repairs_torn_aggregate(self):
        usage = empty_usage("gpt-5.6-luna")
        add_usage(usage, response(100, 20), {}, exposure="Tomato")
        add_usage(
            usage,
            response(200, 40),
            {"x-litellm-response-cost": "0.002"},
            exposure="Ketogenic diet",
        )
        usage["calls"] = 1
        usage["input_tokens"] = 100
        usage["calculated_cost_usd"] = usage["call_ledger"][0][
            "calculated_cost_usd"
        ]
        usage["effective_cost_usd"] = usage["call_ledger"][0][
            "effective_cost_usd"
        ]

        repaired = reconcile_usage_from_ledger(usage)

        self.assertEqual(repaired["calls"], 2)
        self.assertEqual(repaired["input_tokens"], 300)
        self.assertEqual(len(repaired["call_ledger"]), 2)
        self.assertEqual(repaired["by_exposure"]["Tomato"]["calls"], 1)
        self.assertEqual(
            repaired["by_exposure"]["Ketogenic diet"]["calls"], 1
        )
        self.assertAlmostEqual(
            sum(
                effective_cost(bucket)
                for bucket in repaired["by_exposure"].values()
            ),
            effective_cost(repaired),
            places=9,
        )

    def test_paid_call_requires_one_exposure(self):
        usage = empty_usage("gpt-5.6-sol")
        with self.assertRaises(ValueError):
            add_usage(usage, response(1, 1), {}, exposure="")

    def test_batches_never_mix_exposures(self):
        article = {"pmid": "1", "title": "Example"}
        pairs = [
            (
                article,
                [
                    {"exposure": "Tomato", "cancer": "Stomach cancer"},
                    {"exposure": "Tomato", "cancer": "Colorectal cancer"},
                    {"exposure": "Ketogenic diet", "cancer": "Stomach cancer"},
                ],
            )
        ]
        batches = monthly.exposure_homogeneous_batches(pairs, batch_size=20)
        self.assertEqual({exposure for exposure, _ in batches}, {"Tomato", "Ketogenic diet"})
        for exposure, batch in batches:
            self.assertTrue(
                all(
                    context["exposure"] == exposure
                    for _, contexts in batch
                    for context in contexts
                )
            )

    def test_cost_report_separates_luna_and_sol_for_each_exposure(self):
        luna = empty_usage("gpt-5.6-luna")
        sol = empty_usage("gpt-5.6-sol")
        add_usage(
            luna,
            response(1000, 100),
            {"x-litellm-response-cost": "0.01"},
            exposure="Tomato",
        )
        add_usage(sol, response(2000, 200), {}, exposure="Tomato")
        add_usage(sol, response(3000, 300), {}, exposure="Ketogenic diet")
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo_root = root / "repo"
            output_dir = root / "output"
            report_dir = root / "report"
            monthly.save_json(
                output_dir / "candidates.json",
                {
                    "publication_date_start": "1900-01-01",
                    "publication_date_end": "2026-08-16",
                    "ncbi_requests": {"total": 69},
                },
            )
            monthly.save_json(output_dir / "first_screen.json", {"usage": luna})
            monthly.save_json(output_dir / "second_screen.json", {"usage": sol})
            monthly.save_json(
                output_dir / "full_text_review.json",
                {"usage": empty_usage("gpt-5.6-luna"), "ncbi_requests": 0},
            )
            with patch.object(monthly, "REPO_ROOT", repo_root):
                report_path = monthly.write_run_cost_report(output_dir, report_dir)
            content = report_path.read_text(encoding="utf-8")
            rows = {
                values[0]: values
                for line in content.splitlines()
                if "\t" in line
                for values in [line.split("\t")]
                if len(values) == 12 and values[0] != "Exposure"
            }
            self.assertEqual(len(rows), 232)
            self.assertEqual(rows["Tomato"][1], "1")
            self.assertEqual(rows["Tomato"][6], "1")
            self.assertEqual(rows["Ketogenic diet"][1], "0")
            self.assertEqual(rows["Ketogenic diet"][6], "1")
            self.assertIn("gateway=1, fallback=0", content)
            self.assertIn(
                "Timed-out, cancelled, or otherwise response-less attempts",
                content,
            )
            self.assertTrue((output_dir / "cost.txt").is_file())
            self.assertEqual(
                (repo_root / "cost.txt").read_text(encoding="utf-8"), content
            )

    def test_cost_report_prefers_live_progress_when_final_packet_is_absent_or_stale(self):
        progress_usage = empty_usage("gpt-5.6-luna")
        add_usage(
            progress_usage,
            response(1500, 150),
            {"x-litellm-response-cost": "0.02"},
            exposure="Tomato",
        )
        stale_final_usage = empty_usage("gpt-5.6-luna")
        add_usage(
            stale_final_usage,
            response(3000, 300),
            {"x-litellm-response-cost": "0.04"},
            exposure="Ketogenic diet",
        )

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo_root = root / "repo"
            output_dir = root / "output"
            monthly.save_json(
                output_dir / "candidates.json",
                {
                    "publication_date_start": "2026-01-01",
                    "publication_date_end": "2026-01-31",
                    "ncbi_requests": {"total": 1},
                },
            )
            monthly.save_json(
                output_dir / "first_screen.json", {"usage": stale_final_usage}
            )
            monthly.save_json(
                output_dir / "first_screen_progress.json",
                {"usage": progress_usage, "results_by_context": {}},
            )

            with patch.object(monthly, "REPO_ROOT", repo_root):
                monthly.write_run_cost_report(output_dir, repo_root)

            root_content = (repo_root / "cost.txt").read_text(encoding="utf-8")
            output_content = (output_dir / "cost.txt").read_text(encoding="utf-8")
            self.assertEqual(root_content, output_content)
            self.assertIn(
                "First relevance screen [gpt-5.6-luna; progress checkpoint]",
                root_content,
            )
            rows = {
                values[0]: values
                for line in root_content.splitlines()
                if "\t" in line
                for values in [line.split("\t")]
                if len(values) == 12 and values[0] != "Exposure"
            }
            self.assertEqual(rows["Tomato"][1], "1")
            self.assertEqual(rows["Ketogenic diet"][1], "0")

    def test_discovery_materializes_root_and_output_cost_files_without_paid_calls(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo_root = root / "repo"
            output_dir = root / "output"
            mocks = (
                patch.object(monthly, "REPO_ROOT", repo_root),
                patch.object(monthly, "write_protocol_artifacts", return_value={}),
                patch.object(monthly, "exposure_terms", return_value={"Tomato": ["tomato"]}),
                patch.object(monthly, "exposure_excluded_terms", return_value={"Tomato": []}),
                patch.object(monthly, "configure_entrez", return_value="not_configured"),
                patch.object(monthly, "saved_contexts", return_value=set()),
                patch.object(
                    monthly,
                    "entrez_search",
                    return_value=(
                        [],
                        1,
                        {
                            "search_periods": [
                                {
                                    "period_label": "2026-2026",
                                    "period_start": "2026-01-01",
                                    "period_end": "2026-01-31",
                                    "reported_count": 0,
                                    "retrieved_count": 0,
                                    "esearch_requests": 1,
                                    "recursive_split_required": False,
                                }
                            ],
                            "total_period_reported_matches": 0,
                            "total_period_retrieved_matches": 0,
                            "unique_pmid_count": 0,
                            "cross_period_duplicate_occurrences": 0,
                            "cross_period_duplicate_pmids": [],
                            "cross_period_duplicate_counts": {},
                        },
                    ),
                ),
                patch.object(monthly, "entrez_fetch", return_value=({}, 0)),
            )
            with mocks[0], mocks[1], mocks[2], mocks[3], mocks[4], mocks[5], mocks[6], mocks[7]:
                monthly.discover(
                    "2026-01-01",
                    "2026-01-31",
                    output_dir,
                    requested_exposures=["Tomato"],
                )

            root_cost = repo_root / "cost.txt"
            output_cost = output_dir / "cost.txt"
            self.assertTrue(root_cost.is_file())
            self.assertTrue(output_cost.is_file())
            self.assertEqual(
                root_cost.read_text(encoding="utf-8"),
                output_cost.read_text(encoding="utf-8"),
            )
            self.assertIn(
                "First relevance screen [not run; not run]: 0 calls",
                root_cost.read_text(encoding="utf-8"),
            )


if __name__ == "__main__":
    unittest.main()
