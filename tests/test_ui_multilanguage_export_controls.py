import json
import re
import unittest
from html.parser import HTMLParser
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = (REPO_ROOT / "templates" / "index.html").read_text(encoding="utf-8")
SUMMARY_HTML = (REPO_ROOT / "templates" / "summary.html").read_text(encoding="utf-8")
LANGUAGE_PICKER_HTML = (
    REPO_ROOT / "templates" / "_language_picker.html"
).read_text(encoding="utf-8")
SCRIPT_JS = (REPO_ROOT / "static" / "script.js").read_text(encoding="utf-8")
I18N_JS = (REPO_ROOT / "static" / "i18n.js").read_text(encoding="utf-8")
TRANSLATIONS = json.loads(
    (REPO_ROOT / "static" / "i18n-translations.json").read_text(encoding="utf-8")
)
SUMMARY_MANIFEST = json.loads(
    (REPO_ROOT / "Plot" / "summary_manifest.json").read_text(encoding="utf-8")
)


class _StartTagCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def _start_tags(source):
    parser = _StartTagCollector()
    parser.feed(source)
    return parser.tags


class LanguagePickerAndControlTests(unittest.TestCase):
    def test_all_pages_use_accessible_globe_picker_not_legacy_select(self):
        for template_name in ("index.html", "summary.html", "about.html"):
            source = (REPO_ROOT / "templates" / template_name).read_text(encoding="utf-8")
            with self.subTest(template=template_name):
                self.assertIn("{% include '_language_picker.html' %}", source)
                self.assertNotIn("language-selector", source)
                self.assertNotRegex(source, r'<select[^>]+(?:id|class)=["\'][^"\']*language')

        self.assertIn("data-language-picker", LANGUAGE_PICKER_HTML)
        self.assertIn("data-language-toggle", LANGUAGE_PICKER_HTML)
        self.assertIn('aria-haspopup="menu"', LANGUAGE_PICKER_HTML)
        self.assertIn('role="menu"', LANGUAGE_PICKER_HTML)
        self.assertIn("<svg", LANGUAGE_PICKER_HTML)
        self.assertIn("<circle", LANGUAGE_PICKER_HTML)
        self.assertIn("<line", LANGUAGE_PICKER_HTML)
        self.assertNotIn("<select", LANGUAGE_PICKER_HTML)

        languages = re.findall(r'data-language="([^"]+)"', LANGUAGE_PICKER_HTML)
        self.assertEqual(languages, ["en", "zh-CN", "es", "fr"])
        self.assertIn("document.querySelectorAll('[data-language-picker]')", I18N_JS)
        self.assertIn("document.querySelectorAll('[data-language]').forEach", I18N_JS)

    def test_removed_analysis_controls_are_absent_from_ui(self):
        self.assertNotIn('id="refresh-btn"', INDEX_HTML)
        self.assertNotIn('id="exclude-meta"', INDEX_HTML)
        self.assertNotRegex(INDEX_HTML, re.compile(r"Refresh\s+evidence", re.I))
        self.assertNotRegex(INDEX_HTML, re.compile(r"Exclude\s+Meta-Analyses", re.I))

        # Meta-analyses remain excluded as the fixed server request policy, not a UI choice.
        self.assertGreaterEqual(SCRIPT_JS.count("exclude_meta: true"), 2)
        self.assertNotIn("document.getElementById('refresh-btn')", SCRIPT_JS)
        self.assertNotIn("document.getElementById('exclude-meta')", SCRIPT_JS)

    def test_query_terms_are_explicitly_protected_from_translation(self):
        tags = _start_tags(INDEX_HTML)
        synonyms = next(attrs for _tag, attrs in tags if attrs.get("id") == "synonyms-pills")
        self.assertIn("notranslate", synonyms.get("class", "").split())
        self.assertEqual(synonyms.get("translate"), "no")

        self.assertIn("const SKIP_SELECTOR", I18N_JS)
        self.assertIn('[translate="no"]', I18N_JS)
        self.assertIn(".notranslate", I18N_JS)
        self.assertIn("updateSynonymsBox(selectedExposureValue())", SCRIPT_JS)


