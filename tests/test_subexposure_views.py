import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import subexposure_views as views
from scripts import exposure_taxonomy as taxonomy

ROOT=Path(__file__).resolve().parents[1]


def row(pmid, effect=1.2, quality='Good', **extra):
    return {'PMID':str(pmid),'Study':f'Author {pmid}','Quality Score':quality,'Effect Type':'RR',
            'Effect Size':effect,'Lower CI':effect*.8,'Upper CI':effect*1.2,
            'Sample Size':1000,'Cases':100,'SE':.1,'Design':'Cohort',**extra}


class SubexposurePolicyTests(unittest.TestCase):
    def test_transitive_diamond_children_visible_once_with_yes_default(self):
        graph={'A':['P'],'B':['P'],'C':['A','B']}
        sources={'P':[row(1)],'A':[row(2)],'B':[row(3)],'C':[row(4)]}
        original=copy.deepcopy(sources)
        yes=views.project(sources,'P',True,graph);no=views.project(sources,'P',False,graph)
        self.assertEqual(len(yes),4);self.assertEqual(len(no),1)
        self.assertEqual(len({r['subexposure_projection_id'] for r in yes}),4)
        for child in ['A','B','C']:
            children=views.project(sources,child,True,graph)
            self.assertTrue({r['subexposure_projection_id'] for r in children}<={r['subexposure_projection_id'] for r in yes})
        self.assertEqual(sources,original)

    def test_same_population_prefers_parent_then_adjusted_without_double_count(self):
        graph={'Child':['Parent']}
        sources={'Parent':[row(1,1.1)],'Child':[row(1,2.0),row(2,1.4),row(2,1.3,effect_adjusted=True)]}
        projected=views.project(sources,'Parent',True,graph);selected=views.selected_rows(projected)
        self.assertEqual(len(projected),4);self.assertEqual(len(selected),2)
        self.assertEqual({r['PMID']:r['Effect Size'] for r in selected},{'1':1.1,'2':1.3})
        self.assertEqual(sum(r.get('subexposure_pooling_selected') is False for r in projected),2)

    def test_missing_parent_quantities_do_not_block_eligible_child_fair_stays_visible(self):
        graph={'Child':['Parent']}
        sources={'Parent':[row(1,**{'Effect Size':None})], 'Child':[row(1),row(2,quality='Fair',ui_display_only=True,screening_status='ELIGIBLE_NOT_POOLABLE')]}
        projected=views.project(sources,'Parent',True,graph)
        self.assertEqual(len(projected),3)
        self.assertEqual([r['PMID'] for r in views.selected_rows(projected)],['1'])
        fair=next(r for r in projected if r['Quality Score']=='Fair')
        self.assertFalse(fair['subexposure_pooling_selected']);self.assertEqual(fair['screening_status'],'ELIGIBLE_NOT_POOLABLE')

    def test_cycles_fail_instead_of_infinite_projection(self):
        with self.assertRaisesRegex(ValueError,'cycle'):
            views.project({'A':[row(1)]},'A',True,{'A':['B'],'B':['A']})

    def test_canonical_taxonomy_and_colors(self):
        for name in ['Oleic acid','Erucic acid','Gamma-linolenic acid','Docosapentaenoic acid (omega-3)']:
            self.assertEqual(taxonomy.exposure_category(name,ROOT),'Fatty Acids & Lipids')
        self.assertEqual(taxonomy.exposure_category('Vitamin B6',ROOT),'B Vitamins')
        for name in ['Mediterranean diet','Western pattern diet','Gluten-free diet','Dietary plant diversity']:
            self.assertEqual(taxonomy.exposure_category(name,ROOT),'Diet')
        self.assertNotEqual(taxonomy.CATEGORY_COLORS['Diet'],taxonomy.CATEGORY_COLORS['Fatty Acids & Lipids'])
        self.assertEqual(taxonomy.CATEGORY_COLORS['B Vitamins'],'#0057B8')

    def test_saved_parent_child_superset_audit_and_source_hashes(self):
        import hashlib
        manifest=json.loads((views.OUT/'yes/manifest.json').read_text())
        self.assertGreater(manifest['parent_child_superset_checks'],0)
        for name,digest in manifest['source_sha256'].items():
            self.assertEqual(hashlib.sha256((ROOT/name).read_bytes()).hexdigest(),digest,name)
        for mode in ['yes','no']:
            for path in (views.OUT/mode/'Cached_results').glob('*/*core.json'):
                payload=json.loads(path.read_text());rows=payload['studies']
                self.assertEqual(payload['include_subexposures'],mode)
                self.assertEqual(payload['pooled_study_count'],len(views.selected_rows(rows)))
                if mode=='no':self.assertTrue(all(not r['subexposure_inherited'] for r in rows))
                self.assertTrue(all(not r['subexposure_pooling_selected'] for r in rows if r.get('Quality Score')=='Fair'))


