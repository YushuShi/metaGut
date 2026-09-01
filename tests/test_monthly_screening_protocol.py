import os
import json
import math
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import monthly_evidence_update as monthly
from scripts import screening_contract as contract


REPO_ROOT = Path(__file__).resolve().parents[1]


class ScreeningModelTests(unittest.TestCase):
    def test_stage_defaults_are_luna_sol_luna(self):
        self.assertEqual(monthly.configured_screening_model("first", {}), "gpt-5.6-luna")
        self.assertEqual(monthly.configured_screening_model("second", {}), "gpt-5.6-sol")
        self.assertEqual(monthly.configured_screening_model("full_text", {}), "gpt-5.6-luna")

    def test_stage_model_overrides_cannot_change_approved_models(self):
        environment = {
            "MONTHLY_FIRST_SCREEN_MODEL": "first-model",
            "MONTHLY_SECOND_SCREEN_MODEL": "second-model",
            "MONTHLY_FULL_TEXT_MODEL": "full-model",
        }
        for stage in ("first", "second", "full_text"):
            with self.subTest(stage=stage), self.assertRaisesRegex(
                RuntimeError, "approved exact model"
            ):
                monthly.configured_screening_model(stage, environment)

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

    def test_second_screen_rejects_first_stage_after_candidates_change(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            monthly.save_json(output / "candidates.json", {"articles": []})
            with patch.object(monthly, "write_run_cost_report"):
                monthly.first_screen(output)
            monthly.save_json(
                output / "candidates.json",
                {"articles": [], "tampered_after_luna": True},
            )
            with patch.object(
                monthly, "write_run_cost_report"
            ), self.assertRaisesRegex(RuntimeError, "not bound"):
                monthly.second_screen(output)

    def test_full_text_lineage_rejects_changed_sol_artifact(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            monthly.save_json(output / "candidates.json", {"articles": []})
            with patch.object(monthly, "write_run_cost_report"):
                monthly.first_screen(output)
                monthly.second_screen(output)
                monthly.full_text_review(output)
            artifact_names = {
                "first": "first_screen.json",
                "second": "second_screen.json",
                "full_text": "full_text_review.json",
            }
            final = {
                "canonical_track": "chatgpt",
                "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
                "screening_models": {
                    stage: monthly.configured_screening_model(stage)
                    for stage in artifact_names
                },
                "screening_input_digests": {
                    stage: monthly.artifact_sha256(output / filename)
                    for stage, filename in artifact_names.items()
                },
                "results": [],
            }
            second = monthly.load_json(output / "second_screen.json", {})
            second["tampered_after_sol"] = True
            monthly.save_json(output / "second_screen.json", second)
            final["screening_input_digests"]["second"] = (
                monthly.artifact_sha256(output / "second_screen.json")
            )
            with self.assertRaisesRegex(RuntimeError, "digest|not bound"):
                monthly._validate_reclassification_final_lineage(output, final)


class ScreeningCriteriaTests(unittest.TestCase):
    def setUp(self):
        self.complete_extraction = monthly.normalize_and_apply_inversion({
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
            "needs_inversion": False,
        })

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

    def test_p_value_and_case_count_boundaries_are_strict(self):
        zero_p = {**self.complete_extraction, "p_value": 0}
        one_p = {**self.complete_extraction, "p_value": 1}
        zero_cases = {**self.complete_extraction, "cases": 0}
        self.assertIn("p_value", monthly.important_missing_fields(zero_p))
        self.assertNotIn("p_value", monthly.important_missing_fields(one_p))
        self.assertIn("cases", monthly.important_missing_fields(zero_cases))

    def test_unsafe_bundle_discard_is_atomic_and_non_poolable(self):
        fallback = monthly.discard_unsafe_quantitative_bundle(
            {
                **self.complete_extraction,
                "comparison_direction": None,
                "design": "  cohort  ",
                "timing": " prediagnostic ",
                "continent": " Europe ",
                "exposure_measurement_type": "dietary_intake",
                "supporting_text": "  descriptive support only  ",
            }
        )
        for field in contract.ESTIMATE_BUNDLE_FIELDS:
            self.assertIsNone(fallback.get(field), field)
        self.assertEqual(fallback["design"], "cohort")
        self.assertEqual(fallback["timing"], "prediagnostic")
        self.assertEqual(fallback["continent"], "Europe")
        self.assertEqual(fallback["supporting_text"], "descriptive support only")
        self.assertFalse(monthly.has_poolable_effect_and_uncertainty(fallback))
        self.assertTrue(
            monthly.requires_full_text(
                "INCLUDE", fallback, {"grade": "Good"}, False
            )
        )

    def test_gate_eligible_partial_pmc_record_blocks_luna_stage(self):
        xml = b"""<pmc-articleset><article><front><article-meta>
        <article-id pub-id-type="pmc">PMC123</article-id>
        <article-id pub-id-type="pmid">123</article-id>
        <title-group><article-title>Tomato study</article-title></title-group>
        </article-meta></front><body><sec><p>front matter only</p></sec></body>
        </article></pmc-articleset>"""
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            with self.assertRaisesRegex(ValueError, "incomplete"):
                monthly.persist_verified_pmc_source(
                    output,
                    pmcid="PMC123",
                    pmid="123",
                    xml_bytes=xml,
                )
            self.assertFalse((output / "PMC123.receipt.json").exists())

    def test_exact_post_wald_gate_ignores_generic_abstract_opinion(self):
        self.assertTrue(
            monthly.requires_full_text(
                "INCLUDE", self.complete_extraction, {"grade": "Fair"}, True
            )
        )
        self.assertFalse(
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
                "p_value_provenance": {
                    "exact": True,
                    "two_sided": True,
                    "same_estimate": True,
                    "same_model": True,
                    "same_stratum": True,
                    "kind": "exact target p value",
                    "test": "two-sided Wald test",
                    "supporting_text": "The target estimate had two-sided p=0.03.",
                },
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

    def test_wald_rejects_unverified_or_non_target_p_values_without_changing_jbi(self):
        base = {
            **self.complete_extraction,
            "ci_lower": None,
            "ci_upper": None,
            "p_value": 0.03,
        }
        jbi = {"grade": "Moderate", "score_percent": 70}
        self.assertFalse(
            monthly.add_wald_confidence_interval(
                {"extraction": dict(base), "jbi": dict(jbi)}
            )
        )
        verified = {
            "exact": True,
            "two_sided": True,
            "same_estimate": True,
            "same_model": True,
            "same_stratum": True,
            "kind": "exact target p value",
            "test": "two-sided Wald test",
            "supporting_text": "The same target model and stratum had p=0.03.",
        }
        for override in (
            {"kind": "p for trend"},
            {"test": "one-sided test"},
            {"same_estimate": False},
            {"same_model": False},
            {"same_stratum": False},
            {"exact": False},
            {"two_sided": False},
        ):
            extraction = {
                **base,
                "p_value_provenance": {**verified, **override},
            }
            item = {"extraction": extraction, "jbi": dict(jbi)}
            self.assertFalse(monthly.add_wald_confidence_interval(item))
            self.assertEqual(item["jbi"], jbi)
            self.assertTrue(
                monthly.requires_full_text(
                    "INCLUDE", extraction, jbi, True, False
                )
            )

    def test_wald_p_rejects_non_95_or_non_wald_interval_methods(self):
        base = {
            **self.complete_extraction,
            "p_value": None,
            "ci_lower": 0.70,
            "ci_upper": 0.92,
        }
        verified = {
            "level": 95,
            "two_sided": True,
            "same_estimate": True,
            "same_model": True,
            "same_stratum": True,
            "method": "Wald",
            "kind": "confidence interval",
            "supporting_text": "The same model and stratum reported a 95% Wald CI.",
        }
        valid = {"extraction": {**base, "ci_provenance": dict(verified)}}
        self.assertTrue(monthly.add_wald_p_value(valid))
        for override in (
            {"level": 90},
            {"two_sided": False},
            {"same_estimate": False},
            {"same_model": False},
            {"same_stratum": False},
            {"method": "profile likelihood"},
            {"method": "bootstrap"},
            {"method": "exact"},
            {"method": "Bayesian credible interval"},
        ):
            item = {
                "extraction": {
                    **base,
                    "ci_provenance": {**verified, **override},
                }
            }
            self.assertFalse(monthly.add_wald_p_value(item))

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
            ) as meta_call, self.assertRaisesRegex(
                RuntimeError, "candidates.json"
            ):
                monthly.apply_to_saved_results(output_dir)
            meta_call.assert_not_called()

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

            with self.assertRaisesRegex(RuntimeError, "first_screen.json"):
                monthly.finalize_evidence(output_dir, report_dir)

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

            with self.assertRaisesRegex(RuntimeError, "first_screen.json"):
                monthly.finalize_evidence(output_dir, report_dir)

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
                monthly, "write_run_cost_report"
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
            candidates_sha256 = monthly.artifact_sha256(
                output_dir / "candidates.json"
            )
            monthly.save_json(
                output_dir / "first_screen.json",
                {
                    "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
                    "input_digest": monthly.stage_input_digest(
                        "first",
                        monthly.configured_screening_model("first"),
                        {"candidates_sha256": candidates_sha256},
                    ),
                    "source_candidates_sha256": candidates_sha256,
                    "source_candidates": 1,
                    "source_contexts": 1,
                    "pass": 1,
                    "fail": 0,
                    "usage": monthly.empty_usage(
                        monthly.configured_screening_model("first")
                    ),
                    "results": [
                        {
                            "context_id": cid,
                            "exposure": "Tomato",
                            "cancer": "Colorectal cancer",
                            "outcome": "Incidence",
                            "catalog_source": "current",
                            "direct_search_context": True,
                            "reclassification_roles": [],
                            "approved_target_for_sources": [],
                            "classification_instruction": "",
                            "decision": "PASS",
                            "exclusion_code": None,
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
                monthly, "write_run_cost_report"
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

    def test_second_screen_discards_invalid_quantitative_bundle_but_keeps_decision(self):
        with TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            cid = "303|Tomato|Colorectal cancer"
            monthly.save_json(
                output_dir / "candidates.json",
                {
                    "articles": [
                        {
                            "pmid": "303",
                            "pmcid": "PMC303",
                            "title": "Tomato intake and colorectal cancer incidence",
                            "abstract": "A prospective cohort reported incident colorectal cancer.",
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
            candidates_sha256 = monthly.artifact_sha256(
                output_dir / "candidates.json"
            )
            monthly.save_json(
                output_dir / "first_screen.json",
                {
                    "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
                    "input_digest": monthly.stage_input_digest(
                        "first",
                        monthly.configured_screening_model("first"),
                        {"candidates_sha256": candidates_sha256},
                    ),
                    "source_candidates_sha256": candidates_sha256,
                    "source_candidates": 1,
                    "source_contexts": 1,
                    "pass": 1,
                    "fail": 0,
                    "usage": monthly.empty_usage(
                        monthly.configured_screening_model("first")
                    ),
                    "results": [
                        {
                            "context_id": cid,
                            "exposure": "Tomato",
                            "cancer": "Colorectal cancer",
                            "outcome": "Incidence",
                            "catalog_source": "current",
                            "direct_search_context": True,
                            "reclassification_roles": [],
                            "approved_target_for_sources": [],
                            "classification_instruction": "",
                            "decision": "PASS",
                            "exclusion_code": None,
                            "reason": "Potentially relevant cohort evidence.",
                        }
                    ],
                },
            )
            model_payload = {
                "results": [
                    {
                        "context_id": cid,
                        "eligibility": "INCLUDE",
                        "exclusion_code": None,
                        "reason": "The cohort directly evaluates Tomato and incident Colorectal cancer.",
                        "is_mendelian_randomization": False,
                        "abstract_sufficient_for_meta": True,
                        "exposure_classification_ambiguous": False,
                        "missing_quantitative_fields": [],
                        "needs_full_text": False,
                        "extraction": {
                            "effect_size": 0.84,
                            "effect_type": "RR",
                            "ci_lower": 0.72,
                            "ci_upper": 0.98,
                            "p_value": "p-trend < 0.05",
                            "total_n": 12000,
                            "cases": 420,
                            "p_value_provenance": None,
                            "ci_provenance": None,
                            "comparison_type": "highest versus lowest",
                            "comparison_direction": "higher_vs_lower",
                            "comparison_group": "highest intake",
                            "reference_group": "lowest intake",
                            "unit": None,
                            "scale": None,
                            "adjusted_model": "multivariable",
                            "subgroup": None,
                            "stratum": None,
                            "design": "cohort",
                            "timing": "prediagnostic",
                            "continent": "Europe",
                            "exposure_measurement_type": "dietary_intake",
                            "needs_inversion": False,
                            "supporting_text": "The abstract reports a prospective cohort estimate.",
                        },
                        "jbi": {
                            "checklist_type": "cohort",
                            "answers": {
                                f"q{index}": "Yes" for index in range(1, 14)
                            },
                            "score_percent": 100.0,
                            "grade": "Good",
                        },
                    }
                ]
            }
            with patch.object(
                monthly, "REPO_ROOT", output_dir / "repo"
            ), patch.object(
                monthly, "write_run_cost_report"
            ), patch.object(
                monthly,
                "configure_cornell",
                return_value=(object(), "gpt-5.6-sol"),
            ), patch.object(
                monthly, "cornell_json_call", return_value=model_payload
            ):
                packet = monthly.second_screen(output_dir, batch_size=1)
            result = packet["results"][0]
            self.assertEqual(result["eligibility"], "INCLUDE")
            self.assertEqual(
                result["reason"],
                "The cohort directly evaluates Tomato and incident Colorectal cancer.",
            )
            self.assertEqual(result["jbi"]["grade"], "Good")
            self.assertTrue(
                result["quantitative_bundle_discarded_after_validation"]
            )
            self.assertIn(
                "p_value must be a finite number or null",
                result["quantitative_bundle_validation_error"],
            )
            self.assertIsNone(result["extraction"]["effect_size"])
            self.assertIsNone(result["extraction"]["p_value"])
            self.assertEqual(result["extraction"]["design"], "cohort")
            self.assertFalse(result["abstract_sufficient_before_wald"])
            self.assertFalse(result["abstract_sufficient_for_meta"])
            self.assertIn("effect_size", result["missing_quantitative_fields"])
            self.assertIn("p_value", result["missing_quantitative_fields"])
            self.assertTrue(result["needs_full_text"])
            self.assertFalse(
                monthly.has_poolable_effect_and_uncertainty(result["extraction"])
            )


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