class CanonicalSelectionTests(unittest.TestCase):
    def test_exposure_keeps_canonical_value_while_localizing_display(self):
        self.assertIn("elements.exposure.dataset.canonicalExposure = canonical", SCRIPT_JS)
        self.assertIn("elements.exposure.value = uiText(canonical)", SCRIPT_JS)
        self.assertIn("const stored = elements.exposure.dataset.canonicalExposure", SCRIPT_JS)
        self.assertIn("if (stored) return stored", SCRIPT_JS)

        # Dropdown records a canonical value separately from its translated label.
        self.assertIn("{ label: uiText(exp), value: exp, hint: null }", SCRIPT_JS)
        self.assertIn("setSelectedExposure(match.value)", SCRIPT_JS)
        self.assertIn("setSelectedExposure(canonical)", SCRIPT_JS)

        additional = json.loads((REPO_ROOT / "data/additionalExposure.json").read_text())
        self.assertIn("'Olive oil intake': 'Olive oil'", I18N_JS)
        self.assertIn("const canonicalVal = val.trim();", SCRIPT_JS)
        self.assertIn("const primaryVal = uiText(canonicalVal);", SCRIPT_JS)
        self.assertIn("Olive oil intake", additional)
        self.assertNotIn("Olive oil", additional)

    def test_disease_keeps_canonical_value_while_localizing_display(self):
        self.assertRegex(
            SCRIPT_JS,
            r"function selectedDiseaseValue\(\)\s*\{\s*return elements\.disease \? elements\.disease\.value : '';\s*\}",
        )
        self.assertIn("elements.disease.value = scope.value", SCRIPT_JS)
        self.assertIn("elements.diseaseTriggerLabel.textContent = uiText(scope.label)", SCRIPT_JS)
        self.assertIn("categoryLabel.textContent = uiText(scope.label)", SCRIPT_JS)
        self.assertIn("childLabel.textContent = uiText(child.label)", SCRIPT_JS)

    def test_analysis_requests_use_canonical_selector_helpers(self):
        self.assertIn("const disease = selectedDiseaseValue()", SCRIPT_JS)
        self.assertIn("const exposure = selectedExposureValue()", SCRIPT_JS)
        self.assertIn("disease: selectedDiseaseValue()", SCRIPT_JS)
        self.assertIn("exposure: selectedExposureValue()", SCRIPT_JS)
        self.assertIn("lastAnalysisContext ? lastAnalysisContext.exposure : selectedExposureValue()", SCRIPT_JS)
        self.assertIn("lastAnalysisContext ? lastAnalysisContext.disease : selectedDiseaseValue()", SCRIPT_JS)

    def test_language_change_restores_canonical_exposure_and_disease_tree(self):
        self.assertIn("window.addEventListener('metagut:languagechange'", SCRIPT_JS)
        self.assertIn("const canonical = elements.exposure.dataset.canonicalExposure", SCRIPT_JS)
        self.assertIn("if (canonical) setSelectedExposure(canonical)", SCRIPT_JS)
        self.assertIn("if (diseaseScopes.length) initializeDiseaseScopeSelector({ scopes: diseaseScopes })", SCRIPT_JS)

    def test_language_change_preserves_checked_study_objects_across_table_render(self):
        self.assertIn(
            "const renderedCheckboxes = Array.from(document.querySelectorAll('.study-checkbox'))",
            SCRIPT_JS,
        )
        self.assertIn("filter((checkbox) => checkbox.checked && !checkbox.disabled)", SCRIPT_JS)
        self.assertIn("currentStudies[Number(checkbox.dataset.index)]", SCRIPT_JS)
        self.assertIn(
            "if (currentStudies.length) renderStudiesTable(selectedStudySnapshot)",
            SCRIPT_JS,
        )
        self.assertIn("function renderStudiesTable(selectedStudySnapshot = null)", SCRIPT_JS)
        self.assertIn("selectedStudySnapshot.has(study)", SCRIPT_JS)

    def test_language_change_refreshes_query_labels_without_opening_closed_dropdown(self):
        listener_start = SCRIPT_JS.index("window.addEventListener('metagut:languagechange', () => {")
        listener_end = SCRIPT_JS.index("    // Verify critical elements", listener_start)
        listener = SCRIPT_JS[listener_start:listener_end]

        remembered = "const optionsWereOpen = elements.exposureOptions.style.display === 'block'"
        refreshed = "elements.exposure.dispatchEvent(new Event('input'))"
        remains_closed = "if (!optionsWereOpen) elements.exposureOptions.style.display = 'none'"
        for invariant in (remembered, refreshed, remains_closed):
            self.assertIn(invariant, listener)
        self.assertLess(listener.index(remembered), listener.index(refreshed))
        self.assertLess(listener.index(refreshed), listener.index(remains_closed))

        # The dispatched input event refreshes both query-group labels and dropdown labels.
        input_start = SCRIPT_JS.index("elements.exposure.addEventListener('input', () => {")
        input_end = SCRIPT_JS.index("elements.exposure.addEventListener('focus'", input_start)
        input_handler = SCRIPT_JS[input_start:input_end]
        self.assertIn("updateSynonymsBox(selectedExposureValue())", input_handler)
        self.assertIn("const matches = getDropdownMatches", input_handler)

    def test_analysis_requests_and_plot_refresh_follow_the_selected_locale(self):
        self.assertIn("locale: analysisLocale", SCRIPT_JS)
        self.assertIn("locale: requestLocale", SCRIPT_JS)
        self.assertIn("lastPlotLocale !== uiLocale()", SCRIPT_JS)
        self.assertIn("data.plot_locale || plotLocale || lastPlotLocale", SCRIPT_JS)

    def test_language_change_with_zero_selected_rows_clears_prior_locale_plots(self):
        listener_start = SCRIPT_JS.index("window.addEventListener('metagut:languagechange', () => {")
        listener_end = SCRIPT_JS.index("    // Verify critical elements", listener_start)
        listener = SCRIPT_JS[listener_start:listener_end]

        self.assertIn("selectedStudySnapshot instanceof Set", listener)
        self.assertIn("selectedStudySnapshot.size === 0", listener)
        self.assertIn("pendingLocalePlotRefresh = false", listener)
        self.assertIn("clearAnalysisPlots()", listener)
        self.assertLess(
            listener.index("clearAnalysisPlots()"),
            listener.index("const hasVisibleAnalysis"),
        )

        helper_start = SCRIPT_JS.index("function clearAnalysisPlots()")
        helper_end = SCRIPT_JS.index("    let exposures = []", helper_start)
        helper = SCRIPT_JS[helper_start:helper_end]
        self.assertIn("elements.forestPlot", helper)
        self.assertIn("elements.funnelPlot", helper)
        self.assertIn("elements.baujatPlot", helper)
        self.assertIn("plot.removeAttribute('src')", helper)
        self.assertIn("plot.style.display = 'none'", helper)
        self.assertIn("elements.influenceSection.classList.add('hidden')", helper)

    def test_zero_selection_never_queues_invalid_locale_reanalysis(self):
        update_start = SCRIPT_JS.index("    // Update (Re-analyze) Logic")
        update_end = SCRIPT_JS.index("    function renderStudiesTable", update_start)
        update_handler = SCRIPT_JS[update_start:update_end]

        self.assertIn("else if (!hasSelectedStudyRows())", update_handler)
        self.assertIn(
            "if (shouldRefreshLocalePlots && hasSelectedStudyRows())",
            update_handler,
        )
        self.assertIn("else if (!hasSelectedStudyRows())", update_handler)
        self.assertIn("clearAnalysisPlots()", update_handler)

        deselect_start = SCRIPT_JS.index("if (elements.deselectAllBtn)")
        deselect_end = SCRIPT_JS.index("    // Filtering", deselect_start)
        deselect_handler = SCRIPT_JS[deselect_start:deselect_end]
        self.assertIn("pendingLocalePlotRefresh = false", deselect_handler)
        self.assertIn("clearAnalysisPlots()", deselect_handler)

    def test_plot_cache_busting_preserves_existing_backend_query_strings(self):
        self.assertIn("function cacheBustedAssetUrl(value)", SCRIPT_JS)
        self.assertIn("raw.includes('?') ? '&' : '?'", SCRIPT_JS)
        self.assertIn("cacheBustedAssetUrl(data.plot_url)", SCRIPT_JS)
        self.assertIn("cacheBustedAssetUrl(data.funnel_plot_url)", SCRIPT_JS)
        self.assertIn("cacheBustedAssetUrl(data.baujat_plot_url)", SCRIPT_JS)


