import inspect
import json
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path

import pandas as pd

import app as web_app
import meta_analysis
from nonmalignant_disease_config import NEW_DISEASES
from scripts import monthly_evidence_update
from digestive_cancer_config import (
    baseline_risk_for_disease,
    digestive_cancer_queries,
    disease_scope_values,
    get_disease_alias,
)


REPO_ROOT = Path(__file__).resolve().parents[1]


class DigestiveScopeTests(unittest.TestCase):
    def test_csv_config_and_api_expose_the_same_hierarchy(self):
        expected = disease_scope_values()
        self.assertEqual(len(expected), 23)

        response = web_app.app.test_client().get("/api/disease-scopes")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        scopes = payload["scopes"]
        flattened = []
        for scope in scopes:
            flattened.append(scope["value"])
            flattened.extend(child["value"] for child in scope["children"])

        self.assertEqual(len(scopes), 15)
        self.assertEqual(sum(bool(scope["children"]) for scope in scopes), 6)
        self.assertEqual(flattened, expected + list(NEW_DISEASES))
        self.assertEqual(payload["parent_incidence_method"], "explicit_csv_parent_row")

    def test_every_scope_has_a_pubmed_alias_and_explicit_baseline(self):
        queries = digestive_cancer_queries()
        self.assertEqual(list(queries), disease_scope_values())
        for disease in disease_scope_values():
            self.assertTrue(get_disease_alias(disease)["query"])
            self.assertIsNotNone(baseline_risk_for_disease(disease))

        self.assertAlmostEqual(baseline_risk_for_disease("Esophagus cancer"), 0.005)
        self.assertAlmostEqual(baseline_risk_for_disease("Colorectal cancer"), 0.0395)
        self.assertAlmostEqual(
            baseline_risk_for_disease("Pancreatic ductal adenocarcinoma"),
            0.0153,
        )

    def test_aliases_cover_common_digestive_names(self):
        self.assertTrue(
            meta_analysis.is_disease_relevant(
                "Coffee consumption and gastric cancer incidence",
                "Stomach cancer",
            )
        )
        self.assertTrue(
            meta_analysis.is_disease_relevant(
                "Diet and oesophageal carcinoma risk",
                "Esophagus cancer",
            )
        )
        self.assertFalse(
            meta_analysis.is_disease_relevant(
                "Diet and pancreatic cancer risk",
                "Stomach cancer",
            )
        )

    def test_online_analysis_rejects_non_digestive_scopes_before_search(self):
        self.assertEqual(
            meta_analysis.get_analysis_data("Breast cancer", "Coffee"),
            {"error": "Unsupported digestive cancer scope: Breast cancer"},
        )


