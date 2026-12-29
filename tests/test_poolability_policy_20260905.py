import copy
import math
import unittest
from scripts import poolability_policy as policy
from scripts import monthly_evidence_update as contract


class ApprovedPoolabilityPolicyTests(unittest.TestCase):
    def norm(self, row):
        return contract.normalize_effective_extraction(row)

    def poolable(self, row, grade="Good"):
        return contract.is_poolable(row, {"grade": grade})

    def test_optional_metadata_and_cases_are_not_gates(self):
        row = self.norm({"effect_type": "RR", "effect_size": 1.4, "ci_lower": 1.1, "ci_upper": 1.8, "total_n": 1200})
        self.assertTrue(self.poolable(row))
        self.assertIsNone(row["cases"])
        self.assertTrue(row["comparison_direction_imputed"])
        self.assertTrue(row["ci_level_imputed"])
        self.assertTrue(self.poolable({**row, "total_n": None}))
        self.assertFalse(self.poolable(row, "Fair"))

    def test_ci_only_ratio_midpoint(self):
        row = self.norm({"effect_type": "aHR", "ci_lower": .5, "ci_upper": 2, "total_n": 1000})
        self.assertAlmostEqual(row["effect_size"], 1)
        self.assertEqual(row["effect_type"], "HR")
        self.assertTrue(row["effect_adjusted"])
        self.assertTrue(row["effect_size_imputed"])
        self.assertTrue(self.poolable(row))

    def test_ci_only_log_midpoint_is_exponentiated(self):
        row = self.norm({"effect_type": "OR", "ci_lower": math.log(.8), "ci_upper": math.log(1.8), "ci_scale": "log", "total_n": 1000})
        self.assertAlmostEqual(row["effect_size"], 1.2)
        self.assertAlmostEqual(row["ci_lower"], .8)
        self.assertAlmostEqual(row["ci_upper"], 1.8)
        self.assertTrue(self.poolable(row))

    def test_exact_p_only_requires_verified_wald_provenance(self):
        raw = {"effect_type": "ARR", "effect_size": 1.4, "p_value": .02, "total_n": 500}
        self.assertFalse(self.poolable(self.norm(raw)))
        row = self.norm(dict(raw, p_value_provenance=dict(exact=True, two_sided=True,
            same_estimate=True, same_model=True, same_stratum=True, test="Wald")))
        self.assertTrue(self.poolable(row))
        self.assertLess(row["ci_lower"], 1.4)
        self.assertGreater(row["ci_upper"], 1.4)

    def test_bounded_trend_or_one_sided_p_is_not_exact(self):
        for patch in ({"p_value": "<0.05"}, {"p_value": .05, "p_value_relation": "less_than"}, {"p_value": .05, "p_value_reported_as": "p trend"}, {"p_value": .05, "p_value_provenance": {"test": "one-sided"}}):
            with self.subTest(patch=patch):
                row = self.norm({"effect_type": "RR", "effect_size": 1.4, "total_n": 500, **patch})
                self.assertIsNone(row["ci_lower"])
                self.assertFalse(self.poolable(row))

    def test_ci_suffices_when_optional_p_is_a_bound(self):
        row = self.norm({"effect_type": "RR", "effect_size": 1.4, "ci_lower": 1.1, "ci_upper": 1.8, "p_value": "<0.05", "total_n": 1200})
        self.assertTrue(self.poolable(row))

    def test_not_a_ratio_and_invalid_ci_stay_unpoolable(self):
        self.assertFalse(self.poolable({"effect_type": "SMD", "effect_size": .4, "ci_lower": .1, "ci_upper": .8, "total_n": 1200}))
        self.assertFalse(self.poolable({"effect_type": "RR", "effect_size": 1.4, "ci_lower": 1.8, "ci_upper": 1.1, "total_n": 1200}))

    def test_raw_source_unchanged_and_effective_idempotent(self):
        raw = {"effect_type": "aOR", "ci_lower": .8, "ci_upper": 1.8, "total_n": 1000}
        before = copy.deepcopy(raw)
        effective = self.norm(raw)
        self.assertEqual(raw, before)
        self.assertEqual(self.norm(effective), effective)

    def test_adjusted_preference_requires_same_estimand(self):
        common = {"pmid": "1", "exposure": "Coffee", "cancer": "Cancer", "comparison_type": "Q4 versus Q1", "total_n": 500}
        crude = {**common, "effect_type": "RR", "effect_size": 1.3}
        adjusted = {**common, "effect_type": "aRR", "effect_size": 1.2}
        another = {**common, "comparison_type": "per cup", "effect_type": "RR", "effect_size": 1.1}
        selected = policy.prefer_adjusted([crude, adjusted, another])
        self.assertEqual(selected, [adjusted, another])

    def test_resume_preserves_accepted_reviews_and_scientific_conflicts(self):
        from scripts import run_claude_gemini_parallel_review as review
        sources = []
        for cid in ("accepted", "solved", "still_missing", "conflict"):
            ext = {"effect_type": "RR", "effect_size": 1.4, "ci_lower": 1.1, "ci_upper": 1.8, "total_n": None if cid == "still_missing" else 500}
            if cid == "still_missing":
                ext["ci_upper"] = None
            sources.append({"context_id": cid, "pmid": "1", "pmcid": "PMC1", "exposure": "Coffee", "cancer": "Colorectal cancer", "outcome": "Incidence", "eligibility": "INCLUDE", "full_text_eligible": True, "extraction": ext, "jbi": {"grade": "Good"}})
        r2 = {"results": sources}
        saved = {**sources[0], "source_claude_r2_context_digest": review.stable_digest(sources[0])}
        packet = {**review._r3_lineage(r2, sources), "results": [saved]}
        gated, lineage, accepted, bypassed = review.policy_r3_resume_view(r2, sources, packet, protected_context_ids={"conflict"})
        self.assertEqual(accepted, {"accepted": saved})
        self.assertEqual(set(gated), {"accepted", "still_missing", "conflict"})
        self.assertEqual(bypassed, ["solved"])


if __name__ == "__main__":
    unittest.main()
