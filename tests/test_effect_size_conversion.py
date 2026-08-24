import unittest

import pandas as pd

import meta_analysis
from digestive_cancer_config import baseline_risk_for_disease


class EffectSizeConversionTests(unittest.TestCase):
    def test_effect_type_normalization_handles_case_and_whitespace(self):
        cases = {
            " irr ": "IRR",
            " incidence   rate ratio ": "IRR",
            " risk ratio ": "RR",
            " relative risk ": "RR",
            " odds ratio ": "OR",
            " hazard ratio ": "HR",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(meta_analysis.normalize_effect_type(raw), expected)

    def test_or_estimate_and_ci_use_exact_subtype_lifetime_risk(self):
        disease = "Distal extrahepatic cholangiocarcinoma"
        baseline = baseline_risk_for_disease(disease)
        self.assertEqual(baseline, 0.00037)

        for value in (1.8, 1.2, 2.5):
            with self.subTest(value=value):
                expected = value / (1 - baseline + baseline * value)
                converted = meta_analysis.convert_effect_to_rr(
                    value, " odds   ratio ", disease
                )
                self.assertAlmostEqual(converted, expected, places=14)

        broad_conversion = meta_analysis.convert_effect_to_rr(
            1.8, "OR", "Liver and intrahepatic bile duct cancer"
        )
        subtype_conversion = meta_analysis.convert_effect_to_rr(1.8, "OR", disease)
        self.assertNotEqual(broad_conversion, subtype_conversion)

    def test_hr_estimate_and_ci_use_exact_subtype_lifetime_risk(self):
        disease = "Pancreatic ductal adenocarcinoma"
        baseline = baseline_risk_for_disease(disease)
        self.assertAlmostEqual(baseline, 0.0153)

        for value in (1.4, 1.05, 1.9):
            with self.subTest(value=value):
                expected = (1 - (1 - baseline) ** value) / baseline
                converted = meta_analysis.convert_effect_to_rr(
                    value, " hazard ratio ", disease
                )
                self.assertAlmostEqual(converted, expected, places=14)

    def test_rr_and_irr_are_identity_conversions(self):
        disease = "Stomach adenocarcinoma"
        for effect_type in (
            "RR",
            " rr ",
            "IRR",
            " irr ",
            " incidence rate ratio ",
        ):
            with self.subTest(effect_type=effect_type):
                self.assertEqual(
                    meta_analysis.convert_effect_to_rr(0.73, effect_type, disease),
                    0.73,
                )

    def test_unsupported_breast_scope_has_no_fallback(self):
        self.assertIsNone(baseline_risk_for_disease("Breast cancer"))
        with self.assertRaisesRegex(
            ValueError, "Unsupported digestive cancer scope: Breast cancer"
        ):
            meta_analysis.convert_effect_to_rr(1.5, "OR", "Breast cancer")

    def test_unsupported_effect_measure_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unsupported effect type"):
            meta_analysis.convert_effect_to_rr(1.5, "SMD", "Stomach cancer")

    def test_analysis_returns_auditable_conversion_metadata(self):
        disease = "Stomach adenocarcinoma"
        study = {
            "Study": "Example et al. (2025) [PMID: 1]",
            "PMID": "1",
            "Reference": "Tomato intake and gastric adenocarcinoma risk",
            "Design": "Prospective cohort",
            "Effect Size": 1.4,
            "Lower CI": 1.1,
            "Upper CI": 1.8,
            "Effect Type": " or ",
            "SE": 0.1,
            "Sample Size": 1000,
            "Cases": 50,
        }
        result = meta_analysis.perform_meta_analysis(
            pd.DataFrame([study]),
            disease,
            "Tomato",
            df_all=pd.DataFrame([study]),
            generate_plots=False,
        )

        self.assertTrue(result["success"])
        metadata = result["effect_size_conversion"]
        self.assertEqual(metadata["disease_scope"], disease)
        self.assertEqual(metadata["target_measure"], "RR")
        self.assertAlmostEqual(metadata["baseline_lifetime_risk"], 0.0074)
        self.assertAlmostEqual(metadata["baseline_lifetime_risk_percent"], 0.74)
        self.assertEqual(metadata["irr_treatment"], "IRR is treated as RR")


if __name__ == "__main__":
    unittest.main()
