import copy
import unittest

from scripts import relaxed_poolability, screening_contract as contract


class TrendCIInversionTests(unittest.TestCase):
    def estimate(self):
        return {
            "effect_type": "RR", "effect_size": 1.2,
            "ci_lower": None, "ci_upper": None, "p_value": .04,
            "p_value_provenance": dict(test="Wald", exact=True, two_sided=True,
                                       same_estimate=True, same_model=True, same_stratum=True),
            "total_n": 1000, "cases": 100,
            "comparison_type": "lowest versus highest exposure",
            "comparison_direction": "lower_vs_higher",
            "comparison_group": "lowest", "reference_group": "highest",
            "unit": None, "scale": "ratio", "adjusted_model": "fully adjusted",
            "adjusted_covariates": [], "subgroup": "all", "stratum": "overall",
            "needs_inversion": True,
        }

    def with_late_excerpt(self):
        raw = self.estimate()
        relaxed_poolability.complete(raw)
        row = contract.normalize_and_apply_inversion(raw)
        row["p_value_context"] = {"saved_effect_excerpt": "P for trend=.04"}
        return row

    def test_late_excerpt_retracts_uncertainty_without_reinversion(self):
        row = self.with_late_excerpt()
        receipt = copy.deepcopy(row["inversion_provenance"])
        fixed = contract.normalize_and_apply_inversion(row)
        self.assertIsNone(fixed["ci_lower"])
        self.assertIsNone(fixed["ci_upper"])
        self.assertIsNone(fixed["standard_error"])
        self.assertEqual(fixed["effect_size"], 1 / 1.2)
        self.assertEqual(fixed["p_value"], .04)
        self.assertEqual(fixed["inversion_provenance"], receipt)
        self.assertEqual(fixed["estimate_bundle_digest"], contract.estimate_bundle_digest(fixed))
        self.assertEqual(contract.normalize_and_apply_inversion(fixed), fixed)

    def test_policy_retraction_before_contract_remains_valid(self):
        row = self.with_late_excerpt()
        relaxed_poolability.complete(row)
        fixed = contract.normalize_and_apply_inversion(row)
        self.assertIsNone(fixed["ci_lower"])
        self.assertEqual(fixed["effect_size"], 1 / 1.2)

    def test_correction_receipt_cannot_authorize_changed_effect(self):
        row = contract.normalize_and_apply_inversion(self.with_late_excerpt())
        row["effect_size"] = .99
        with self.assertRaises(ValueError):
            contract.normalize_and_apply_inversion(row)

    def test_correction_receipt_cannot_authorize_changed_removed_value(self):
        row = contract.normalize_and_apply_inversion(self.with_late_excerpt())
        row["p_value_ci_retraction"]["removed"]["ci_lower"] = .8
        with self.assertRaises(ValueError):
            contract.normalize_and_apply_inversion(row)

    def test_correction_requires_saved_evidence(self):
        row = contract.normalize_and_apply_inversion(self.with_late_excerpt())
        row.pop("p_value_context")
        with self.assertRaises(ValueError):
            contract.normalize_and_apply_inversion(row)

    def test_retraction_of_projection_aliases_also_replays(self):
        row = self.with_late_excerpt()
        row["Original Lower CI"] = row["ci_lower"]
        row["Original Upper CI"] = row["ci_upper"]
        row["ci_source_p_value_role"] = "target contrast"
        fixed = contract.normalize_and_apply_inversion(row)
        self.assertIsNone(fixed["Original Lower CI"])
        self.assertEqual(contract.normalize_and_apply_inversion(fixed), fixed)

    def test_receipt_cannot_clear_arbitrary_fields(self):
        row = contract.normalize_and_apply_inversion(self.with_late_excerpt())
        row["p_value_ci_retraction"]["removed"]["unrelated"] = "old value"
        with self.assertRaises(ValueError):
            contract.normalize_and_apply_inversion(row)

    def test_retraction_of_projection_aliases_also_replays(self):
        row = self.with_late_excerpt()
        row["Original Lower CI"] = row["ci_lower"]
        row["Original Upper CI"] = row["ci_upper"]
        row["ci_source_p_value_role"] = "target contrast"
        fixed = contract.normalize_and_apply_inversion(row)
        self.assertIsNone(fixed["Original Lower CI"])
        self.assertEqual(contract.normalize_and_apply_inversion(fixed), fixed)

    def test_receipt_cannot_clear_arbitrary_fields(self):
        row = contract.normalize_and_apply_inversion(self.with_late_excerpt())
        row["p_value_ci_retraction"]["removed"]["unrelated"] = "old value"
        with self.assertRaises(ValueError):
            contract.normalize_and_apply_inversion(row)

    def test_reported_interval_survives_trend_excerpt(self):
        row = self.estimate()
        row.update(ci_lower=1.01, ci_upper=1.4,
                   p_value_context={"effect": "P for trend=.04"})
        fixed = contract.normalize_and_apply_inversion(row)
        self.assertAlmostEqual(fixed["ci_lower"], 1 / 1.4)
        self.assertAlmostEqual(fixed["ci_upper"], 1 / 1.01)
        self.assertEqual(contract.normalize_and_apply_inversion(fixed), fixed)



if __name__ == "__main__":
    unittest.main()
