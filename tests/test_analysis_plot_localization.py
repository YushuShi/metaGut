import copy
import os
import tempfile
import unittest
from unittest.mock import patch

import matplotlib.axes
import pandas as pd

import app
import meta_analysis


def example_studies():
    return pd.DataFrame(
        [
            {
                "Study": "Smith et al. (2020)",
                "PMID": "1",
                "Reference": "Raw English article title one",
                "Journal": "Journal One",
                "Design": "Cohort",
                "Effect Size": 0.82,
                "Lower CI": 0.70,
                "Upper CI": 0.96,
                "Effect Type": "RR",
                "SE": 0.08,
                "Sample Size": 1000,
                "Cases": 100,
            },
            {
                "Study": "García et al. (2021)",
                "PMID": "2",
                "Reference": "Raw English article title two",
                "Journal": "Journal Two",
                "Design": "Case-control",
                "Effect Size": 1.03,
                "Lower CI": 0.89,
                "Upper CI": 1.19,
                "Effect Type": "OR",
                "SE": 0.07,
                "Sample Size": 1200,
                "Cases": 120,
            },
            {
                "Study": "Li et al. (2022)",
                "PMID": "3",
                "Reference": "Raw English article title three",
                "Journal": "Journal Three",
                "Design": "Cohort",
                "Effect Size": 1.22,
                "Lower CI": 1.04,
                "Upper CI": 1.43,
                "Effect Type": "HR",
                "SE": 0.08,
                "Sample Size": 1500,
                "Cases": 150,
            },
        ]
    )


class AnalysisPlotLocalizationTests(unittest.TestCase):
    def test_names_come_from_site_catalog_and_plot_copy_is_localized(self):
        chinese = meta_analysis.analysis_plot_labels(
            "Colorectal cancer", "Vitamin A", "zh_CN"
        )
        self.assertEqual(chinese["forest_title"], "森林图：结直肠癌 与 维生素 A")
        self.assertEqual(chinese["standard_error"], "标准误")
        self.assertNotEqual(meta_analysis.analysis_plot_font("zh-CN"), "DejaVu Sans")

        spanish = meta_analysis.analysis_plot_labels(
            "Colorectal cancer", "Vitamin A", "es-MX"
        )
        self.assertEqual(
            spanish["funnel_title"],
            "Gráfico de embudo: Cáncer colorrectal frente a vitamina a",
        )
        self.assertEqual(spanish["pooled_effect"], "Efecto combinado")

        french = meta_analysis.analysis_plot_labels(
            "Colorectal cancer", "Vitamin A", "fr-FR"
        )
        self.assertIn("Cancer colorectal", french["baujat_title"])
        self.assertIn("Vitamine A", french["baujat_title"])

    def test_every_locale_has_a_distinct_filename(self):
        names = {
            locale: meta_analysis.analysis_plot_filename(
                "forest", "Colorectal cancer", "Incidence", True, locale
            )
            for locale in ("en", "zh-CN", "es", "fr")
        }
        self.assertEqual(len(set(names.values())), 4)
        self.assertTrue(names["en"].endswith("_en.png"))
        self.assertTrue(names["zh-CN"].endswith("_zh_cn.png"))

    def test_all_three_renderers_receive_localized_copy_and_raw_study_labels(self):
        titles = []
        xlabels = []
        ylabels = []
        line_labels = []
        annotations = []
        forest_calls = []
        original_forestplot = meta_analysis.forestplot.forestplot
        original_title = matplotlib.axes.Axes.set_title
        original_xlabel = matplotlib.axes.Axes.set_xlabel
        original_ylabel = matplotlib.axes.Axes.set_ylabel
        original_axvline = matplotlib.axes.Axes.axvline
        original_annotate = matplotlib.axes.Axes.annotate

        def record_title(axis, label, *args, **kwargs):
            titles.append(label)
            return original_title(axis, label, *args, **kwargs)

        def record_xlabel(axis, label, *args, **kwargs):
            xlabels.append(label)
            return original_xlabel(axis, label, *args, **kwargs)

        def record_ylabel(axis, label, *args, **kwargs):
            ylabels.append(label)
            return original_ylabel(axis, label, *args, **kwargs)

        def record_axvline(axis, *args, **kwargs):
            if kwargs.get("label"):
                line_labels.append(kwargs["label"])
            return original_axvline(axis, *args, **kwargs)

        def record_annotate(axis, text, *args, **kwargs):
            annotations.append(str(text))
            return original_annotate(axis, text, *args, **kwargs)

        def record_forestplot(*args, **kwargs):
            forest_calls.append(kwargs.copy())
            return original_forestplot(*args, **kwargs)

        frame = example_studies()
        with tempfile.TemporaryDirectory() as temp_dir, patch.object(
            meta_analysis.forestplot, "forestplot", new=record_forestplot
        ), patch.object(
            matplotlib.axes.Axes, "set_title", new=record_title
        ), patch.object(
            matplotlib.axes.Axes, "set_xlabel", new=record_xlabel
        ), patch.object(
            matplotlib.axes.Axes, "set_ylabel", new=record_ylabel
        ), patch.object(
            matplotlib.axes.Axes, "axvline", new=record_axvline
        ), patch.object(
            matplotlib.axes.Axes, "annotate", new=record_annotate
        ):
            previous = os.getcwd()
            try:
                os.chdir(temp_dir)
                result = meta_analysis.perform_meta_analysis(
                    frame,
                    "Colorectal cancer",
                    "Vitamin A",
                    df_all=frame.copy(),
                    locale="es",
                )
            finally:
                os.chdir(previous)

        self.assertTrue(result["success"])
        self.assertEqual(result["plot_locale"], "es")
        self.assertIn("_es.png?", result["plot_url"])
        self.assertIn("_es.png?", result["funnel_plot_url"])
        self.assertIn("_es.png?", result["baujat_plot_url"])
        self.assertEqual(
            forest_calls[0]["title"],
            "Diagrama de bosque: Cáncer colorrectal frente a vitamina a",
        )
        self.assertEqual(
            forest_calls[0]["right_annoteheaders"], ["RR est. (IC del 95%)"]
        )
        self.assertIn(
            "Gráfico de embudo: Cáncer colorrectal frente a vitamina a", titles
        )
        self.assertIn(
            "Gráfico de Baujat: Cáncer colorrectal frente a vitamina a", titles
        )
        self.assertIn("Log del riesgo relativo (IC del 95%)", xlabels)
        self.assertIn("Contribución a la heterogeneidad (Q)", xlabels)
        self.assertIn("Error estándar", ylabels)
        self.assertIn("Influencia sobre el efecto combinado", ylabels)
        self.assertIn("Efecto combinado", line_labels)
        # Source study/author labels are deliberately not translated.
        for study in frame["Study"]:
            self.assertIn(study, annotations)


