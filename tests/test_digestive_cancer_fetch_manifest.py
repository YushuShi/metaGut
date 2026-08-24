import unittest

from digestive_cancer_config import (
    baseline_risk_for_disease,
    digestive_cancer_fetch_manifest,
    digestive_cancer_queries,
    disease_scope_values,
)


class DigestiveCancerFetchManifestTests(unittest.TestCase):
    def test_manifest_preserves_all_canonical_scopes_and_generated_queries(self):
        manifest = digestive_cancer_fetch_manifest()
        queries = digestive_cancer_queries()

        self.assertEqual(len(manifest), 23)
        self.assertEqual(
            [record["canonical_scope"] for record in manifest],
            disease_scope_values(),
        )
        self.assertEqual(list(queries), disease_scope_values())

        for record in manifest:
            scope = record["canonical_scope"]
            with self.subTest(scope=scope):
                self.assertTrue(record["generic_name"])
                self.assertIsInstance(record["aliases"], list)
                self.assertTrue(record["search_phrases"])
                self.assertTrue(record["query"])
                self.assertEqual(record["query"], queries[scope])
                self.assertGreater(record["lifetime_risk_percent"], 0)
                self.assertAlmostEqual(
                    record["lifetime_risk_proportion"],
                    record["lifetime_risk_percent"] / 100.0,
                )
                self.assertAlmostEqual(
                    record["lifetime_risk_proportion"],
                    baseline_risk_for_disease(scope),
                )

    def test_stomach_family_exposes_generic_alias_and_subcategory(self):
        by_scope = {
            record["canonical_scope"]: record
            for record in digestive_cancer_fetch_manifest()
        }

        stomach = by_scope["Stomach cancer"]
        self.assertEqual(stomach["generic_name"], "Stomach cancer")
        self.assertIn("gastric cancer", stomach["aliases"])
        self.assertIsNone(stomach["subcategory"])
        self.assertEqual(stomach["mesh"], "Stomach Neoplasms")
        self.assertEqual(stomach["lifetime_risk_percent"], 0.8)
        self.assertEqual(stomach["lifetime_risk_proportion"], 0.008)
        self.assertIn('"gastric cancer"[Title/Abstract]', stomach["query"])

        adenocarcinoma = by_scope["Stomach adenocarcinoma"]
        self.assertEqual(adenocarcinoma["generic_name"], "Stomach cancer")
        self.assertEqual(
            adenocarcinoma["subcategory"], "Stomach adenocarcinoma"
        )
        self.assertIn("gastric adenocarcinoma", adenocarcinoma["aliases"])
        self.assertIsNone(adenocarcinoma["mesh"])
        self.assertEqual(adenocarcinoma["lifetime_risk_percent"], 0.74)
        self.assertEqual(adenocarcinoma["lifetime_risk_proportion"], 0.0074)


if __name__ == "__main__":
    unittest.main()