class LocaleFormattingAndCatalogTests(unittest.TestCase):
    def test_numbers_and_dates_use_the_selected_ui_locale(self):
        self.assertIn("function uiLocale()", SCRIPT_JS)
        self.assertIn("return window.MetaGutI18n.getLanguage()", SCRIPT_JS)
        self.assertRegex(
            SCRIPT_JS,
            r"function uiNumber\(value\)\s*\{\s*return Number\(value\)\.toLocaleString\(uiLocale\(\)\);\s*\}",
        )
        self.assertIn("date.toLocaleString(uiLocale())", SCRIPT_JS)
        self.assertIn("updateLastUpdated(lastUpdatedValue)", SCRIPT_JS)
        self.assertIn("uiNumber(Math.ceil(n_per_group))", SCRIPT_JS)
        self.assertIn("elements.pooledPowerNTotal.textContent = uiNumber(total_n)", SCRIPT_JS)
        self.assertIn("elements.pooledPowerCases.textContent = uiNumber(expected_cases)", SCRIPT_JS)

    def test_statistical_n_remains_n_in_every_translated_locale(self):
        self.assertIn("N", TRANSLATIONS)
        self.assertEqual(
            TRANSLATIONS["N"],
            {"zh-CN": "N", "es": "N", "fr": "N"},
        )

    def test_common_study_design_and_location_vocabulary_is_catalogued(self):
        study_design_terms = (
            "Clinical Trials",
            "Cohort",
            "Case-Control",
            "Case-Cohort",
            "Case-Case",
            "Nested Case-Control",
            "Cross-Sectional",
            "Cross-sectional",
            "cross_sectional",
            "Cross-Sectional (Comparative)",
            "Prospective multicenter cohort",
            "Randomized Controlled Trial",
            "Prospective",
            "Retrospective",
        )
        location_terms = (
            "Africa",
            "Asia",
            "Europe",
            "North America",
            "South America",
            "Oceania",
            "Mixed",
            "Europe, North America",
            "North America, Europe",
            "North America and Europe",
            "Europe, North America, Australia",
        )
        for source in study_design_terms + location_terms:
            with self.subTest(source=source):
                self.assertIn(source, TRANSLATIONS)
                self.assertEqual(set(TRANSLATIONS[source]), {"zh-CN", "es", "fr"})
                for locale in ("zh-CN", "es", "fr"):
                    self.assertIsInstance(TRANSLATIONS[source][locale], str)
                    self.assertTrue(TRANSLATIONS[source][locale].strip())


