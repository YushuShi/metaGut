import os
import json
import math
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import monthly_evidence_update as monthly


REPO_ROOT = Path(__file__).resolve().parents[1]


class ScreeningModelTests(unittest.TestCase):
    def test_stage_defaults_are_luna_sol_luna(self):
        self.assertEqual(monthly.configured_screening_model("first", {}), "gpt-5.6-luna")
        self.assertEqual(monthly.configured_screening_model("second", {}), "gpt-5.6-sol")
        self.assertEqual(monthly.configured_screening_model("full_text", {}), "gpt-5.6-luna")

    def test_stage_models_have_independent_overrides(self):
        environment = {
            "MONTHLY_FIRST_SCREEN_MODEL": "first-model",
            "MONTHLY_SECOND_SCREEN_MODEL": "second-model",
            "MONTHLY_FULL_TEXT_MODEL": "full-model",
        }
        self.assertEqual(monthly.configured_screening_model("first", environment), "first-model")
        self.assertEqual(monthly.configured_screening_model("second", environment), "second-model")
        self.assertEqual(monthly.configured_screening_model("full_text", environment), "full-model")

    def test_packet_reuse_requires_current_protocol_and_model(self):
        with patch.dict(os.environ, {"MONTHLY_FIRST_SCREEN_MODEL": "gpt-5.6-luna"}):
            current = {
                "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
                "usage": monthly.empty_usage("gpt-5.6-luna"),
            }
            self.assertTrue(monthly.screen_packet_is_reusable(current, "first"))
            self.assertFalse(
                monthly.screen_packet_is_reusable(
                    {**current, "protocol_version": monthly.SCREENING_PROTOCOL_VERSION - 1},
                    "first",
                )
            )
            self.assertFalse(
                monthly.screen_packet_is_reusable(
                    {**current, "usage": {"model": "gpt-5.6-sol"}}, "first"
                )
            )

    def test_packet_without_exposure_accounting_is_not_reused(self):
        packet = {
            "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
            "usage": {"model": "gpt-5.6-luna", "calls": 1},
        }
        self.assertFalse(monthly.screen_packet_is_reusable(packet, "first"))


