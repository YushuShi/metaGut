import copy
import json
from pathlib import Path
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

    def test_policy_retains_source_fields_and_is_idempotent(self):
        source={'PMID':'1','exposure_measurement_type':'human_biospecimen','Exposure Measurement':'Blood biomarker','exposure_measurement_supporting_text':'Serum marker measured at baseline','Effect Size':1.2,'Quality Score':'Fair'}
        original=copy.deepcopy(source)
        effective=dietary.apply_row(source,'Garlic',ROOT)
        self.assertEqual(source,original)
        self.assertEqual(effective['exposure_measurement_type'],'dietary_intake')
        self.assertEqual(effective['Exposure Measurement'],'Dietary intake only')
        self.assertEqual(effective['exposure_measurement_type_original'],'human_biospecimen')
        self.assertEqual(effective['exposure_measurement_supporting_text'],source['exposure_measurement_supporting_text'])
        self.assertEqual(dietary.apply_row(effective,'Garlic',ROOT),effective)
        self.assertEqual(effective['Quality Score'],'Fair')

    def test_inherited_parent_classification_does_not_change_nutrient_child(self):
        child={'PMID':'1','Effect Size':1.2,'Lower CI':1.0,'Upper CI':1.4,'Sample Size':1000,'Effect Type':'RR','Quality Score':'Good','exposure_measurement_type':'human_biospecimen'}
        sources={'Vitamin C':[child]};graph={'Vitamin C':['Grapefruit']}
        parent=views.project(sources,'Grapefruit',True,graph)
        direct=views.project(sources,'Vitamin C',False,graph)
        self.assertEqual(parent[0]['exposure_measurement_type'],'dietary_intake')
        self.assertEqual(parent[0]['exposure_measurement_type_original'],'human_biospecimen')
        self.assertEqual(direct[0]['exposure_measurement_type'],'human_biospecimen')
        self.assertEqual(child['exposure_measurement_type'],'human_biospecimen')

    def test_future_study_row_and_prompts_use_policy(self):
        from scripts import monthly_evidence_update as monthly
        item={'pmid':'123','exposure':'Garlic','cancer':'Breast cancer' if ROOT.name=='metaFemina' else 'Colorectal cancer','authors':['Example'],'jbi':{'grade':'Fair'},'extraction':{'effect_size':1.2,'ci_lower':1.,'ci_upper':1.4,'total_n':1000,'exposure_measurement_type':'human_biospecimen','supporting_text':'Blood marker'}}
        original=copy.deepcopy(item)
        result=monthly.study_row(item)
        self.assertEqual(result['exposure_measurement_type'],'dietary_intake')
        self.assertEqual(result['exposure_measurement_type_original'],'human_biospecimen')
        self.assertEqual(item,original)
        self.assertIn(dietary.PROMPT,monthly.SECOND_SCREEN_INSTRUCTIONS)
        self.assertIn(dietary.PROMPT,monthly.FULL_TEXT_INSTRUCTIONS)

    def test_all_saved_mode_policy_rows_have_original_provenance(self):
        count=0
        for mode in ('yes','no'):
            for directory in ('Cached_results','subcategory_results'):
                for path in (views.OUT/mode/directory).rglob('*.json'):
                    packet=json.loads(path.read_text())
                    if not dietary.is_dietary_only(packet.get('exposure'),ROOT):continue
                    for row in packet.get('studies',[]):
                        count+=1
                        self.assertEqual(row['exposure_measurement_type'],'dietary_intake',str(path))
                        self.assertTrue(row['exposure_measurement_overridden'])
                        self.assertIn('exposure_measurement_original_fields',row)
        self.assertGreater(count,0)

    def test_saved_api_exposes_policy_and_cannot_override_it_in_projection(self):
        import app
        candidate=next(p for p in (views.OUT/'yes/Cached_results').glob('*/*core.json') if dietary.is_dietary_only(p.parent.name,ROOT) and json.loads(p.read_text()).get('studies'))
        packet=json.loads(candidate.read_text())
        with patch.object(app.meta_analysis,'get_analysis_data',side_effect=AssertionError('Live screening forbidden')):
            response=app.app.test_client().post('/analyze',json={'disease':packet['cancer'],'exposure':packet['exposure'],'exclude_meta':True,'include_subexposures':'yes'})
        self.assertEqual(response.status_code,200)
        self.assertTrue(all(row['exposure_measurement_type']=='dietary_intake' for row in response.get_json()['studies']))
        script=(ROOT/'static/script.js').read_text()
        self.assertIn('Dietary intake only',script)
        self.assertIn('Original source classification retained',script)
