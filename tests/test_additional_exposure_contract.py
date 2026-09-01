import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import monthly_evidence_update as monthly


class AdditionalExposureContractTests(unittest.TestCase):
    def test_additional_catalog_accepts_alias_lists(self):
        catalog = monthly._normalise_additional_catalog(
            {
                "PQQ": {
                    "aliases": ["pyrroloquinoline quinone", "methoxatin"],
                    "guarded_aliases": ["PQQ"],
                }
            }
        )
        self.assertEqual(catalog["PQQ"]["catalog_source"], "additional")
        self.assertIn("methoxatin", catalog["PQQ"]["core"])
        self.assertEqual(catalog["PQQ"]["downstream"], "PQQ")

    def test_comma_bearing_chemical_aliases_remain_atomic(self):
        catalog = monthly._normalise_additional_catalog(
            {
                "NMNH": {"core": ["1,4-dihydronicotinamide mononucleotide"]},
                "DIM": {"core": ["3,3′-diindolylmethane"]},
                "Theobromine": {"core": ["3,7-dimethylxanthine"]},
            }
        )
        terms = monthly.exposure_terms_from_catalog(catalog)
        self.assertIn("1,4-dihydronicotinamide mononucleotide", terms["NMNH"])
        self.assertNotIn("4-dihydronicotinamide mononucleotide", terms["NMNH"])
        self.assertIn("3,3′-diindolylmethane", terms["DIM"])
        self.assertNotIn("3′-diindolylmethane", terms["DIM"])
        self.assertIn("3,7-dimethylxanthine", terms["Theobromine"])
        self.assertNotIn("7-dimethylxanthine", terms["Theobromine"])

    def test_all_list_backed_catalog_search_terms_round_trip_losslessly(self):
        raw = {}
        for path in (
            monthly.ADDITIONAL_EXPOSURES_FILE,
            monthly.ADDITIONAL_EXPOSURES_V2_FILE,
        ):
            raw.update(json.loads(path.read_text(encoding="utf-8")))
        catalog = monthly.additional_exposure_catalog()
        terms = monthly.exposure_terms_from_catalog(catalog)
        excluded = monthly.exposure_excluded_terms_from_catalog(catalog)
        for exposure, entry in raw.items():
            for field in ("core", "aliases", "search_terms", "guarded"):
                values = entry.get(field) if isinstance(entry, dict) else None
                if not isinstance(values, list):
                    continue
                if field == "guarded" and entry.get("include_guarded_in_search", True) is False:
                    continue
                for value in values:
                    cleaned = monthly.clean_search_term(value)
                    if len(cleaned) >= 3:
                        self.assertIn(cleaned, terms[exposure], (exposure, field, value))
            values = entry.get("excluded") if isinstance(entry, dict) else None
            if isinstance(values, list):
                for value in values:
                    self.assertIn(
                        monthly.clean_search_term(value),
                        excluded[exposure],
                        (exposure, "excluded", value),
                    )

    def test_vocabulary_supersession_record_is_digest_bound(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            record = {
                "schema_version": 1,
                "old_query_fingerprint": "a" * 64,
                "new_query_fingerprint": "b" * 64,
                "carried_completed_query_count": 10,
            }
            record["record_digest"] = (
                monthly.vocabulary_supersession_record_digest(record)
            )
            monthly.save_json(
                output / "discovery_vocabulary_supersession.json", record
            )
            summary = {
                "manifest_file": "discovery_vocabulary_supersession.json",
                "old_query_fingerprint": "a" * 64,
                "new_query_fingerprint": "b" * 64,
                "record_digest": record["record_digest"],
            }
            self.assertEqual(
                monthly.validated_vocabulary_supersession(
                    output, summary, query_fingerprint="b" * 64
                ),
                summary,
            )
            record["carried_completed_query_count"] = 9
            monthly.save_json(
                output / "discovery_vocabulary_supersession.json", record
            )
            with self.assertRaisesRegex(RuntimeError, "tampered"):
                monthly.validated_vocabulary_supersession(
                    output, summary, query_fingerprint="b" * 64
                )

    def test_additional_catalog_can_guard_a_broad_canonical(self):
        catalog = monthly._normalise_additional_catalog(
            {
                "NAD+": {
                    "core": ["NAD+ supplement"],
                    "guarded": ["NAD+"],
                    "include_canonical_in_search": False,
                    "include_guarded_in_search": False,
                }
            }
        )
        terms = monthly.exposure_terms_from_catalog(catalog)["NAD+"]
        self.assertNotIn("NAD+", terms)
        self.assertIn("NAD+ supplement", terms)

    def test_guarded_terms_are_discovered_except_for_explicit_opt_out(self):
        terms = monthly.exposure_terms_from_catalog(
            monthly.additional_exposure_catalog()
        )
        self.assertIn("DHA", terms["Docosahexaenoic acid"])
        self.assertIn("EPA", terms["Eicosapentaenoic acid"])
        self.assertIn("protein intake", terms["Dietary protein intake"])
        self.assertNotIn("NAD+", terms["NAD+"])
        self.assertNotIn("NAD", terms["NAD+"])
        self.assertIn("DASH eating plan", terms["DASH diet"])

    def test_additional_catalog_union_is_complete_and_collision_checked(self):
        catalog = monthly.additional_exposure_catalog()
        self.assertEqual(len(catalog), 215)
        self.assertIn("DASH diet", catalog)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "additionalExposure.json"
            second = root / "additionalExposureV2.json"
            first.write_text(json.dumps({"DASH diet": {}}), encoding="utf-8")
            second.write_text(json.dumps({"dash DIET": {}}), encoding="utf-8")
            with patch.object(
                monthly, "ADDITIONAL_EXPOSURES_FILE", first
            ), patch.object(
                monthly, "ADDITIONAL_EXPOSURES_V2_FILE", second
            ):
                with self.assertRaisesRegex(ValueError, "duplicate canonical"):
                    monthly.additional_exposure_catalog()

    def test_revision_manifest_selects_modified_current_sets(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "revision.json"
            path.write_text(
                json.dumps(
                    {
                        "sets": {
                            "alias_expanded_existing": ["Vitamin B3"],
                            "alias_narrowed_or_reclassified": ["Fish oil"],
                            "new_in_modified_synonyms": ["Vitamin K1"],
                        }
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                monthly.revision_scope_names(path),
                {"vitamin b3", "vitamin k1"},
            )
            self.assertEqual(
                monthly.reclassification_review_names(path),
                {"fish oil"},
            )

    def test_post_sol_wald_can_avoid_full_text_but_ambiguity_cannot(self):
        extraction = {
            "effect_size": 0.8,
            "effect_type": "RR",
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
            "total_n": 1000,
            "cases": 100,
            "comparison_type": "highest versus lowest",
            "comparison_direction": "higher_vs_lower",
            "comparison_group": "highest",
            "reference_group": "lowest",
            "adjusted_model": "multivariable-adjusted",
            "design": "cohort",
            "needs_inversion": False,
        }
        extraction = monthly.normalize_and_apply_inversion(extraction)
        item = {"extraction": extraction}
        self.assertTrue(monthly.add_wald_confidence_interval(item))
        self.assertFalse(
            monthly.requires_full_text(
                "INCLUDE", extraction, {"grade": "Moderate"}, True, False
            )
        )
        self.assertTrue(
            monthly.requires_full_text(
                "INCLUDE", extraction, {"grade": "Moderate"}, True, True
            )
        )

    def test_invalid_quantitative_fields_trigger_full_text(self):
        extraction = {
            "effect_size": 0.8,
            "effect_type": "RR",
            "ci_lower": 0.9,
            "ci_upper": 0.7,
            "p_value": 0.03,
            "total_n": 100,
            "cases": 101,
            "comparison_type": "highest versus lowest",
            "design": "cohort",
        }
        issues = monthly.important_missing_fields(extraction)
        self.assertIn("ci_lower", issues)
        self.assertIn("ci_upper", issues)
        self.assertIn("cases", issues)
        self.assertTrue(
            monthly.requires_full_text(
                "INCLUDE", extraction, {"grade": "Good"}, True, False
            )
        )

    def test_hierarchy_is_annotated_after_direct_screening(self):
        results = [
            {
                "context_id": "1|Vitamin K1|Colorectal cancer",
                "pmid": "1",
                "exposure": "Vitamin K1",
                "cancer": "Colorectal cancer",
                "full_text_status": "INCLUDE_META",
                "extraction": {
                    "effect_type": "RR",
                    "effect_size": 0.9,
                    "comparison_type": "high versus low",
                    "design": "cohort",
                },
            }
        ]
        with tempfile.TemporaryDirectory() as temporary:
            packet = monthly.annotate_hierarchy_memberships(
                results, Path(temporary)
            )
        self.assertEqual(results[0]["direct_exposure"], "Vitamin K1")
        self.assertEqual(
            results[0]["inherited_exposure_memberships"], ["Vitamin K"]
        )
        self.assertEqual(len(packet["records"]), 1)

    def test_mead_acid_explicit_pufa_overrides_transitive_mufa(self):
        self.assertEqual(
            monthly.hierarchy_ancestors("Mead acid"),
            ["Omega-9 fatty acids", "Polyunsaturated fat (PUFA)"],
        )

    def test_parent_contexts_are_omitted_with_per_context_reason(self):
        contexts = {
            "1": {
                ("Mead acid", "Colorectal cancer"),
                ("Omega-9 fatty acids", "Colorectal cancer"),
                ("Polyunsaturated fat (PUFA)", "Colorectal cancer"),
                ("Monounsaturated fat (MUFA)", "Colorectal cancer"),
            },
            "2": {("Polyunsaturated fat (PUFA)", "Colorectal cancer")},
        }
        records = monthly.dedupe_parent_search_contexts(contexts)
        self.assertEqual(len(records), 2)
        self.assertEqual(
            contexts["1"],
            {
                ("Mead acid", "Colorectal cancer"),
                ("Monounsaturated fat (MUFA)", "Colorectal cancer"),
            },
        )
        self.assertEqual(
            contexts["2"],
            {("Polyunsaturated fat (PUFA)", "Colorectal cancer")},
        )
        self.assertTrue(all(record["reason"] for record in records))
        self.assertTrue(all(record["child_contexts"] for record in records))

    def test_exclusion_reason_is_context_specific(self):
        reason = monthly.context_specific_exclusion_reason(
            "The article is a review.", "PQQ", "Colorectal cancer"
        )
        self.assertIn("PQQ", reason)
        self.assertIn("incident Colorectal cancer", reason)
        with self.assertRaises(ValueError):
            monthly.context_specific_exclusion_reason("", "PQQ", "Colorectal cancer")


if __name__ == "__main__":
    unittest.main()