class AnalysisPlotRequestTests(unittest.TestCase):
    def test_cached_localization_replaces_only_plot_fields(self):
        frame = example_studies()
        frame["SE"] = frame["SE"].astype(object)
        frame.loc[0, "SE"] = "-"
        frame.loc[1, "SE"] = None
        original = {
            "success": True,
            "studies": frame.to_dict(orient="records"),
            "headline": {"pooled_es": 1.01, "i2": 12.3},
            "plot_url": "static/vitamin_a/forest_legacy_english.png",
            "funnel_plot_url": "static/vitamin_a/funnel_legacy_english.png",
            "baujat_plot_url": "static/vitamin_a/baujat_legacy_english.png",
        }
        localized_urls = {
            "success": True,
            "plot_url": "static/vitamin_a/forest_x_fr.png?t=1",
            "funnel_plot_url": "static/vitamin_a/funnel_x_fr.png?t=1",
            "baujat_plot_url": "static/vitamin_a/baujat_x_fr.png?t=1",
            "headline": {"pooled_es": 99},
        }
        expected_headline = copy.deepcopy(original["headline"])

        with patch.object(
            meta_analysis, "perform_meta_analysis", return_value=localized_urls
        ) as perform:
            result = app._regenerate_cached_localized_plots(
                original,
                "Colorectal cancer",
                "Vitamin A",
                "Incidence",
                True,
                "fr-FR",
            )

        self.assertEqual(result["headline"], expected_headline)
        self.assertEqual(result["plot_locale"], "fr")
        self.assertTrue(result["plot_url"].endswith("_fr.png?t=1"))
        self.assertEqual(perform.call_args.kwargs["locale"], "fr")
        self.assertTrue(perform.call_args.args[0]["SE"].notna().all())

    def test_failed_cached_localization_never_reuses_english_urls(self):
        result = {
            "studies": example_studies().to_dict(orient="records"),
            "plot_url": "english-forest.png",
            "funnel_plot_url": "english-funnel.png",
            "baujat_plot_url": "english-baujat.png",
        }
        with patch.object(
            meta_analysis, "perform_meta_analysis", side_effect=RuntimeError("boom")
        ):
            localized = app._regenerate_cached_localized_plots(
                result,
                "Colorectal cancer",
                "Vitamin A",
                "Incidence",
                True,
                "zh-CN",
            )
        self.assertIsNone(localized["plot_url"])
        self.assertIsNone(localized["funnel_plot_url"])
        self.assertIsNone(localized["baujat_plot_url"])

    def test_reanalyze_route_normalizes_and_passes_locale(self):
        study = example_studies().iloc[0].to_dict()
        with patch.object(
            meta_analysis,
            "perform_meta_analysis",
            return_value={"success": True, "studies": []},
        ) as perform:
            response = app.app.test_client().post(
                "/reanalyze",
                json={
                    "studies": [study],
                    "disease": "Colorectal cancer",
                    "exposure": "Vitamin A",
                    "locale": "zh_CN",
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(perform.call_args.kwargs["locale"], "zh-CN")

    def test_cached_analyze_request_passes_locale_to_regenerator(self):
        cached = {"success": True, "studies": []}

        def fake_load(path, default):
            return copy.deepcopy(cached) if path == "/fake/cache.json" else {}

        with patch.object(app, "READ_ONLY_MODE", True), patch.object(
            app, "get_cache_path", return_value="/fake/cache.json"
        ), patch.object(app.os.path, "exists", return_value=True), patch.object(
            app, "load_json", side_effect=fake_load
        ), patch.object(
            app,
            "_regenerate_cached_localized_plots",
            side_effect=lambda result, *args: result,
        ) as regenerate:
            response = app.app.test_client().post(
                "/analyze",
                json={
                    "disease": "Colorectal cancer",
                    "exposure": "Vitamin A",
                    "locale": "es-MX",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(regenerate.call_args.args[-1], "es")


if __name__ == "__main__":
    unittest.main()
