import json
import re
import unittest
from pathlib import Path

from digestive_cancer_config import disease_scope_values


ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "static" / "i18n-translations.json"
EXPOSURES_PATH = ROOT / "static" / "exposures.json"
ADDITIONAL_V2_PATH = ROOT / "data" / "additionalExposureV2.json"
EXPECTED_LOCALES = {"zh-CN", "es", "fr"}


class MultiLanguageCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))

    def test_catalog_shape_is_complete_and_templates_preserve_variables(self):
        self.assertGreaterEqual(len(self.catalog), 650)
        self.assertEqual(list(self.catalog), sorted(self.catalog))

        for source, translations in self.catalog.items():
            with self.subTest(source=source):
                self.assertEqual(set(translations), EXPECTED_LOCALES)
                self.assertTrue(all(value.strip() for value in translations.values()))

                source_variables = sorted(
                    re.findall(r"\{([A-Za-z0-9_]+)\}", source)
                )
                for locale, translated in translations.items():
                    translated_variables = sorted(
                        re.findall(r"\{([A-Za-z0-9_]+)\}", translated)
                    )
                    self.assertEqual(
                        translated_variables,
                        source_variables,
                        f"{source!r} ({locale})",
                    )

        for token in (
            "MetaGut",
            "RR",
            "OR",
            "HR",
            "ARR",
            "CI",
            "PI",
            "I²",
            "τ²",
            "JBI",
            "LLM",
            "PubMed",
        ):
            token_pattern = re.compile(
                rf"(?<![A-Za-z]){re.escape(token)}(?![A-Za-z])"
            )
            for source, translations in self.catalog.items():
                if token_pattern.search(source):
                    self.assertTrue(
                        all(token in value for value in translations.values()),
                        f"{source!r} must preserve {token}",
                    )

    def test_every_canonical_exposure_has_all_translations(self):
        exposures = json.loads(EXPOSURES_PATH.read_text(encoding="utf-8"))

        self.assertEqual(len(exposures), 232)
        self.assertEqual(len(exposures), len(set(exposures)))
        self.assertNotIn("Diet pills", exposures)
        self.assertNotIn("Diet pills", self.catalog)
        self.assertFalse([name for name in exposures if name not in self.catalog])
        for name in exposures:
            self.assertEqual(set(self.catalog[name]), EXPECTED_LOCALES)

        self.assertEqual(self.catalog["Vitamin A"]["zh-CN"], "维生素 A")
        self.assertEqual(self.catalog["Green tea"]["es"], "Té verde")
        self.assertEqual(self.catalog["Yogurt"]["fr"], "Yaourt")

    def test_additional_v2_exposures_have_native_translations(self):
        additional_v2 = json.loads(
            ADDITIONAL_V2_PATH.read_text(encoding="utf-8")
        )

        self.assertEqual(len(additional_v2), 29)
        self.assertNotIn("Diet pills", additional_v2)
        self.assertFalse([name for name in additional_v2 if name not in self.catalog])
        for name in additional_v2:
            self.assertEqual(set(self.catalog[name]), EXPECTED_LOCALES, name)
            self.assertTrue(
                all(value.strip() for value in self.catalog[name].values()),
                name,
            )

    def test_every_digestive_disease_scope_has_all_translations(self):
        scopes = disease_scope_values()

        self.assertEqual(len(scopes), 23)
        self.assertEqual(len(scopes), len(set(scopes)))
        self.assertFalse([scope for scope in scopes if scope not in self.catalog])
        for scope in scopes:
            self.assertEqual(set(self.catalog[scope]), EXPECTED_LOCALES)

        self.assertEqual(self.catalog["Esophagus cancer"]["zh-CN"], "食管癌")
        self.assertEqual(
            self.catalog["Gastroesophageal junction adenocarcinoma"]["es"],
            "Adenocarcinoma de la unión gastroesofágica",
        )
        self.assertEqual(
            self.catalog["Pancreatic ductal adenocarcinoma"]["fr"],
            "Adénocarcinome canalaire du pancréas",
        )

    def test_analysis_runtime_and_export_vocabulary_is_covered(self):
        required_sources = {
            "Forest Plot",
            "Extracted Studies",
            "Meta-Analysis Result",
            "Publication Bias (Funnel Plot)",
            "Required Sample Size to Detect Pooled RR",
            "Enter baseline incidence",
            "{power}% power",
            "({count} per group)",
            "No interpretation available.",
            "Egger’s test was not performed because fewer than 10 studies were available. With a small number of studies, the test generally has insufficient power to reliably detect funnel plot asymmetry.",
            "Egger’s test could not be reliably estimated for this meta-analysis.",
            "Egger’s test indicates significant funnel plot asymmetry (p={p}) for the meta-analysis of {exposure} and {disease}. This finding suggests the presence of small-study effects, which may arise from publication bias or other sources of heterogeneity related to study size. The pooled estimate should therefore be interpreted with appropriate caution.",
            "Egger’s test does not indicate significant funnel plot asymmetry (p={p}) for the meta-analysis of {exposure} and {disease}. There is no statistical evidence of small-study effects based on this test, although the absence of significance does not rule out publication bias.",
            "Insufficient studies to perform formal publication bias testing.",
            "Egger's test indicates no significant funnel plot asymmetry (p={p}). The distribution of studies appears symmetric, suggesting a lower risk of publication bias.",
            "The pooled analysis of {count} studies yielded an overall effect size of {estimate} (95% CI: {low}–{high}), suggesting that {exposure} is associated with a {direction} of {disease}. However, this association should be interpreted with caution, as there was {heterogeneity} (I² = {i2}%), {implication}.",
            "Update Analysis",
            "Export",
            "No studies to export.",
            "Row",
            "Selected",
            "Study",
            "PMID",
            "PMCID",
            "Effect Type",
            "Effect Size",
            "Sample Size",
            "Quality Score",
            "Ethnicity",
            "Mixed",
            "PMC ID",
            "Full Text Link",
            "Related — screened separately:",
            "Excluded:",
            "Design:",
            "est. {count}",
            "N/A (RR=1.0)",
            "Please enter both disease and exposure.",
            "Please select at least one study.",
            "Failed to update analysis.",
            "JBI Assessment:",
            "Yes",
            "No",
            "Unclear",
            "N/A",
            "Good",
            "Moderate",
            "Fair",
            "Poor",
            "increased odds",
            "decreased odds",
            "increased hazard",
            "decreased hazard",
            "increased risk",
            "decreased risk",
            "higher odds",
            "lower odds",
            "higher hazard",
            "lower hazard",
            "higher risk",
            "lower risk",
            "low between-study heterogeneity",
            "moderate between-study heterogeneity",
            "substantial between-study heterogeneity",
            "very high between-study heterogeneity",
            "low heterogeneity",
            "moderate heterogeneity",
            "substantial heterogeneity",
            "very high heterogeneity",
            "indicating consistent findings across the included studies",
            "suggesting some variability in the results across studies",
            "reflecting considerable variability across studies",
            "reflecting highly inconsistent results across studies",
            "positive",
            "inverse",
            "Lower CI",
            "Upper CI",
            "Estimated Cases",
            "VERIFY",
            "Exclusion Flags",
            "Article",
            "Comparison",
            "Design",
            "Timing",
            "Continent",
            "Exposure Measurement",
            "Journal",
            "Year",
            "Link",
            "The pooled analysis of {count} studies yielded an overall effect size of {estimate} (95% CI: {low}–{high}), suggesting that {exposure} is associated with a {direction} of {disease}. These findings were supported by {heterogeneity} (I² = {i2}%), {implication}.",
        }

        self.assertFalse(required_sources - self.catalog.keys())
        for source in required_sources:
            self.assertEqual(set(self.catalog[source]), EXPECTED_LOCALES)

        self.assertEqual(self.catalog["Forest Plot"]["es"], "Diagrama de bosque")
        self.assertEqual(
            self.catalog["Publication Bias (Funnel Plot)"]["fr"],
            "Biais de publication (graphique en entonnoir)",
        )
        self.assertEqual(self.catalog["Export"]["zh-CN"], "导出")

    def test_every_direct_runtime_translation_call_is_catalogued(self):
        script = (ROOT / "static/script.js").read_text(encoding="utf-8")
        literal_calls = re.findall(
            r"uiText\(\s*(['\"])(.*?)\1",
            script,
            flags=re.DOTALL,
        )
        runtime_sources = {
            " ".join(source.split()) for _, source in literal_calls
        }

        self.assertGreaterEqual(len(runtime_sources), 60)
        self.assertFalse(runtime_sources - self.catalog.keys())

    def test_literal_pubmed_query_pills_are_excluded_from_translation(self):
        index = (ROOT / "templates/index.html").read_text(encoding="utf-8")

        self.assertRegex(
            index,
            r'id="synonyms-pills"[^>]*class="[^"]*notranslate[^"]*"'
            r'[^>]*translate="no"',
        )
        self.assertIn("🔎 Search terms used in PubMed query", self.catalog)

    def test_author_article_and_journal_metadata_are_not_translated(self):
        script = (ROOT / "static/script.js").read_text(encoding="utf-8")

        self.assertRegex(
            script,
            r'<a[^>]*class="notranslate" translate="no"[^>]*>'
            r'[\s\S]*?study\.Study\.split',
        )
        self.assertRegex(
            script,
            r'<td class="notranslate" translate="no"[^>]*>'
            r'\$\{study\.Reference',
        )
        self.assertRegex(
            script,
            r'<td class="notranslate" translate="no"[^>]*>'
            r'\$\{study\.Journal',
        )


if __name__ == "__main__":
    unittest.main()