class GeneticExclusionTests(unittest.TestCase):
    def test_mendelian_and_genetic_proxy_variants_are_detected(self):
        excluded_titles = (
            "A Mendelian randomisation analysis of vitamin D and colorectal cancer",
            "Genetically predicted selenium and liver cancer",
            "Instrumental variables for circulating folate and pancreatic cancer",
            "Two-sample MR using GWAS summary data",
        )
        for title in excluded_titles:
            with self.subTest(title=title):
                self.assertTrue(
                    meta_analysis.is_mendelian_randomization_study({"Reference": title})
                )

    def test_genotype_only_comparisons_are_detected(self):
        self.assertTrue(
            meta_analysis.is_genetic_focus_study(
                {
                    "Reference": "Folate and colon cancer",
                    "Comparison Type": "effect stratified by genotype",
                }
            )
        )
        self.assertTrue(
            meta_analysis.is_genetic_focus_study(
                {"Reference": "A gene-diet interaction in colorectal cancer"}
            )
        )

    def test_incidental_genetic_covariate_does_not_remove_a_cohort(self):
        conventional = {
            "Study": "Conventional cohort",
            "Reference": "Dietary fiber intake and colorectal cancer risk",
            "Design": "Prospective cohort",
            "Comparison Type": "Highest versus lowest intake",
            "extraction_supporting_text": {
                "effect_size": "Adjusted for age, family history, and genotype."
            },
        }
        self.assertFalse(meta_analysis.is_genetic_focus_study(conventional))

        frame = pd.DataFrame(
            [
                conventional,
                {
                    "Study": "MR study",
                    "Reference": "Genetically predicted fiber and colorectal cancer",
                    "Design": "Mendelian randomization",
                },
                {
                    "Study": "Interaction study",
                    "Reference": "Gene-diet interaction and colorectal cancer",
                    "Design": "Case-control",
                },
            ]
        )
        filtered = meta_analysis.filter_ineligible_study_designs(frame)
        self.assertEqual(filtered["Study"].tolist(), ["Conventional cohort"])

    def test_mr_is_removed_from_returned_and_pooled_frames(self):
        conventional = {
            "Study": "Conventional cohort",
            "Reference": "Dietary fiber intake and colorectal cancer risk",
            "Design": "Prospective cohort",
            "Effect Size": 0.80,
            "Lower CI": 0.70,
            "Upper CI": 0.92,
            "Effect Type": "RR",
            "SE": 0.07,
            "Sample Size": 10000,
            "Cases": 400,
        }
        mr_study = {
            **conventional,
            "Study": "MR study",
            "Reference": "Mendelian randomization of fiber and colorectal cancer",
            "Design": "Two-sample MR",
            "Effect Size": 0.60,
        }
        result = meta_analysis.perform_meta_analysis(
            pd.DataFrame([conventional]),
            "Colorectal cancer",
            "Fiber",
            df_all=pd.DataFrame([conventional, mr_study]),
            generate_plots=False,
        )
        self.assertTrue(result["success"])
        self.assertEqual([study["Study"] for study in result["studies"]], ["Conventional cohort"])

    def test_prompts_state_primary_digestive_and_genetic_exclusions(self):
        for function in (
            meta_analysis.extract_info_gemini,
            meta_analysis.extract_info_llm,
            meta_analysis.screen_article_relevance_llm,
        ):
            source = inspect.getsource(function)
            self.assertIn("primary digestive", source.casefold())
            self.assertRegex(source.casefold(), r"mendelian[- ]random")
            self.assertIn("genotype", source.casefold())
        for function in (meta_analysis.extract_info_gemini, meta_analysis.extract_info_llm):
            self.assertIn("NON-GENETIC", inspect.getsource(function))


class WebsiteScopeTests(unittest.TestCase):
    def test_website_copy_is_digestive_only_and_theme_is_navy(self):
        website_text = "\n".join(
            (REPO_ROOT / relative).read_text(encoding="utf-8")
            for relative in (
                "templates/index.html",
                "templates/about.html",
                "templates/summary.html",
                "static/i18n.js",
                "static/script.js",
            )
        )
        self.assertIn("digestive", website_text.casefold())
        self.assertNotRegex(
            website_text.casefold(),
            r"\b(?:breast|ovarian|uterine|endometrial|cervical)\b",
        )

        styles = (REPO_ROOT / "static/style.css").read_text(encoding="utf-8")
        self.assertIn("--primary: #0b2a4a;", styles)
        self.assertIn("--primary-rgb: 11, 42, 74;", styles)
        self.assertNotIn("#1565c0", styles.casefold())

    def test_summary_route_has_hierarchy_plots_and_workbook_download(self):
        client = web_app.app.test_client()
        response = client.get("/summary")
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn("All eligible nutritional evidence", page)
        self.assertIn("Heterogeneity assessment", page)
        self.assertIn('value="Colorectal cancer" selected', page)
        self.assertIn("Pancreatic ductal adenocarcinoma", page)
        self.assertIn("summary/plots/colorectal_cancer/forest-protective", page)
        plot_response = client.get("/summary/plots/colorectal_cancer/forest-protective")
        self.assertEqual(plot_response.status_code, 200)
        plot_response.close()
        workbook_response = client.get("/summary/workbooks/colorectal_cancer/combined")
        self.assertEqual(workbook_response.status_code, 200)
        workbook_response.close()
        self.assertNotIn("lifetime incidence", page.casefold())

    def test_ui_has_persistent_language_picker_and_no_scope_incidence_sentence(self):
        client = web_app.app.test_client()
        for path in ("/", "/summary", "/about"):
            with self.subTest(path=path):
                page = client.get(path).get_data(as_text=True)
                self.assertIn("data-language-picker", page)
                self.assertIn("data-language-toggle", page)
                self.assertNotIn("language-selector", page)
                self.assertIn('href="/summary"', page)

        index = (REPO_ROOT / "templates/index.html").read_text(encoding="utf-8")
        script = (REPO_ROOT / "static/script.js").read_text(encoding="utf-8")
        i18n = (REPO_ROOT / "static/i18n.js").read_text(encoding="utf-8")
        self.assertNotIn("selected-disease-incidence", index)
        self.assertNotIn("selected-disease-incidence", script)
        self.assertNotIn("50:50 lifetime incidence —", script)
        for language in ("en", "zh-CN", "es", "fr"):
            self.assertIn(language, i18n)
        self.assertIn("metagut-language", i18n)


class ExposureCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.exposures = json.loads(
            (REPO_ROOT / "static/exposures.json").read_text(encoding="utf-8")
        )
        cls.synonyms = json.loads(
            (REPO_ROOT / "data/synonyms_cache.json").read_text(encoding="utf-8")
        )

    def test_new_exposures_are_in_catalog_and_synonym_cache(self):
        self.assertEqual(len(self.exposures), 232)
        self.assertNotIn("Diet pills", self.exposures)
        self.assertEqual(set(self.exposures), set(self.synonyms))
        for exposure in (
            "Tomato", "Pepper (Capsicum)", "Ketogenic diet",
            "Vitamin K1", "Vitamin K2", "Vitamin K3",
        ):
            self.assertIn(exposure, self.exposures)

    def test_fish_oil_search_terms_require_explicit_fish_oil_wording(self):
        core = {
            term.strip().casefold()
            for term in self.synonyms["Fish oil"]["core"].split(",")
        }
        self.assertEqual(
            core,
            {
                "fish oil",
                "fish oil intake",
                "fish oil supplement",
                "fish oil supplementation",
                "fish-oil",
                "fish-oil intake",
                "fish-oil supplement",
                "fish-oil supplementation",
            },
        )
        for omega_term in (
            "dha", "docosahexaenoic acid", "epa", "eicosapentaenoic acid",
            "omega-3 index", "plasma dha", "plasma epa",
        ):
            self.assertNotIn(omega_term, core)

    def test_vitamin_k_subtypes_have_separate_searches_and_post_screen_rollup(self):
        self.assertEqual(
            self.synonyms["Vitamin K"],
            {"core": "Vitamin K, vitamin k", "downstream": ""},
        )
        k1_core = self.synonyms["Vitamin K1"]["core"].casefold()
        for alias in ("phylloquinone", "phytomenadione", "phytonadione"):
            self.assertIn(alias, k1_core)
        k2_core = self.synonyms["Vitamin K2"]["core"].casefold()
        for number in range(4, 15):
            self.assertIn(f"menaquinone-{number}", k2_core)
        k2_downstream = {
            term.strip() for term in self.synonyms["Vitamin K2"]["downstream"].split(",")
        }
        self.assertEqual(k2_downstream, {f"MK-{number}" for number in range(4, 15)})
        self.assertIn("menadione sodium bisulfite", self.synonyms["Vitamin K3"]["core"])
        self.assertEqual(
            self.synonyms["Vitamin K3"]["search_terms"],
            ["2-methyl-1,4-naphthoquinone"],
        )

        selected = monthly_evidence_update.filter_exposure_terms(
            monthly_evidence_update.exposure_terms(),
            ["Vitamin K1", "Vitamin K2", "Vitamin K3"],
        )
        self.assertEqual(list(selected), ["Vitamin K1", "Vitamin K2", "Vitamin K3"])
        self.assertIn("MK-7", selected["Vitamin K2"])
        self.assertIn("2-methyl-1,4-naphthoquinone", selected["Vitamin K3"])
        self.assertNotIn("2-methyl-1", selected["Vitamin K3"])
        self.assertNotIn("4-naphthoquinone", selected["Vitamin K3"])
        jobs = monthly_evidence_update.build_search_jobs(
            selected, {"Colorectal cancer": '"colorectal cancer"[Title/Abstract]'}
        )
        self.assertEqual([job[0] for job in jobs], list(selected))

        contexts = defaultdict(set)
        known_contexts = set()
        for exposure in selected:
            monthly_evidence_update.add_candidate_context(
                contexts,
                known_contexts,
                "123",
                exposure,
                "Colorectal cancer",
                rollup_vitamin_k=True,
            )
        self.assertEqual(
            contexts["123"],
            {
                ("Vitamin K1", "Colorectal cancer"),
                ("Vitamin K2", "Colorectal cancer"),
                ("Vitamin K3", "Colorectal cancer"),
            },
        )
        self.assertEqual(
            monthly_evidence_update.hierarchy_ancestors("Vitamin K1"),
            ["Vitamin K"],
        )

        already_saved_parent = {
            ("456", "vitamin_k", "colorectal_cancer")
        }
        monthly_evidence_update.add_candidate_context(
            contexts,
            already_saved_parent,
            "456",
            "Vitamin K1",
            "Colorectal cancer",
            rollup_vitamin_k=True,
        )
        self.assertEqual(contexts["456"], {("Vitamin K1", "Colorectal cancer")})

    def test_tomato_terms_keep_lycopene_separate(self):
        entry = self.synonyms["Tomato"]
        core = {term.strip().casefold() for term in entry["core"].split(",")}
        related = {
            term.strip().casefold()
            for term in entry["downstream"].split(",")
            if term.strip()
        }
        for term in (
            "solanum lycopersicum",
            "lycopersicon esculentum",
            "tomato juice",
            "tomato sauce",
            "tomato paste",
            "tomato puree",
            "tomato purée",
            "tomato extract",
        ):
            self.assertIn(term, core)
        for term in ("lycopene", "13-cis-lycopene", "prolycopene", "lyc-o-mato"):
            self.assertNotIn(term, related)
            self.assertNotIn(term, core)

    def test_pepper_terms_and_explicit_exclusions(self):
        entry = self.synonyms["Pepper (Capsicum)"]
        core = {term.strip().casefold() for term in entry["core"].split(",")}
        related = {term.strip().casefold() for term in entry["downstream"].split(",")}
        for term in (
            "capsicum annuum",
            "bell peppers",
            "chili peppers",
            "chilli peppers",
            "cayenne",
            "jalapeños",
            "paprika",
            "pimientos",
        ):
            self.assertIn(term, core)
        self.assertEqual(related, {"capsaicin", "capsaicinoid", "capsaicinoids"})
        self.assertEqual(entry["excluded"], "black pepper, Piper nigrum")
        exclusion_clause = meta_analysis._build_exposure_exclusion_clause(entry)
        self.assertIn('NOT "black pepper"[Title/Abstract]', exclusion_clause)
        self.assertIn('NOT "Piper nigrum"[Title/Abstract]', exclusion_clause)
        monthly_query = monthly_evidence_update.build_query(
            ["Capsicum", "red peppers"],
            '"Colorectal Neoplasms"[MeSH Terms]',
            monthly_evidence_update.exposure_excluded_terms()["Pepper (Capsicum)"],
        )
        self.assertIn('NOT "black pepper"[Title/Abstract]', monthly_query)
        self.assertIn('NOT "Piper nigrum"[Title/Abstract]', monthly_query)

    def test_ketogenic_terms_and_monthly_lookup_are_complete(self):
        entry = self.synonyms["Ketogenic diet"]
        core = {term.strip().casefold() for term in entry["core"].split(",")}
        for term in (
            "keto diets",
            "lckd",
            "vlckd",
            "vlekt",
            "mct ketogenic diet",
            "modified atkins diets",
        ):
            self.assertIn(term, core)

        monthly_terms = {
            term.casefold()
            for term in monthly_evidence_update.exposure_terms()["Ketogenic diet"]
        }
        self.assertTrue(core.issubset(monthly_terms))
        tomato_monthly = {
            term.casefold()
            for term in monthly_evidence_update.exposure_terms()["Tomato"]
        }
        self.assertIn("tomato extract", tomato_monthly)
        self.assertNotIn("lycopene", tomato_monthly)