class SubexposureAppTests(unittest.TestCase):
    def test_nav_default_yes_query_and_cookie_persist_mode(self):
        import app
        client=app.app.test_client()
        first=client.get('/')
        self.assertEqual(first.status_code,200)
        html=first.get_data(as_text=True)
        self.assertIn('id="include-subexposures"',html)
        self.assertIn('<option value="yes" selected>',html)
        self.assertNotIn('Advanced Meta-Analysis & Evidence Synthesis',html)
        self.assertNotIn('id="forest-scale-label"',html)
        self.assertNotIn('<summary>Pooling requirements</summary>',html)
        response=client.get('/?include_subexposures=no')
        self.assertIn('<option value="no" selected>',response.get_data(as_text=True))
        self.assertIn('<option value="no" selected>',client.get('/summary').get_data(as_text=True))

    def test_mode_changes_api_evidence_and_has_coherent_pool(self):
        import app
        view=ROOT/'combined/provisional_ui/subexposure_views'
        candidates=[]
        for path in (view/'yes/Cached_results').glob('*/*_true_core.json'):
            yes=json.loads(path.read_text()); no=json.loads((view/'no'/path.relative_to(view/'yes')).read_text())
            if yes.get('headline') and no.get('headline') and len(yes['studies']) > len(no['studies']): candidates.append(yes)
        group=candidates[0]
        client=app.app.test_client();responses={}
        for mode in ['yes','no']:
            with patch.object(app, 'READ_ONLY_MODE', True), patch.object(app.meta_analysis, 'get_analysis_data', side_effect=AssertionError('Live analysis forbidden in offline mode test')):
                response=client.post('/analyze',json={'disease':group['disease'],'exposure':group['exposure'],'outcome':'Incidence','exclude_meta':True,'include_subexposures':mode})
            self.assertEqual(response.status_code,200,response.get_json());data=response.get_json()
            self.assertNotIn('error',data);self.assertEqual(data['include_subexposures'],mode)
            responses[mode]=data
        self.assertGreaterEqual(len(responses['yes']['studies']),len(responses['no']['studies']))
        self.assertNotEqual(responses['yes']['headline'],responses['no']['headline'])
        self.assertTrue(any(r.get('subexposure_inherited') for r in responses['yes']['studies']))

    def test_absent_parent_and_unknown_exposure_never_start_live_screening(self):
        import app
        client=app.app.test_client()
        with patch.object(app, 'READ_ONLY_MODE', False), patch.object(app.meta_analysis, 'get_analysis_data', side_effect=AssertionError('Live analysis forbidden')) as live:
            response=client.post('/analyze',json={'disease':'Breast cancer' if ROOT.name=='metaFemina' else 'Colorectal cancer','exposure':'Unsaved test parent','exclude_meta':True,'include_subexposures':'no'})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.get_json()['studies'],[])
        self.assertEqual(response.get_json()['include_subexposures'],'no')
        live.assert_not_called()

    def test_no_mode_reanalysis_cannot_reinclude_child(self):
        import app
        child=row(9,subexposure_source='Child',direct_exposure='Child',**{'Direct Exposure':'Child'})
        with patch('scripts.subexposure_views.project',return_value=[]) as project:
            response=app.app.test_client().post('/reanalyze',json={'disease':'Breast cancer' if ROOT.name=='metaFemina' else 'Colorectal cancer','exposure':'Parent','studies':[child],'include_subexposures':'no'})
        self.assertIn('error',response.get_json())
        self.assertEqual(response.status_code,409)
        project.assert_not_called()

    def test_mode_in_nav_api_reanalysis_export_and_summary_links(self):
        script=(ROOT/'static/script.js').read_text();toggle=(ROOT/'static/subexposure-mode.js').read_text()
        self.assertGreaterEqual(script.count('include_subexposures: requestMode'),2)
        self.assertIn("'Include subexposures'",script);self.assertIn("'Source Exposure'",script)
        self.assertIn("window.history.replaceState",toggle)
        self.assertIn("url.searchParams.set('include_subexposures'",toggle)
        self.assertIn("subexposure_pooling_selected === false",script)

class SubexposureRaceTests(unittest.TestCase):
    def test_late_analysis_and_reanalysis_cannot_restore_previous_mode(self):
        script=(ROOT/'static/script.js').read_text()
        toggle=(ROOT/'static/subexposure-mode.js').read_text()
        self.assertIn("window.dispatchEvent(new Event('subexposuremodechange'))",toggle)
        self.assertIn("currentStudies.length || !elements.loading.classList.contains('hidden')",script)
        self.assertGreaterEqual(script.count('requestSequence !== analysisSequence || requestMode !== window.includeSubexposures()'),3)
        self.assertIn("if (requestSequence === analysisSequence) elements.loading.classList.add('hidden')",script)
