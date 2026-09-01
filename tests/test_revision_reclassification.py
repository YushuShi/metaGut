import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import monthly_evidence_update as monthly


SOURCE = {
    "PMID": "123",
    "direct_exposure": "Fish oil",
    "Effect Type": "RR",
    "Effect Size": 0.8,
    "Lower CI": 0.7,
    "Upper CI": 0.91,
    "comparison_type": "highest versus lowest erythrocyte EPA quartile",
}
TARGET = {
    **SOURCE,
    "direct_exposure": "Eicosapentaenoic acid",
}


class IncludedReclassificationTests(unittest.TestCase):
    def test_saved_reclassification_packet_normalizes_scalar_values(self):
        class Scalar:
            def item(self):
                return True

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            monthly.save_json(
                output / "candidates.json",
                {
                    "run_mode": "included_reclassification",
                    "revision_aware": True,
                    "reclassification_source_records": [],
                    "reclassification_targets": {},
                },
            )
            monthly.save_json(output / "final_screening.json", {"results": []})
            with (
                patch.object(monthly, "_validate_reclassification_final_lineage"),
                patch.object(
                    monthly,
                    "apply_to_saved_results",
                    return_value={"numpy_bool": Scalar()},
                ),
            ):
                monthly.apply_reclassification_results(output)
            saved = monthly.load_json(
                output / "reclassification_applied_changes.json", {}
            )
        self.assertIs(saved["target_apply"]["numpy_bool"], True)

    def test_authoritative_apply_rejects_included_reclassification_packet(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            monthly.save_json(
                output / "candidates.json",
                {
                    "run_mode": "included_reclassification",
                    "revision_aware": True,
                },
            )
            apply = patch.object(monthly, "apply_to_saved_results").start()
            self.addCleanup(patch.stopall)
            with self.assertRaisesRegex(RuntimeError, "included-only"):
                monthly.apply_revision_authoritative_results(output)
            apply.assert_not_called()

    def test_discovery_efetches_included_pmids_without_esearch_validation(self):
        included = {
            "source_record_id": "record-1",
            "source_exposure": "Fish oil",
            "cancer": "Colorectal Cancer",
            "outcome": "Incidence",
            "pmid": "123",
            "source_study": SOURCE,
        }
        fetched = {
            "123": {
                "pmid": "123",
                "pmcid": "PMC123",
                "title": "EPA study",
                "abstract": "An original human incidence study.",
                "journal_publication_date": "2011",
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(
                    monthly,
                    "included_reclassification_records",
                    return_value=[included],
                ),
                patch.object(
                    monthly,
                    "reclassification_targets",
                    return_value={
                        "Fish oil": [
                            "Eicosapentaenoic acid",
                            "Omega-3 fatty acids",
                        ]
                    },
                ),
                patch.object(
                    monthly, "configure_entrez", return_value="working"
                ) as configure,
                patch.object(
                    monthly, "entrez_fetch", return_value=(fetched, 1)
                ) as fetch,
            ):
                packet = monthly.discover_reclassification(Path(directory))

        configure.assert_called_once_with(validate_api_key=False)
        fetch.assert_called_once_with(["123"])
        self.assertEqual(
            packet["ncbi_requests"],
            {"esearch": 0, "efetch": 1, "total": 1},
        )
        self.assertEqual(
            {
                context["exposure"]
                for context in packet["articles"][0]["candidate_contexts"]
            },
            {"Fish oil", "Eicosapentaenoic acid", "Omega-3 fatty acids"},
        )

    def test_effect_match_requires_exact_reported_effect(self):
        self.assertTrue(monthly._same_reported_effect(SOURCE, TARGET))
        self.assertFalse(
            monthly._same_reported_effect(
                SOURCE, {**TARGET, "Upper CI": 1.2}
            )
        )
        self.assertFalse(
            monthly._same_reported_effect(
                SOURCE,
                {
                    **TARGET,
                    "comparison_type": "second versus first DHA tertile",
                },
            )
        )

    def _packets(self, cache_root):
        source_id = monthly._source_record_id(
            "Fish oil", "Colorectal Cancer", SOURCE
        )
        candidates = {
            "run_mode": "included_reclassification",
            "reclassification_targets": {
                "Fish oil": ["Eicosapentaenoic acid"]
            },
            "reclassification_source_records": [
                {
                    "source_record_id": source_id,
                    "source_exposure": "Fish oil",
                    "cancer": "Colorectal Cancer",
                    "pmid": "123",
                    "source_study": SOURCE,
                }
            ],
        }
        final = {
            "results": [
                {
                    "context_id": monthly.context_id(
                        "123", "Fish oil", "Colorectal Cancer"
                    ),
                    "full_text_status": "EXCLUDE",
                    "reason": "EPA only.",
                },
                {
                    "context_id": monthly.context_id(
                        "123",
                        "Eicosapentaenoic acid",
                        "Colorectal Cancer",
                    ),
                    "pmid": "123",
                    "exposure": "Eicosapentaenoic acid",
                    "cancer": "Colorectal Cancer",
                    "full_text_status": "INCLUDE_META",
                },
            ],
        }
        cache = (
            cache_root
            / "fish_oil"
            / "colorectal_cancer_incidence_true_all.json"
        )
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps({"studies": [SOURCE]}), encoding="utf-8")
        return candidates, final

    def test_source_is_retained_until_target_cache_is_verified(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            candidates, final = self._packets(root / "cache")
            monthly.save_json(output / "candidates.json", candidates)
            monthly.save_json(output / "final_screening.json", final)
            with (
                patch.object(monthly, "CACHE_DIR", root / "cache"),
                patch.object(
                    monthly,
                    "_validate_reclassification_final_lineage",
                ),
                patch.object(
                    monthly, "apply_to_saved_results", return_value={"changes": []}
                ),
                patch.object(monthly, "study_row", return_value=TARGET),
                patch.object(
                    monthly, "_target_effect_is_persisted", return_value=False
                ),
                patch.object(
                    monthly, "_rebuild_reclassified_source_cache"
                ) as rebuild,
            ):
                packet = monthly.apply_reclassification_results(output)

        rebuild.assert_not_called()
        self.assertEqual(packet["moved_source_effects"], 0)
        self.assertEqual(
            packet["records"][0]["action"], "retained_for_adjudication"
        )

    def test_target_is_written_before_source_removal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            candidates, final = self._packets(root / "cache")
            monthly.save_json(output / "candidates.json", candidates)
            monthly.save_json(output / "final_screening.json", final)
            target_written = {"value": False}

            def apply_target(_output):
                target_written["value"] = True
                return {"changes": []}

            def verify(*_args):
                self.assertTrue(target_written["value"])
                return True

            with (
                patch.object(monthly, "CACHE_DIR", root / "cache"),
                patch.object(
                    monthly,
                    "_validate_reclassification_final_lineage",
                ),
                patch.object(
                    monthly, "apply_to_saved_results", side_effect=apply_target
                ),
                patch.object(monthly, "study_row", return_value=TARGET),
                patch.object(
                    monthly, "_target_effect_is_persisted", side_effect=verify
                ),
                patch.object(
                    monthly, "_rebuild_reclassified_source_cache"
                ) as rebuild,
            ):
                packet = monthly.apply_reclassification_results(output)

        rebuild.assert_called_once()
        self.assertEqual(packet["moved_source_effects"], 1)
        self.assertEqual(
            packet["transaction_rule"],
            "target_persisted_before_source_removal",
        )

    def test_stale_screening_packet_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            monthly.save_json(output / "candidates.json", {"articles": []})
            monthly.save_json(
                output / "first_screen.json",
                {
                    "protocol_version": monthly.SCREENING_PROTOCOL_VERSION - 1,
                    "usage": {
                        "model": monthly.configured_screening_model("first"),
                        "by_exposure": {},
                    },
                },
            )
            with self.assertRaisesRegex(RuntimeError, "stale"):
                monthly._validate_reclassification_final_lineage(output, {})


class RevisionCliTests(unittest.TestCase):
    def test_all_history_has_no_lower_bound_and_uses_distinct_output(self):
        with patch(
            "sys.argv",
            [
                "monthly_evidence_update.py",
                "--all-history",
                "--end-date",
                "2026-08-29",
            ],
        ):
            args = monthly.parse_args()
        self.assertIsNone(args.start_date)
        self.assertEqual(args.output_dir.name, "all_history_through_2026-08-29")

    def test_revision_aware_requires_all_history(self):
        argv = [
            "monthly_evidence_update.py",
            "--revision-aware",
            "--start-date",
            "2026-01-01",
            "--end-date",
            "2026-08-29",
        ]
        with patch("sys.argv", argv), self.assertRaises(SystemExit):
            monthly.parse_args()

    def test_reclassification_has_dedicated_output(self):
        argv = [
            "monthly_evidence_update.py",
            "--revision-reclassification",
            "--stage",
            "discover",
        ]
        with patch("sys.argv", argv):
            args = monthly.parse_args()
        self.assertTrue(args.revision_reclassification)
        self.assertIsNone(args.start_date)
        self.assertEqual(
            args.output_dir.name,
            "included_reclassification_2026-08-29",
        )


class AuthoritativeRevisionApplyTests(unittest.TestCase):
    def _packets(self, exposure="Fish oil"):
        cancer = next(iter(monthly.CANCER_QUERIES))
        cid = monthly.context_id("123", exposure, cancer)
        candidates = {
            "revision_aware": True,
            "selected_exposures": [exposure],
            "cancer_types": [cancer],
            "redundant_parent_context_omissions": [],
            "articles": [
                {
                    "pmid": "123",
                    "candidate_contexts": [
                        {"exposure": exposure, "cancer": cancer}
                    ],
                }
            ],
        }
        final = {
            "canonical_track": "chatgpt",
            "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
            "screening_models": {
                "first": "gpt-5.6-luna",
                "second": "gpt-5.6-sol",
                "full_text": "gpt-5.6-luna",
            },
            "screening_input_digests": {
                "first": "a" * 64,
                "second": "b" * 64,
                "full_text": "c" * 64,
            },
            "results": [],
        }
        exclusions = {
            "records": [
                {
                    "context_id": cid,
                    "pmid": "123",
                    "exposure": exposure,
                    "cancer": cancer,
                    "disposition": "EXCLUDED_FROM_CONTEXT",
                    "reason": "Fresh screening excluded this direct context.",
                }
            ]
        }
        return cancer, candidates, final, exclusions

    def test_zero_inclusion_scope_is_authoritatively_cleared(self):
        cancer, candidates, final, exclusions = self._packets()
        prior = {"PMID": "123", "direct_exposure": "Fish oil"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            monthly.save_json(output / "candidates.json", candidates)
            monthly.save_json(output / "final_screening.json", final)
            monthly.save_json(output / "exclusions.json", exclusions)
            cache = (
                root / "cache" / "fish_oil"
                / f"{monthly.safe_context_part(cancer)}_incidence_true_all.json"
            )
            monthly.save_json(
                cache,
                {"exposure": "Fish oil", "cancer": cancer, "studies": [prior]},
            )
            with (
                patch.object(monthly, "CACHE_DIR", root / "cache"),
                patch.object(monthly, "_validate_reclassification_final_lineage"),
                patch.object(monthly, "apply_to_saved_results", return_value={"changes": []}),
                patch.object(monthly, "exposure_hierarchy", return_value={}),
            ):
                packet = monthly.apply_revision_authoritative_results(output)
            cleared = monthly.load_json(cache, {})
        self.assertEqual(cleared["studies"], [])
        self.assertEqual(packet["authoritatively_replaced_scopes"], 1)
        self.assertEqual(
            packet["prior_row_dispositions"][0]["reason"],
            "Fresh screening excluded this direct context.",
        )

    def test_unsearched_parent_keeps_direct_rows_and_replaces_only_child_rollup(self):
        cancer, candidates, final, exclusions = self._packets("Vitamin K1")
        direct_parent = {"PMID": "999", "direct_exposure": "Vitamin K"}
        inherited_child = {"PMID": "123", "direct_exposure": "Vitamin K1"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            monthly.save_json(output / "candidates.json", candidates)
            monthly.save_json(output / "final_screening.json", final)
            monthly.save_json(output / "exclusions.json", exclusions)
            parent_cache = (
                root / "cache" / "vitamin_k"
                / f"{monthly.safe_context_part(cancer)}_incidence_true_all.json"
            )
            monthly.save_json(
                parent_cache,
                {
                    "exposure": "Vitamin K",
                    "cancer": cancer,
                    "studies": [direct_parent, inherited_child],
                },
            )

            def preserve(path, exposure, scoped_cancer, retained, removed, _final):
                monthly.save_json(
                    path,
                    {
                        "exposure": exposure,
                        "cancer": scoped_cancer,
                        "studies": retained,
                        "removed": removed,
                    },
                )

            with (
                patch.object(monthly, "CACHE_DIR", root / "cache"),
                patch.object(monthly, "_validate_reclassification_final_lineage"),
                patch.object(monthly, "apply_to_saved_results", return_value={"changes": []}),
                patch.object(
                    monthly,
                    "exposure_hierarchy",
                    return_value={"Vitamin K1": ["Vitamin K"]},
                ),
                patch.object(
                    monthly,
                    "_replace_unsearched_parent_rows",
                    side_effect=preserve,
                ),
            ):
                packet = monthly.apply_revision_authoritative_results(output)
            rebuilt = monthly.load_json(parent_cache, {})
        self.assertEqual(rebuilt["studies"], [direct_parent])
        self.assertEqual(
            packet["unsearched_parent_inherited_row_replacements"][0][
                "direct_exposure"
            ],
            "Vitamin K1",
        )


if __name__ == "__main__":
    unittest.main()