class ExtractedStudyValueLocalizationTests(unittest.TestCase):
    def test_concrete_cached_values_have_complete_translations(self):
        self.assertEqual(
            TRANSLATIONS["Europe and North America"],
            {
                "zh-CN": "欧洲和北美洲",
                "es": "Europa y América del Norte",
                "fr": "Europe et Amérique du Nord",
            },
        )
        self.assertEqual(
            TRANSLATIONS["Alcohol use versus no alcohol use"],
            {
                "zh-CN": "饮酒与不饮酒",
                "es": "Consumo de alcohol frente a ausencia de consumo",
                "fr": "Consommation d’alcool par rapport à l’absence de consommation",
            },
        )

    def test_field_aware_rules_use_fully_localized_controlled_fallbacks(self):
        for function_name in (
            "localizedComparisonValue",
            "localizedDesignValue",
            "localizedTimingValue",
            "localizedContinentValue",
            "localizedEthnicityValue",
            "localizedExposureMeasurementValue",
        ):
            with self.subTest(function=function_name):
                self.assertIn(f"function {function_name}", SCRIPT_JS)

        for source in (
            "Other reported exposure contrast",
            "Other study design",
            "Timing reported in source study",
            "International / other region",
            "Other / unspecified ethnicity",
            "Other exposure measurement",
        ):
            with self.subTest(source=source):
                self.assertIn(source, TRANSLATIONS)
                self.assertEqual(set(TRANSLATIONS[source]), {"zh-CN", "es", "fr"})

        self.assertIn("new Intl.ListFormat(uiLocale()", SCRIPT_JS)
        self.assertNotIn("phrases.reduce((text, [source, pattern])", SCRIPT_JS)

    def test_table_localizes_every_requested_controlled_field(self):
        table_start = SCRIPT_JS.index("tr.innerHTML = `")
        table_end = SCRIPT_JS.index("// Build Details row", table_start)
        table_markup = SCRIPT_JS[table_start:table_end]

        expected_calls = (
            "localizedStudyValue(study.comparison_type, 'comparison_type')",
            "localizedStudyValue(study.Design, 'design')",
            "localizedStudyValue(study.Timing, 'timing')",
            "localizedStudyValue(study.Continent, 'continent')",
            "localizedStudyValue(study.Ethnicity || study.ethnicity || 'Not reported', 'ethnicity')",
        )
        for call in expected_calls:
            with self.subTest(call=call):
                self.assertIn(call, table_markup)

        self.assertIn("uiText('Timing:')", table_markup)
        self.assertIn("uiText('Ethnicity:')", table_markup)

    def test_source_evidence_quotations_are_explicitly_verbatim(self):
        self.assertRegex(
            SCRIPT_JS,
            r"const snippetValue = \(value\) => value\s*"
            r"\? `<span class=\"notranslate\" translate=\"no\">",
        )


