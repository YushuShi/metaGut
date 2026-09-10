import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd
import meta_analysis
from scripts import project_fair_ui as projection

ROOT = Path(__file__).resolve().parents[1]
DISEASE = "Breast cancer" if ROOT.name == "metaFemina" else "Colorectal cancer"


def source_row(context_id="1|Test|scope", status="ELIGIBLE_NOT_POOLABLE", **extra):
    return {"context_id": context_id, "pmid": context_id.split("|")[0],
            "eligibility": "INCLUDE", "full_text_status": status,
            "exposure": "Test", "cancer": DISEASE, "jbi": {"grade": "Fair"},
            "extraction": {"effect_size": None, "ci_lower": None, "ci_upper": None}, **extra}


def table_row(item):
    return {"Study": "Fair study", "PMID": item["pmid"], "Quality Score": "Fair",
            "Effect Size": item["extraction"].get("effect_size"),
            "Lower CI": item["extraction"].get("ci_lower"),
            "Upper CI": item["extraction"].get("ci_upper")}


class FairUiProjectionTests(unittest.TestCase):
    def test_eligible_fair_display_preserves_pooling_and_source(self):
        original = {"studies": [{"Study": "Good", "Quality Score": "Good"}],
                    "headline": {"pooled_es": 1.2}, "plot_url": "existing.png",
                    "summary_html": "original pooled summary", "success": True}
        packet = {"results": [source_row(), source_row("2|Test|scope", "EXCLUDE"),
                              source_row("3|Test|scope", "PENDING_MANUAL_REVIEW"),
                              source_row("4|Test|scope", "MR_SEPARATE")]}
        before = copy.deepcopy(packet)
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            path = cache / "test" / f"{projection.slug(DISEASE)}_incidence_true_core.json"
            projection.write(path, original)
            report = projection.project_packet(packet, cache, row_builder=table_row, authoritative=True)
            result = json.loads(path.read_text())
            self.assertEqual(report["source_fair_contexts"], 1)
            self.assertEqual(len(result["studies"]), 2)
            fair = result["studies"][-1]
            self.assertTrue(fair["ui_display_only"])
            self.assertEqual(fair["screening_status"], "ELIGIBLE_NOT_POOLABLE")
            self.assertFalse(fair["included_in_meta_analysis"])
            self.assertIsNone(fair["Effect Size"])
            for key in (*projection.POOL_FIELDS, "summary_html"):
                self.assertEqual(result.get(key), original.get(key))
            second = projection.project_packet(packet, cache, row_builder=table_row, authoritative=True)
            self.assertEqual(second["changed_cache_files"], 0)
            self.assertEqual(packet, before)
            self.assertEqual(result["pooled_study_count"], 1)

    def test_fair_only_scope_is_available_without_estimate(self):
        with tempfile.TemporaryDirectory() as directory:
            projection.project_packet({"results": [source_row()]}, Path(directory), row_builder=table_row)
            result = json.loads(next(Path(directory).glob("*/*.json")).read_text())
            self.assertTrue(result["success"])
            self.assertEqual(len(result["studies"]), 1)
            self.assertIsNone(result["headline"])
            self.assertIsNone(result["plot_url"])
            self.assertEqual(result["pooled_study_count"], 0)

    def test_updated_exclusion_removes_prior_fair_projection(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            projection.project_packet({"results": [source_row()]}, cache, row_builder=table_row)
            projection.project_packet({"results": [source_row(status="EXCLUDE")]}, cache, row_builder=table_row)
            for path in cache.glob("*/*.json"):
                self.assertEqual(json.loads(path.read_text())["studies"], [])

    def test_fair_cannot_change_pooled_estimate_even_if_submitted(self):
        good = {"Study": "Good study", "PMID": "999001", "Quality Score": "Good",
                "Effect Type": "RR", "Effect Size": 1.2, "Lower CI": 1.05, "Upper CI": 1.4,
                "SE": 0.08, "Sample Size": 1000, "Cases": 100, "Design": "Cohort"}
        fair = {**good, "Study": "Fair study", "PMID": "999002", "Quality Score": "Fair",
                "Effect Size": 10.0, "Lower CI": 9.0, "Upper CI": 11.0,
                "ui_display_only": True, "screening_status": "ELIGIBLE_NOT_POOLABLE"}
        baseline = meta_analysis.perform_meta_analysis(pd.DataFrame([good]), DISEASE, "Test", generate_plots=False)
        with_fair = meta_analysis.perform_meta_analysis(pd.DataFrame([good, fair]), DISEASE, "Test", generate_plots=False)
        self.assertTrue(with_fair.get("success"), with_fair)
        self.assertEqual(with_fair["headline"], baseline["headline"])
        self.assertEqual(len(with_fair["studies"]), 2)
        self.assertTrue(with_fair["studies"][1]["ui_display_only"])
        # A caller dropping the display flag cannot bypass the JBI rule either.
        fair.pop("ui_display_only")
        result = meta_analysis.perform_meta_analysis(pd.DataFrame([fair]), DISEASE, "Test", generate_plots=False)
        self.assertIn("error", result)

    def test_ui_default_shows_fair_without_fabricating_missing_quantities(self):
        template = (ROOT / "templates/index.html").read_text()
        script = (ROOT / "static/script.js").read_text()
        self.assertIn('<option value="Moderate+" selected>', template)
        self.assertIn('placeholder="NA"', script)
        self.assertIn("${study['Effect Type'] || 'NA'}", script)
        for field, default in [("Effect Size", 1), ("Lower CI", 0.5), ("Upper CI", 1.5)]:
            self.assertNotIn(f"study['{field}'] || {default}", script)
        self.assertIn("displayOnly ? 'disabled'", script)
        self.assertIn('Eligible · JBI Fair · not pooled', script)
        self.assertIn("cb.checked = !cb.disabled", script)
        update = script[script.index('function updateResultsUI('):]
        self.assertLess(update.index("lastHeadlineData = null"), update.index('if (data.headline'))
        self.assertIn("headlineResult.classList.add('hidden')", update)

    def test_fair_only_saved_cache_is_returned_by_public_api(self):
        import app
        with tempfile.TemporaryDirectory() as directory:
            projection.project_packet({"results": [source_row()]}, Path(directory), row_builder=table_row)
            for path in Path(directory).rglob("*.json"):
                data = json.loads(path.read_text()); data["canonical_track"] = "combined"; path.write_text(json.dumps(data))
            with patch.object(app, "CACHE_DIR", directory), patch.object(app, "READ_ONLY_MODE", True):
                response = app.app.test_client().post('/analyze', json={"disease": DISEASE, "exposure": "Test", "outcome": "Incidence", "exclude_meta": True})
            self.assertEqual(response.status_code, 200, response.get_json())
            result = response.get_json()
            self.assertNotIn("error", result)
            self.assertEqual(len(result["studies"]), 1)
            self.assertIsNone(result["studies"][0]["Effect Size"])
            self.assertIsNone(result["headline"])


if ROOT.name == "metaFemina":
    class CombinedOnlyPublicUiTests(unittest.TestCase):
        def test_no_chatgpt_option_on_main_or_summary_template(self):
            for filename in ("index.html", "summary.html"):
                template = (ROOT / "templates" / filename).read_text()
                self.assertNotIn('href="/chatgpt"', template)
                self.assertNotIn('ChatGPT only', template)

        def test_legacy_routes_redirect_to_combined(self):
            import app
            client = app.app.test_client()
            for old, new in [("/chatgpt", "/"), ("/chatgpt/summary?disease=breast", "/summary?disease=breast"),
                             ("/chatgpt-static/a.png", "/combined-static/a.png"),
                             ("/chatgpt-subcategory-plots/a.png", "/Plot/subcategories/a.png")]:
                result = client.get(old)
                self.assertEqual(result.status_code, 302)
                self.assertEqual(result.headers["Location"], new)
            result = client.post('/chatgpt/analyze', json={"exposure": "Test"})
            self.assertEqual(result.status_code, 307)
            self.assertEqual(result.headers["Location"], "/analyze")