class MonthlyUpdateTests(unittest.TestCase):
    def test_monthly_queries_and_reports_use_the_digestive_scope(self):
        self.assertEqual(
            list(monthly_evidence_update.CANCER_QUERIES),
            disease_scope_values(),
        )
        self.assertEqual(monthly_evidence_update.FULL_TEXT_PROTOCOL_OVERRIDES, {})
        source = (REPO_ROOT / "scripts/monthly_evidence_update.py").read_text(
            encoding="utf-8"
        )
        self.assertNotRegex(
            source.casefold(),
            r"\b(?:metafemina|breast cancer|ovarian cancer|uterine cancer)\b",
        )

    def test_monthly_mr_guard_recognizes_genetic_proxies(self):
        for text in (
            "Mendelian randomization of vitamin D and colorectal cancer",
            "A genetically predicted selenium analysis",
            "Two-sample MR with GWAS data",
        ):
            with self.subTest(text=text):
                self.assertRegex(
                    text,
                    monthly_evidence_update.MENDELIAN_RANDOMIZATION_PATTERN,
                )

    def test_run_specific_manual_exclusions_are_validated_and_auditable(self):
        context = {
            "context_id": "123|Dairy|Colorectal cancer",
            "pmid": "123",
            "pmcid": "PMC123",
        }
        with tempfile.TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            packet = {
                "schema_version": 1,
                "recorded_at": "2026-08-20T00:00:00+08:00",
                "exclusions": [
                    {
                        "context_id": context["context_id"],
                        "exclusion_code": "S2-NO-TARGET-ESTIMATE",
                        "reason": "No protocol-compliant separable estimate was retained.",
                    }
                ],
            }
            (output_dir / monthly_evidence_update.FULL_TEXT_MANUAL_EXCLUSIONS_FILENAME).write_text(
                json.dumps(packet), encoding="utf-8"
            )

            exclusions = monthly_evidence_update.load_manual_full_text_exclusions(
                output_dir, [context]
            )

        self.assertEqual(
            exclusions[context["context_id"]]["exclusion_code"],
            "S2-NO-TARGET-ESTIMATE",
        )
        self.assertEqual(
            exclusions[context["context_id"]]["recorded_at"],
            "2026-08-20T00:00:00+08:00",
        )

        with tempfile.TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            (output_dir / monthly_evidence_update.FINAL_MANUAL_EXCLUSIONS_FILENAME).write_text(
                json.dumps(packet), encoding="utf-8"
            )
            final_exclusions = monthly_evidence_update.load_manual_final_exclusions(
                output_dir, [context]
            )
        self.assertEqual(
            final_exclusions[context["context_id"]]["exclusion_code"],
            "S2-NO-TARGET-ESTIMATE",
        )

    def test_wald_p_value_is_derived_only_for_consistent_ratio_intervals(self):
        p_value = monthly_evidence_update.wald_p_value_from_ratio_ci(
            0.49, 0.30, 0.80, "OR"
        )
        self.assertIsNotNone(p_value)
        self.assertGreater(p_value, 0)
        self.assertLess(p_value, 0.01)
        self.assertEqual(
            monthly_evidence_update.wald_p_value_from_ratio_ci(
                1.78, 1.19, 1.68, "OR"
            ),
            None,
        )
        self.assertEqual(
            monthly_evidence_update.wald_p_value_from_ratio_ci(
                -0.68, -1.78, 0.24, "beta"
            ),
            None,
        )

    def test_wald_confidence_interval_is_derived_from_effect_and_p_value(self):
        interval = monthly_evidence_update.wald_ratio_ci_from_effect_p(
            0.70, 0.02, "RR"
        )
        self.assertIsNotNone(interval)
        lower, upper = interval
        self.assertLess(lower, 0.70)
        self.assertGreater(upper, 0.70)
        self.assertAlmostEqual(
            monthly_evidence_update.wald_p_value_from_ratio_ci(
                0.70, lower, upper, "RR"
            ),
            0.02,
            places=10,
        )
        self.assertIsNone(
            monthly_evidence_update.wald_ratio_ci_from_effect_p(
                0.70, "<0.02", "RR"
            )
        )
        self.assertIsNone(
            monthly_evidence_update.wald_ratio_ci_from_effect_p(
                0.70, ">0.02", "RR"
            )
        )

    def test_wald_p_value_provenance_and_duplicate_grouping(self):
        base = {
            "exposure": "Tea",
            "cancer": "Pancreatic cancer",
            "full_text_status": "INCLUDE_META",
            "extraction": {
                "total_n": 646,
                "effect_size": 0.49,
                "effect_type": "OR",
                "ci_lower": 0.30,
                "ci_upper": 0.80,
                "p_value": None,
                "ci_provenance": {
                    "level": 95,
                    "two_sided": True,
                    "same_estimate": True,
                    "same_model": True,
                    "same_stratum": True,
                    "method": "Wald",
                    "kind": "confidence interval",
                    "supporting_text": "The same model reported a 95% Wald CI.",
                },
            },
        }
        first = {**base, "pmid": "1", "title": "First study"}
        first["extraction"] = dict(base["extraction"])
        second = {**base, "pmid": "2", "title": "Second study"}
        second["extraction"] = dict(base["extraction"])

        self.assertTrue(monthly_evidence_update.add_wald_p_value(first))
        self.assertIn("Wald", first["extraction"]["p_value_method"])
        groups = monthly_evidence_update.duplicate_sample_effect_groups([first, second])

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["pmids"], ["1", "2"])

        malformed = {
            **base,
            "pmid": "3",
            "title": "Stratified estimates",
            "extraction": {**base["extraction"], "effect_size": [0.49, 0.51]},
        }
        self.assertEqual(
            monthly_evidence_update.duplicate_sample_effect_groups([first, malformed]),
            [],
        )


if __name__ == "__main__":
    unittest.main()