class SummaryLocalizationTests(unittest.TestCase):
    def test_manifest_eligibility_note_is_rendered_and_catalogued(self):
        eligibility_note = SUMMARY_MANIFEST["eligibility_note"]
        self.assertIn("data-summary-eligibility-note", SUMMARY_HTML)
        self.assertIn("{{ eligibility_note }}", SUMMARY_HTML)
        self.assertIn(eligibility_note, TRANSLATIONS)
        self.assertEqual(set(TRANSLATIONS[eligibility_note]), {"zh-CN", "es", "fr"})
        for locale in ("zh-CN", "es", "fr"):
            with self.subTest(locale=locale):
                translated = TRANSLATIONS[eligibility_note][locale]
                self.assertTrue(translated.strip())
                self.assertNotEqual(translated, eligibility_note)

    def test_pdf_objects_expose_canonical_copy_for_explicit_localization(self):
        tags = _start_tags(SUMMARY_HTML)
        objects = [attrs for tag, attrs in tags if tag == "object"]
        self.assertEqual(len(objects), 3)
        self.assertEqual(
            {attrs["data-summary-plot-variant"] for attrs in objects},
            {"combined", "dietary", "diagnostic"},
        )
        for attrs in objects:
            with self.subTest(variant=attrs["data-summary-plot-variant"]):
                self.assertEqual(attrs.get("type"), "application/pdf")
                self.assertEqual(attrs.get("translate"), "no")
                self.assertIn("data-localized-plot", attrs)
                self.assertEqual(attrs.get("data-summary-plot-title"), "{{ plot_title }}")
                self.assertEqual(attrs.get("data-summary-plot-scope"), "{{ selected_scope_label }}")
                self.assertTrue(attrs.get("aria-label"))

        fallback_messages = [
            attrs for _tag, attrs in tags if "data-summary-pdf-unavailable" in attrs
        ]
        fallback_links = [
            attrs for tag, attrs in tags if tag == "a" and "data-summary-pdf-open" in attrs
        ]
        self.assertEqual(len(fallback_messages), len(objects))
        self.assertEqual(len(fallback_links), len(objects))
        self.assertTrue(all("data-localized-plot" in attrs for attrs in fallback_links))

    def test_protected_pdf_objects_have_a_dedicated_copy_localizer(self):
        # Generic DOM translation must continue to skip the PDF plugin object itself.
        self.assertIn("object", re.search(r"const SKIP_SELECTOR = '([^']+)'", I18N_JS).group(1))
        self.assertIn("function updateLocalizedPlotCopy(element)", I18N_JS)
        self.assertIn("element.dataset.summaryPlotTitle", I18N_JS)
        self.assertIn("element.dataset.summaryPlotScope", I18N_JS)
        self.assertIn("element.dataset.summaryPlotVariant === 'dietary'", I18N_JS)
        self.assertIn("element.setAttribute('aria-label', translate(labelTemplate", I18N_JS)
        self.assertIn("translate('PDF preview is unavailable.')", I18N_JS)
        self.assertIn("translate('Open the plot')", I18N_JS)

        # Preserve the existing clone/reload path used to refresh an embedded PDF.
        clone_at = I18N_JS.index("const replacement = element.cloneNode(true)")
        data_at = I18N_JS.index("replacement.setAttribute('data', localizedPlotUrl", clone_at)
        copy_at = I18N_JS.index("updateLocalizedPlotCopy(replacement)", data_at)
        replace_at = I18N_JS.index("element.replaceWith(replacement)", copy_at)
        self.assertLess(clone_at, data_at)
        self.assertLess(data_at, copy_at)
        self.assertLess(copy_at, replace_at)

    def test_pdf_fallback_and_aria_templates_cover_every_locale(self):
        sources = (
            "PDF preview is unavailable.",
            "Open the plot",
            "{plot} for {disease}",
            "Dietary intake or supplement only · {plot} for {disease}",
        )
        for source in sources:
            with self.subTest(source=source):
                self.assertIn(source, TRANSLATIONS)
                self.assertEqual(set(TRANSLATIONS[source]), {"zh-CN", "es", "fr"})
                self.assertTrue(all(TRANSLATIONS[source][locale].strip() for locale in ("zh-CN", "es", "fr")))