class ScreeningCriteriaTests(unittest.TestCase):
    def setUp(self):
        self.complete_extraction = {
            "effect_size": 0.84,
            "effect_type": "RR",
            "ci_lower": 0.72,
            "ci_upper": 0.98,
            "total_n": 12000,
            "cases": 420,
            "comparison_type": "highest versus lowest intake",
            "design": "cohort",
        }

    def test_review_titles_are_detected_for_first_screen(self):
        for title in (
            "Tomato intake and gastric cancer: a systematic review",
            "Diet and colorectal cancer: meta-analysis",
            "An umbrella review of dietary patterns",
        ):
            with self.subTest(title=title):
                self.assertRegex(title, monthly.REVIEW_TITLE_PATTERN)

    def test_genetic_focus_guard_covers_requested_categories(self):
        for title in (
            "Family history and colorectal cancer risk",
            "Lynch syndrome and dietary exposure",
            "A BRCA2 genotype-stratified analysis",
            "Gene-diet interaction in gastric cancer",
        ):
            with self.subTest(title=title):
                self.assertRegex(title, monthly.GENETIC_FOCUS_TITLE_PATTERN)
        self.assertRegex(
            "Mendelian randomization of lycopene and colorectal cancer",
            monthly.MENDELIAN_RANDOMIZATION_PATTERN,
        )

    def test_benign_digestive_adenoma_guard_is_conservative(self):
        for title in (
            "Tomato intake and gastric adenomas",
            "Risk factors for duodenal adenomatous polyps",
            "Dietary patterns and hepatic adenoma",
            "Micronutrients and pancreatic cystadenomas",
        ):
            with self.subTest(title=title):
                self.assertTrue(monthly.is_benign_digestive_adenoma_title(title))
        for title in (
            "Gastric adenoma and gastric cancer risk",
            "The colorectal adenoma-carcinoma sequence",
            "Pituitary adenoma and vitamin intake",
        ):
            with self.subTest(title=title):
                self.assertFalse(monthly.is_benign_digestive_adenoma_title(title))

    def test_missing_sample_size_triggers_full_text(self):
        extraction = {**self.complete_extraction, "total_n": None}
        self.assertIn("total_n", monthly.important_missing_fields(extraction))
        self.assertTrue(
            monthly.requires_full_text("INCLUDE", extraction, {"grade": "Good"}, True)
        )

    def test_fair_or_insufficient_abstract_triggers_full_text(self):
        self.assertTrue(
            monthly.requires_full_text(
                "INCLUDE", self.complete_extraction, {"grade": "Fair"}, True
            )
        )
        self.assertTrue(
            monthly.requires_full_text(
                "INCLUDE", self.complete_extraction, {"grade": "Good"}, False
            )
        )
        self.assertFalse(
            monthly.requires_full_text(
                "INCLUDE", self.complete_extraction, {"grade": "Moderate"}, True
            )
        )
        self.assertFalse(
            monthly.requires_full_text(
                "EXCLUDE", {}, {"grade": "Fair"}, False
            )
        )

    def test_poolability_accepts_moderate_and_good_but_not_fair(self):
        self.assertTrue(
            monthly.is_poolable(self.complete_extraction, {"grade": "Moderate"})
        )
        self.assertTrue(
            monthly.is_poolable(self.complete_extraction, {"grade": "Good"})
        )
        self.assertFalse(
            monthly.is_poolable(self.complete_extraction, {"grade": "Fair"})
        )
        self.assertFalse(
            monthly.is_poolable(
                {**self.complete_extraction, "ci_upper": None},
                {"grade": "Moderate"},
            )
        )

    def test_wald_ci_makes_complete_moderate_full_text_poolable(self):
        item = {
            "extraction": {
                **self.complete_extraction,
                "ci_lower": None,
                "ci_upper": None,
                "p_value": 0.03,
            }
        }
        self.assertTrue(monthly.add_wald_confidence_interval(item))
        self.assertTrue(
            monthly.is_poolable(item["extraction"], {"grade": "Moderate"})
        )
        self.assertEqual(
            item["extraction"]["ci_method"],
            monthly.WALD_CONFIDENCE_INTERVAL_METHOD,
        )

    def test_apply_bootstraps_ui_cache_and_preserves_wald_ci_provenance(self):
        item = {
            "context_id": "123|Tomato|Stomach cancer",
            "pmid": "123",
            "authors": ["Example A"],
            "published_date": "2025-01-01",
            "title": "Tomato and stomach cancer",
            "journal": "Example Journal",
            "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/123/",
            "exposure": "Tomato",
            "cancer": "Stomach cancer",
            "full_text_status": "INCLUDE_META",
            "extraction": {
                **self.complete_extraction,
                "effect_size": 0.8,
                "ci_lower": 0.64,
                "ci_upper": 1.0,
                "ci_method": monthly.WALD_CONFIDENCE_INTERVAL_METHOD,
                "supporting_text": "The reported effect was 0.8 with p=0.05.",
            },
            "jbi": {"grade": "Moderate", "score_percent": 70, "answers": {}},
        }

        def fake_meta(frame, *_args, **_kwargs):
            return {
                "success": True,
                "studies": frame.to_dict("records"),
                "summary_html": "summary",
                "headline": {"n_studies": len(frame)},
                "screening_stats": _kwargs.get("screening_stats"),
                "plot_url": None,
                "funnel_plot_url": None,
                "baujat_plot_url": None,
            }

        with TemporaryDirectory() as temporary:
            output_dir = Path(temporary) / "run"
            cache_dir = Path(temporary) / "cache"
            monthly.save_json(
                output_dir / "final_screening.json",
                {
                    "publication_date_start": None,
                    "publication_date_end": "2026-08-16",
                    "results": [item],
                },
            )
            with patch.object(monthly, "CACHE_DIR", cache_dir), patch(
                "meta_analysis.perform_meta_analysis", side_effect=fake_meta
            ):
                changes = monthly.apply_to_saved_results(output_dir)

            all_cache = json.loads(
                (
                    cache_dir
                    / "tomato"
                    / "stomach_cancer_incidence_true_all.json"
                ).read_text(encoding="utf-8")
            )
            core_cache = cache_dir / "tomato" / "stomach_cancer_incidence_true_core.json"
            core_cache_exists = core_cache.is_file()

        self.assertTrue(core_cache_exists)
        self.assertEqual(changes["changes"][0]["status"], "updated")
        self.assertEqual(all_cache["studies"][0]["PMID"], "123")
        self.assertIn(
            "Computed from the reported ratio effect",
            all_cache["studies"][0]["extraction_supporting_text"][
                "confidence_interval"
            ],
        )
        self.assertAlmostEqual(
            all_cache["studies"][0]["SE"],
            (math.log(1.0) - math.log(0.64)) / (2.0 * monthly.WALD_95_Z),
        )

    def test_finalize_reclassifies_legacy_moderate_full_text_result(self):
        context_id = "123|Tomato|Stomach cancer"
        second_result = {
            "context_id": context_id,
            "pmid": "123",
            "pmcid": "PMC123",
            "published_date": "2025-01-01",
            "title": "Tomato intake and stomach cancer incidence",
            "authors": ["Example A"],
            "journal": "Example Journal",
            "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/123/",
            "exposure": "Tomato",
            "cancer": "Stomach cancer",
            "outcome": "Incidence",
            "eligibility": "INCLUDE",
            "is_mendelian_randomization": False,
        }
        full_text_result = {
            **second_result,
            "full_text_status": "ELIGIBLE_NOT_POOLABLE",
            "pmc_source_status": "full_text",
            "extraction": dict(self.complete_extraction),
            "jbi": {"grade": "Moderate", "score_percent": 70.0},
            "reason": "The estimate is usable, but the former policy required Good JBI.",
        }
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            output_dir = root / "output"
            report_dir = root / "report"
            output_dir.mkdir()
            monthly.save_json(
                output_dir / "candidates.json",
                {
                    "publication_date_start": "2025-01-01",
                    "publication_date_end": "2025-01-31",
                },
            )
            monthly.save_json(
                output_dir / "second_screen.json", {"results": [second_result]}
            )
            monthly.save_json(
                output_dir / "full_text_review.json",
                {"results": [full_text_result]},
            )

            packet = monthly.finalize_evidence(output_dir, report_dir)

        self.assertEqual(packet["counts"], {"INCLUDE_META": 1})
        self.assertEqual(
            packet["poolability_policy"]["jbi_grades"], ["Good", "Moderate"]
        )
        self.assertTrue(packet["results"][0]["poolability_reclassified"])

    def test_finalize_downgrades_non_scalar_legacy_include(self):
        context_id = "456|Tea|Stomach cancer"
        second_result = {
            "context_id": context_id,
            "pmid": "456",
            "pmcid": "PMC456",
            "published_date": "2025-01-01",
            "title": "Tea intake and stomach cancer incidence",
            "authors": ["Example A"],
            "journal": "Example Journal",
            "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/456/",
            "exposure": "Tea",
            "cancer": "Stomach cancer",
            "outcome": "Incidence",
            "eligibility": "INCLUDE",
            "is_mendelian_randomization": False,
        }
        full_text_result = {
            **second_result,
            "full_text_status": "INCLUDE_META",
            "pmc_source_status": "full_text",
            "extraction": {
                **self.complete_extraction,
                "effect_size": [0.84, 0.91],
                "ci_lower": [0.72, 0.80],
                "ci_upper": [0.98, 1.04],
            },
            "jbi": {"grade": "Good", "score_percent": 90.0},
            "reason": "Legacy result with sex-specific estimates in arrays.",
        }
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            output_dir = root / "output"
            report_dir = root / "report"
            output_dir.mkdir()
            monthly.save_json(
                output_dir / "candidates.json",
                {
                    "publication_date_start": "2025-01-01",
                    "publication_date_end": "2025-01-31",
                },
            )
            monthly.save_json(
                output_dir / "second_screen.json", {"results": [second_result]}
            )
            monthly.save_json(
                output_dir / "full_text_review.json",
                {"results": [full_text_result]},
            )

            packet = monthly.finalize_evidence(output_dir, report_dir)

        self.assertEqual(packet["counts"], {"ELIGIBLE_NOT_POOLABLE": 1})
        self.assertTrue(packet["results"][0]["poolability_reclassified"])

    def test_protocol_prompts_encode_review_and_genetic_exclusions(self):
        self.assertIn("S1-NO-ABSTRACT", monthly.FIRST_SCREEN_INSTRUCTIONS)
        self.assertIn("S1-REVIEW", monthly.FIRST_SCREEN_INSTRUCTIONS)
        self.assertIn("family history", monthly.SECOND_SCREEN_INSTRUCTIONS.casefold())
        self.assertIn("adenomatous polyps", monthly.SECOND_SCREEN_INSTRUCTIONS.casefold())
        self.assertIn("must be\nEXCLUDE", monthly.SECOND_SCREEN_INSTRUCTIONS)
        source = (REPO_ROOT / "scripts" / "monthly_evidence_update.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("MR_SEPARATE", source)
        self.assertNotIn('"publication_types": publication_types,', source)
        self.assertNotIn(
            '"publication_types": article.get("publication_types", []),', source
        )

    def test_missing_abstract_stops_before_configuring_or_calling_luna(self):
        with TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            monthly.save_json(
                output_dir / "candidates.json",
                {
                    "articles": [
                        {
                            "pmid": "101",
                            "title": "Tomato and stomach cancer",
                            "abstract": "   ",
                            "mesh": [],
                            "candidate_contexts": [
                                {
                                    "exposure": "Tomato",
                                    "cancer": "Stomach cancer",
                                    "outcome": "Incidence",
                                }
                            ],
                        }
                    ]
                },
            )
            with patch.object(
                monthly, "REPO_ROOT", output_dir / "repo"
            ), patch.object(
                monthly, "configure_cornell"
            ) as configure, patch.object(
                monthly, "cornell_json_call"
            ) as model_call:
                packet = monthly.first_screen(output_dir)
            configure.assert_not_called()
            model_call.assert_not_called()
            self.assertEqual(packet["usage"]["calls"], 0)
            self.assertEqual(packet["fail"], 1)
            self.assertEqual(
                packet["results"][0]["exclusion_code"], "S1-NO-ABSTRACT"
            )

    def test_second_screen_overrides_model_for_benign_only_title(self):
        with TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            cid = "202|Tomato|Colorectal cancer"
            monthly.save_json(
                output_dir / "candidates.json",
                {
                    "articles": [
                        {
                            "pmid": "202",
                            "pmcid": "",
                            "title": "Tomato intake and colorectal adenomas",
                            "abstract": "A human study of incident colorectal adenomas.",
                            "mesh": [],
                            "candidate_contexts": [
                                {
                                    "exposure": "Tomato",
                                    "cancer": "Colorectal cancer",
                                    "outcome": "Incidence",
                                }
                            ],
                        }
                    ]
                },
            )
            monthly.save_json(
                output_dir / "first_screen.json",
                {
                    "results": [
                        {
                            "context_id": cid,
                            "exposure": "Tomato",
                            "cancer": "Colorectal cancer",
                            "decision": "PASS",
                            "reason": "Potentially relevant.",
                        }
                    ]
                },
            )
            model_payload = {
                "results": [
                    {
                        "context_id": cid,
                        "eligibility": "INCLUDE",
                        "exclusion_code": None,
                        "reason": "The model considered this eligible.",
                        "is_mendelian_randomization": False,
                    }
                ]
            }
            with patch.object(
                monthly, "REPO_ROOT", output_dir / "repo"
            ), patch.object(
                monthly,
                "configure_cornell",
                return_value=(object(), "gpt-5.6-sol"),
            ), patch.object(
                monthly, "cornell_json_call", return_value=model_payload
            ):
                packet = monthly.second_screen(output_dir)
            result = packet["results"][0]
            self.assertEqual(result["eligibility"], "EXCLUDE")
            self.assertEqual(result["exclusion_code"], "S2-BENIGN-ONLY")


class ExposureFilterTests(unittest.TestCase):
    def test_repeated_exposure_filter_is_case_insensitive_and_catalog_ordered(self):
        terms = {
            "Pepper (Capsicum)": ["Capsicum"],
            "Tomato": ["Tomato"],
            "Ketogenic diet": ["ketogenic diet"],
        }
        selected = monthly.filter_exposure_terms(
            terms, ["tomato", "PEPPER (CAPSICUM)", "tomato"]
        )
        self.assertEqual(list(selected), ["Pepper (Capsicum)", "Tomato"])

    def test_unknown_exposure_fails_before_discovery(self):
        with self.assertRaisesRegex(ValueError, "Unknown exposure filter"):
            monthly.filter_exposure_terms({"Tomato": ["tomato"]}, ["Potato"])

    def test_human_readable_protocol_is_present(self):
        protocol = (REPO_ROOT / "SCREENING_PROTOCOL.md").read_text(encoding="utf-8")
        self.assertIn("gpt-5.6-luna", protocol.casefold())
        self.assertIn("gpt-5.6-sol", protocol.casefold())
        self.assertIn("PMCID", protocol)

    def test_run_artifacts_include_the_23_scope_fetch_list(self):
        with TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            paths = monthly.write_protocol_artifacts(output_dir)
            payload = json.loads(
                Path(paths["disease_fetch_list"]).read_text(encoding="utf-8")
            )
            self.assertEqual(payload["scope_count"], 23)
            self.assertEqual(len(payload["scopes"]), 23)
            stomach = next(
                item
                for item in payload["scopes"]
                if item["canonical_scope"] == "Stomach cancer"
            )
            self.assertEqual(stomach["generic_name"], "Stomach cancer")
            self.assertIn("gastric cancer", stomach["aliases"])
            self.assertTrue(Path(paths["screening_criteria"]).is_file())


if __name__ == "__main__":
    unittest.main()
