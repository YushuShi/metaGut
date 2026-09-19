import inspect
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app as web_app
from scripts import build_summary_plots
from scripts.plot_localization import (
    category_label,
    disease_label,
    exposure_label,
    supported_languages,
    text as plot_text,
    validate_localizations,
)


REPO_ROOT = Path(__file__).resolve().parents[1]


class SummaryPlotLocalizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = json.loads(
            (REPO_ROOT / "Plot" / "summary_manifest.json").read_text(encoding="utf-8")
        )
        cls.inventory = build_summary_plots.inventory(REPO_ROOT / "Cached_results")
        cls.exposures = {
            exposure for caches in cls.inventory.values() for _, exposure in caches
        }

    def test_every_visible_plot_value_has_a_translation(self):
        categories = {
            build_summary_plots.exposure_category(exposure)
            for exposure in self.exposures
        }
        validate_localizations(
            REPO_ROOT,
            exposures=self.exposures,
            diseases=self.inventory,
            categories=categories,
        )
        for locale in supported_languages(REPO_ROOT):
            self.assertTrue(plot_text("effect_size", locale))
            self.assertTrue(disease_label("Colorectal cancer", locale))
            self.assertTrue(category_label("Other", locale))
            self.assertTrue(exposure_label(REPO_ROOT, "vitamin_d", locale))
            self.assertTrue(exposure_label(REPO_ROOT, "vitamin_k1", locale))

    def test_vitamin_k_children_share_the_parent_vitamin_summary_group(self):
        for slug in ("vitamin_k", "vitamin_k1", "vitamin_k2", "vitamin_k3"):
            self.assertEqual(
                build_summary_plots.exposure_category(slug),
                "Vitamins A, C, D, E, K",
            )

    def test_olive_oil_uses_lipid_group_display_label_and_category_color(self):
        self.assertEqual(build_summary_plots.exposure_category("olive_oil_intake"), "Fatty Acids & Lipids")
        self.assertEqual(build_summary_plots.exposure_category("olive_oil"), "Fatty Acids & Lipids")
        self.assertEqual(build_summary_plots.exposure_category("olive"), "Fruits & Vegetables")
        self.assertEqual(exposure_label(REPO_ROOT, "olive_oil_intake", "en"), "Olive oil")

        source = inspect.getsource(build_summary_plots.heterogeneity_plot)
        self.assertIn('color = CATEGORY_COLORS.get(category, CATEGORY_COLORS["Other"])', source)
        self.assertIn("point and label colors identify exposure groups", plot_text("effect_diagnostic_caption", "en"))

    def test_heterogeneity_plot_uses_direct_colored_exposure_labels(self):
        source = inspect.getsource(build_summary_plots.heterogeneity_plot)
        self.assertIn("ax.annotate", source)
        self.assertIn("exposure_label", source)
        self.assertIn('color=label["color"]', source)
        self.assertIn('textcoords="offset points"', source)
        self.assertIn("_place_close_labels", source)
        self.assertNotIn("arrowprops", source)
        self.assertNotIn('textcoords="axes fraction"', source)
        self.assertNotIn('label=f"{number}.', source)

    def test_close_label_placement_keeps_every_label_beside_its_marker(self):
        import math
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure

        marker_size = 81.0
        marker_radius = math.sqrt(marker_size) / 2.0
        candidates = build_summary_plots._close_label_candidates(
            (100.0, 100.0), 60.0, 12.0, marker_size, 100.0
        )
        self.assertTrue(candidates)
        for candidate in candidates:
            self.assertGreaterEqual(math.hypot(candidate[0], candidate[1]), marker_radius)
            self.assertLessEqual(math.hypot(candidate[0], candidate[1]), marker_radius + 3.0)

        figure = Figure(figsize=(4, 3), dpi=100)
        FigureCanvasAgg(figure)
        axis = figure.add_subplot()
        axis.set(xlim=(0, 1), ylim=(0, 1))
        labels = []
        for x, y, name in ((0.5, 0.5, "Vitamin A"), (0.5, 0.5, "Vitamin D"),
                           (0.5, 0.5, "Lycopene"), (0.985, 0.985, "Alpha-linolenic acid")):
            annotation = axis.annotate(name, (x, y), xytext=(0, 0), textcoords="offset points")
            labels.append({"x": x, "y": y, "marker_size": marker_size, "annotation": annotation})
        build_summary_plots._place_close_labels(figure, axis, labels)
        self.assertEqual(len(axis.texts), len(labels))
        for label in labels:
            annotation = label["annotation"]
            self.assertEqual(annotation.xy, (label["x"], label["y"]))
            self.assertTrue(annotation.get_visible())
            self.assertIsNone(annotation.arrow_patch)
            distance = math.hypot(*annotation.get_position())
            self.assertGreaterEqual(distance, marker_radius)
            self.assertLessEqual(distance, marker_radius + 3.0)
        figure.clear()

    def test_forest_marks_intervals_that_continue_beyond_the_axis(self):
        axis = Mock()
        truncated = build_summary_plots._draw_bounded_interval(
            axis,
            0.01,
            50.0,
            1.0,
            0.05,
            20.0,
            color="#123456",
            linewidth=1.5,
        )
        self.assertTrue(truncated)
        self.assertEqual(axis.plot.call_args.args[0], [0.05, 20.0])
        self.assertEqual(
            {call.kwargs["marker"] for call in axis.scatter.call_args_list},
            {"<", ">"},
        )

    def test_log_ticks_use_plain_numbers_for_cjk_font_compatibility(self):
        self.assertEqual(build_summary_plots._plain_log_tick(0.1, 0), "0.1")
        self.assertEqual(build_summary_plots._plain_log_tick(1.0, 0), "1")

    def test_manifest_declares_every_generated_language_variant(self):
        expected_languages = list(supported_languages(REPO_ROOT))
        self.assertEqual(self.manifest["schema_version"], 2)
        self.assertEqual(self.manifest["languages"], expected_languages)
        for scope in self.manifest["scopes"].values():
            for plot in scope["plots"].values():
                if not plot["available"]:
                    continue
                self.assertEqual(set(plot["locales"]), set(expected_languages))
                for relative_path in plot["locales"].values():
                    self.assertTrue((REPO_ROOT / "Plot" / relative_path).is_file())

    def test_summary_route_serves_localized_pdf_and_disables_cache(self):
        client = web_app.app.test_client()
        english = client.get(
            "/summary/plots/colorectal_cancer/forest-protective"
        )
        chinese = client.get(
            "/summary/plots/colorectal_cancer/forest-protective?lang=zh-CN"
        )
        self.addCleanup(english.close)
        self.addCleanup(chinese.close)
        self.assertEqual(english.status_code, 200)
        self.assertEqual(chinese.status_code, 200)
        self.assertNotEqual(english.data, chinese.data)
        self.assertIn("no-store", chinese.headers["Cache-Control"])

        manifest_without_chinese = json.loads(json.dumps(self.manifest))
        manifest_without_chinese["scopes"]["colorectal_cancer"]["plots"][
            "forest-protective"
        ]["locales"].pop("zh-CN")
        with patch.object(
            web_app,
            "load_summary_manifest",
            return_value=manifest_without_chinese,
        ):
            stale_locale = client.get(
                "/summary/plots/colorectal_cancer/forest-protective?lang=zh-CN"
            )
        self.addCleanup(stale_locale.close)
        self.assertEqual(english.data, stale_locale.data)

    def test_summary_markup_and_javascript_switch_embedded_pdfs(self):
        page = (REPO_ROOT / "templates" / "summary.html").read_text(encoding="utf-8")
        javascript = (REPO_ROOT / "static" / "i18n.js").read_text(encoding="utf-8")
        self.assertIn("data-localized-plot", page)
        self.assertIn("updateLocalizedPlotUrls", javascript)
        self.assertIn("plot_reload", javascript)


if __name__ == "__main__":
    unittest.main()
