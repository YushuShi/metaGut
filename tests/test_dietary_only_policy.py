import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from scripts import dietary_only_policy as dietary
from scripts import subexposure_views as views

ROOT=Path(__file__).resolve().parents[1]

class DietaryOnlyTests(unittest.TestCase):
    def test_approved_botanicals_foods_diets_and_held_molecules(self):
        for name in ('Dairy','Eggs','Ginkgo biloba','Grape seed extract','Turmeric','Ginger','Soy','Garlic','Grapefruit','Mediterranean diet'):
            self.assertTrue(dietary.is_dietary_only(name,ROOT),name)
        for name in ('Curcumin','Berberine','Cannabidiol','Quercetin','Vitamin C','Oleic acid','Alcohol'):
            self.assertFalse(dietary.is_dietary_only(name,ROOT),name)

    def test_original_measurement_takes_priority_over_project_label(self):
        source = {
            "PMID": "1", "exposure_measurement_type": "dietary_intake",
            "Exposure Measurement": "Dietary intake only",
            "exposure_measurement_type_original": "human_biospecimen",
            "exposure_measurement_original_fields": {
                "exposure_measurement_type": "human_biospecimen",
                "Exposure Measurement": "Blood biomarker",
            },
            "exposure_measurement_overridden": True,
            "exposure_measurement_supporting_text": "Serum marker measured at baseline",
            "Effect Size": 1.2, "Quality Score": "Fair",
        }
        original = copy.deepcopy(source)
        effective = dietary.apply_row(source, "Garlic", ROOT)
        self.assertEqual(source, original)
        self.assertEqual(effective["exposure_measurement_type"], "human_biospecimen")
        self.assertEqual(effective["Exposure Measurement"], "Blood biomarker")
        self.assertFalse(effective["exposure_measurement_overridden"])
        self.assertEqual(effective["exposure_measurement_original_fields"],
                         source["exposure_measurement_original_fields"])
        self.assertEqual(dietary.apply_row(effective, "Garlic", ROOT), effective)
        self.assertEqual(effective["Quality Score"], "Fair")

    def test_each_contrast_uses_its_own_method(self):
        source = {
            "exposure": "Soy",
            "extraction": {
                "exposure_measurement_type": "mixed",
                "comparison_group": "Highest plasma genistein quartile",
                "additional_extractions": [
                    {"exposure_measurement_type": "mixed",
                     "comparison_group": "Highest total genistein intake"},
                ],
            },
        }
        saved = copy.deepcopy(source)
        resolved = dietary.apply_record(source)
        self.assertEqual(source, saved)
        self.assertEqual(resolved["extraction"]["exposure_measurement_type"], "human_biospecimen")
        extra = resolved["extraction"]["additional_extractions"][0]
        self.assertEqual(extra["exposure_measurement_type"], "total_intake")
        self.assertEqual(extra["exposure_measurement_type_original"], "mixed")
        self.assertEqual(dietary.apply_record(resolved), resolved)

    def test_direct_measurement_precedes_food_list_fallback(self):
        for method in ("circulating_biomarker", "serum biomarker", "whole-blood selenium"):
            with self.subTest(method=method):
                row = dietary.apply_row({"exposure_measurement_type": method}, "Soy")
                self.assertEqual(row["exposure_measurement_type"], "human_biospecimen")
                self.assertEqual(row["exposure_measurement_type_original"], method)
        row = dietary.apply_row({"exposure_measurement_type": "unclear",
                                 "exposure_measurement_supporting_text": "Urinary genistein measured by HPLC."}, "Soy")
        self.assertEqual(row["exposure_measurement_type"], "human_biospecimen")
        mistaken = dietary.apply_row({"exposure_measurement_type": "dietary_intake",
                                      "exposure_measurement_supporting_text": "Plasma levels measured by HPLC."}, "Soy")
        self.assertEqual(mistaken["exposure_measurement_type"], "human_biospecimen")
        self.assertEqual(mistaken["exposure_measurement_type_original"], "dietary_intake")
        unknown = {"exposure_measurement_type": "unclear"}
        fallback = dietary.apply_row(unknown, "Soy")
        self.assertEqual(fallback["exposure_measurement_type"], "dietary_intake")
        self.assertEqual(fallback["exposure_measurement_policy"]["source"], "food_list_fallback")
        self.assertEqual(dietary.apply_row(unknown, "Vitamin D"), unknown)
        mixed = {"exposure_measurement_type": "mixed", "comparison_group": "Q5"}
        self.assertEqual(dietary.apply_row(mixed, "Soy")["exposure_measurement_type"], "unclear")

    def test_evidence_is_limited_to_the_estimate(self):
        source = {"exposure_measurement_type": "mixed", "combined_source_extraction": {
            "evidence": {"exposure_measurement_type": {"excerpt": "Nutrient intake from foods and supplements."}},
            "adjusted_model": "Adjusted for plasma concentrations",
        }}
        self.assertEqual(dietary.apply_row(source, "Folate")["exposure_measurement_type"], "total_intake")
        source = {"exposure_measurement_type": "dietary_intake",
                  "comparison_type": "Total folate within the low-serum-selenium stratum"}
        self.assertEqual(dietary.apply_row(source, "Folate")["exposure_measurement_type"], "dietary_intake")

    def test_website_groups_intakes_and_preserves_each_source_method(self):
        for value in ('food', 'beverage intake', 'dietary_intake', 'supplement', 'total_intake',
                      'supplement use', 'food and supplements'):
            with self.subTest(measurement=value):
                record = {'exposure_measurement_type': value}
                result = dietary.website_row(record, 'Folate')
                self.assertEqual(result['exposure_measurement_type'], 'dietary_intake')
                if value != 'dietary_intake':
                    self.assertEqual(result['exposure_measurement_type_original'], value)
                self.assertEqual(dietary.website_row(result, 'Folate'), result)
                self.assertEqual(record, {'exposure_measurement_type': value})
        for value in ('supplement', 'total_intake'):
            self.assertEqual(dietary.apply_row({'exposure_measurement_type': value}, 'Folate')
                             ['exposure_measurement_type'], value)
        mixed = {'exposure_measurement_type': 'mixed', 'comparison_group': 'Total folate intake'}
        result = dietary.website_row(mixed, 'Folate')
        self.assertEqual(result['exposure_measurement_type'], 'dietary_intake')
        self.assertEqual(result['exposure_measurement_policy']['intake_type'], 'total_intake')
        self.assertEqual(result['exposure_measurement_type_original'], 'mixed')
        self.assertEqual(dietary.website_row(result, 'Folate'), result)
        mixed['comparison_group'] = 'Serum folate'
        self.assertEqual(dietary.website_row(mixed, 'Folate')['exposure_measurement_type'], 'human_biospecimen')
        mixed['comparison_group'] = 'Q4'
        self.assertEqual(dietary.website_row(mixed, 'Folate')['exposure_measurement_type'], 'unclear')
        self.assertEqual(dietary.website_row({}, 'Folate')['exposure_measurement_type'], 'unclear')

    def test_website_summary_and_sample_planning_group_identical_intakes(self):
        from scripts import build_summary_plots
        import sample_size_summary
        types = ('food', 'beverage', 'supplement', 'total_intake', 'human_biospecimen', 'unclear')
        studies = [{'PMID': str(10000000 + i), 'Study': f'Study {i}', 'Effect Type': 'RR',
                    'Quality Score': 'Good', 'Cases': 90, 'Effect Size': 1.05,
                    'Lower CI': .7, 'Upper CI': 1.3, 'exposure_measurement_type': method}
                   for i, method in enumerate(types)]
        payload = {'studies': studies}
        rows = sample_size_summary._native_rows({}, ROOT, {}, 'Folate', None, payload, {})
        self.assertEqual(list(sample_size_summary._frame(rows, True)['PMID']), [row['PMID'] for row in studies[:4]])
        self.assertEqual(len(sample_size_summary._frame(rows, False)), 6)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "studies.json"
            path.write_text(json.dumps(payload))
            for dietary_only, count in [(True, 4), (False, 6)]:
                summary = build_summary_plots.summarize_cache(path, "Colorectal cancer", "Folate", dietary_only)
                self.assertEqual(summary["number studies"], count)
        self.assertEqual(tuple(row['exposure_measurement_type'] for row in studies), types)

    def test_inherited_parent_classification_does_not_change_nutrient_child(self):
        child={'PMID':'1','Effect Size':1.2,'Lower CI':1.0,'Upper CI':1.4,'Sample Size':1000,'Effect Type':'RR','Quality Score':'Good','exposure_measurement_type':'human_biospecimen'}
        sources={'Vitamin C':[child]};graph={'Vitamin C':['Grapefruit']}
        parent=views.project(sources,'Grapefruit',True,graph)
        direct=views.project(sources,'Vitamin C',False,graph)
        self.assertEqual(parent[0]['exposure_measurement_type'],'human_biospecimen')
        self.assertEqual(direct[0]['exposure_measurement_type'],'human_biospecimen')
        self.assertEqual(child['exposure_measurement_type'],'human_biospecimen')

    def test_future_study_row_and_prompts_use_policy(self):
        from scripts import monthly_evidence_update as monthly
        item={'pmid':'123','exposure':'Garlic','cancer':'Breast cancer' if ROOT.name=='metaFemina' else 'Colorectal cancer','authors':['Example'],'jbi':{'grade':'Fair'},'extraction':{'effect_size':1.2,'ci_lower':1.,'ci_upper':1.4,'total_n':1000,'exposure_measurement_type':'human_biospecimen','supporting_text':'Blood marker'}}
        original=copy.deepcopy(item)
        result=monthly.study_row(item)
        self.assertEqual(result['exposure_measurement_type'],'human_biospecimen')
        self.assertEqual(item,original)
        self.assertIn(dietary.PROMPT,monthly.SECOND_SCREEN_INSTRUCTIONS)
        self.assertIn(dietary.PROMPT,monthly.FULL_TEXT_INSTRUCTIONS)

    def test_saved_api_restores_measured_biomarker_without_changing_cache(self):
        import app
        path = ROOT / "combined/provisional_ui/subexposure_views/yes/Cached_results/soy/stomach_cancer_incidence_true_core.json"
        saved = path.read_bytes()
        with patch.object(app.meta_analysis, "get_analysis_data", side_effect=AssertionError("Live screening forbidden")):
            response = app.app.test_client().post("/analyze", json={
                "disease": "Stomach cancer", "exposure": "Soy",
                "exclude_meta": True, "include_subexposures": "yes",
            })
        self.assertEqual(response.status_code, 200)
        rows = response.get_json()["studies"]
        measured = [row for row in rows if row["PMID"] == "20447921"]
        self.assertTrue(measured)
        self.assertEqual({row["exposure_measurement_type"] for row in measured}, {"human_biospecimen"})
        self.assertEqual(path.read_bytes(), saved)

    def test_saved_api_groups_supplement_and_total_intake_on_reanalysis(self):
        import app
        import analysis_settings_backend as backend
        with (patch.object(app.meta_analysis, 'get_analysis_data', side_effect=AssertionError('No live screening')),
              patch.object(app.provisional_ui_runtime, 'ensure_plots', lambda result, *args: result),
              patch.object(backend, '_forest_plots', return_value={}),
              patch.object(backend, '_diagnostic_plots', return_value={})):
            client = app.app.test_client()
            for exposure, pmid, subtype in (('Vitamin D', '30572720', 'supplement'),
                                             ('Calcium', '27466215', 'total_intake')):
                request = dict(disease='Colorectal cancer', exposure=exposure,
                               exclude_meta=True, include_subexposures='yes')
                rows = client.post('/analyze', json=request).get_json()['studies']
                row = next(r for r in rows if str(r.get('PMID')) == pmid and r['subexposure_pooling_selected'])
                response = client.post('/reanalyze', json={**request, 'studies': [row]})
                self.assertEqual(response.status_code, 200)
                resubmitted = response.get_json()['studies'][0]
                for result in (row, resubmitted):
                    self.assertEqual(result['exposure_measurement_type'], 'dietary_intake')
                    self.assertEqual(result['exposure_measurement_policy']['intake_type'], subtype)
                self.assertEqual(row['exposure_measurement_type_original'],
                                 resubmitted['exposure_measurement_type_original'])

    def test_dietary_summary_elects_alternative_after_measurement_filter(self):
        from scripts import build_summary_plots, subexposure_policy
        shared = {"PMID": "98765432", "Study": "Example 2023", "Effect Type": "RR",
                  "Quality Score": "Good", "Sample Size": 1000, "Cases": 90,
                  "Lower CI": 0.70, "Upper CI": 1.30}
        serum = {**shared, "Effect Size": 0.85, "subexposure_pooling_selected": True,
                 "exposure_measurement_type": "dietary_intake",
                 "exposure_measurement_type_original": "human_biospecimen",
                 "exposure_measurement_overridden": True}
        food = {**shared, "Effect Size": 1.05, "subexposure_pooling_selected": False,
                "subexposure_pooling_reason": subexposure_policy.OVERLAP_REASON,
                "exposure_measurement_type": "Food-frequency questionnaire"}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "studies.json"
            path.write_text(json.dumps({"studies": [serum, food]}))
            result = build_summary_plots.summarize_cache(path, "Colorectal cancer", "Soy", True)
        self.assertEqual(result["number studies"], 1)
        self.assertAlmostEqual(result["Pooled RR"], 1.05)