class StudyCsvExportTests(unittest.TestCase):
    def test_export_button_is_immediately_after_update_analysis(self):
        button_ids = [
            attrs.get("id")
            for tag, attrs in _start_tags(INDEX_HTML)
            if tag == "button" and attrs.get("id")
        ]
        update_index = button_ids.index("update-btn")
        self.assertEqual(button_ids[update_index + 1], "export-studies-btn")
        self.assertIn("exportStudiesBtn: document.getElementById('export-studies-btn')", SCRIPT_JS)
        self.assertIn("elements.exportStudiesBtn.addEventListener('click', exportStudiesToCsv)", SCRIPT_JS)

    def test_csv_contains_all_displayed_studies_and_article_identifiers(self):
        self.assertIn("function exportStudiesToCsv()", SCRIPT_JS)
        self.assertIn("const rows = currentStudies.map((study, index) =>", SCRIPT_JS)
        for column in (
            "Selected",
            "Study",
            "PMID",
            "PMCID",
            "Article",
            "Source measurement",
            "Journal",
            "Year",
            "Link",
        ):
            with self.subTest(column=column):
                self.assertIn(f"'{column}'", SCRIPT_JS)
        self.assertIn(".map(column => uiText(column))", SCRIPT_JS)

    def test_csv_localizes_controlled_values_and_preserves_bibliographic_metadata(self):
        export_start = SCRIPT_JS.index("function exportStudiesToCsv()")
        export_end = SCRIPT_JS.index("// Select All / Export / Deselect All Buttons", export_start)
        export_source = SCRIPT_JS[export_start:export_end]

        expected_localized_values = (
            "localizedStudyValue(study.comparison_type, 'comparison_type')",
            "localizedStudyValue(study.Design, 'design')",
            "localizedStudyValue(study.Timing, 'timing')",
            "localizedStudyValue(study.Continent, 'continent')",
            "localizedStudyValue(study.Ethnicity || study.ethnicity || 'Not reported', 'ethnicity')",
            "localizedStudyValue(study.exposure_measurement_type || 'unclear', 'exposure_measurement_type')",
        )
        for value in expected_localized_values:
            with self.subTest(value=value):
                self.assertIn(value, export_source)

        for raw_metadata in ("study.Study", "study.Reference", "study.Journal"):
            with self.subTest(metadata=raw_metadata):
                self.assertRegex(export_source, rf"(?m)^\s+{re.escape(raw_metadata)},?$")
                self.assertNotIn(f"localizedStudyValue({raw_metadata}", export_source)

    def test_csv_download_is_utf8_safe_and_uses_canonical_scope(self):
        self.assertIn("function csvCell(value)", SCRIPT_JS)
        self.assertIn("text.replace(/\"/g, '\"\"')", SCRIPT_JS)
        self.assertIn("new Blob([`\\uFEFF${csv}`]", SCRIPT_JS)
        self.assertIn("text/csv;charset=utf-8", SCRIPT_JS)
        self.assertIn("[selectedDiseaseValue(), selectedExposureValue()]", SCRIPT_JS)
        self.assertIn("anchor.download = `metagut_extracted_studies", SCRIPT_JS)
        self.assertIn("anchor.click()", SCRIPT_JS)
        self.assertIn("URL.revokeObjectURL(downloadUrl)", SCRIPT_JS)

    def test_csv_guards_against_spreadsheet_formula_injection(self):
        self.assertRegex(SCRIPT_JS, r"/\^\[\\s\]\*\[=\+@\]/\.test\(text\)")
        self.assertIn("text = `'${text}`", SCRIPT_JS)


if __name__ == "__main__":
    unittest.main()
