import copy
import math
import unittest
from scripts.key_comparison_policy import *

class ComparisonPolicyTests(unittest.TestCase):
    def estimate(self,**changes):return {'total_n':1000,'effect_type':'HR','effect_size':.8,'ci_lower':.65,'ci_upper':.98,**changes}
    def record(self,ex=None,**changes):return {'final_status':'INCLUDE_META','extraction':ex or self.estimate(),**changes}
    def test_numeric_formatting_and_rounding(self):
        for a,b in [('1','1.00'),(2.541,2.54),(.12345,.123),(1.104,1.1)]:self.assertTrue(numeric_equal(a,b),(a,b))
        for a,b in [(1,1.4),(.002,.003),(2.54,2.56),(1.1,1.14)]:self.assertFalse(numeric_equal(a,b),(a,b))
        self.assertTrue(numeric_equal('1,000','1000.0','count'))
        self.assertFalse(numeric_equal(1000,1001,'count'))
    def test_missing_key_is_not_filled(self):
        r=compare_context(self.record(self.estimate(total_n=None)),self.record())
        self.assertEqual(r['pairs'][0]['differences'],['total_n'])
        merged,fills=merge_missing_fields({'total_n':None,'effect_size':None,'design':None},{'total_n':1000,'effect_size':.8,'design':'cohort'})
        self.assertIsNone(merged['total_n']);self.assertIsNone(merged['effect_size']);self.assertEqual(merged['design'],'cohort')
    def test_nonkey_disagreement_ignored_and_false_is_valid(self):
        a=self.record(self.estimate(design='cohort',needs_inversion=False));b=self.record(self.estimate(design='case control',needs_inversion=True))
        self.assertFalse(compare_context(a,b)['has_key_discrepancy'])
        merged,_=merge_missing_fields(a['extraction'],b['extraction']);self.assertIs(merged['needs_inversion'],False)
    def test_wald_formula_and_matching_source(self):
        e=self.estimate();p=wald_p_value(e)
        se=(math.log(.98)-math.log(.65))/(2*1.959963984540054)
        expected=math.erfc(abs(math.log(.8)/se)/math.sqrt(2))
        self.assertAlmostEqual(p,expected,places=14)
        result=resolve_p_value({**e,'p_value':round(p,3)},{**e,'p_value':.5})
        self.assertEqual(result['matching_source'],'chatgpt')
        self.assertAlmostEqual(result['combined_p_value'],expected,places=14)
    def test_wald_handles_bounds_and_neither_match(self):
        e=self.estimate()
        result=resolve_p_value({**e,'p_value':.05,'p_value_relation':'<'},{**e,'p_value':.6})
        self.assertEqual(result['matching_source'],'chatgpt')
        result=resolve_p_value({**e,'p_value':.7},{**e,'p_value':.6})
        self.assertEqual(result['matching_source'],'neither')
        self.assertIsNotNone(result['combined_p_value'])
        self.assertIsNone(wald_p_value(self.estimate(effect_type=None)))
    def test_additive_wald_and_ambiguous_scale(self):
        e=self.estimate(effect_type='MD',effect_size=-2,ci_lower=-3.96,ci_upper=-.04)
        self.assertAlmostEqual(wald_p_value(e),math.erfc(2/math.sqrt(2)),places=5)
        self.assertIsNone(wald_p_value(self.estimate(effect_type='correlation')))
        self.assertIsNone(resolve_p_value(self.estimate(effect_type='MD',p_value=.5),self.estimate(p_value=.05))['wald_p_value'])
    def test_pairing_does_not_depend_on_estimate_order(self):
        a=self.record(self.estimate(),additional_extractions=[self.estimate(effect_size=1.2,ci_lower=1.1,ci_upper=1.4,total_n=2000)])
        b=self.record(a['additional_extractions'][0],additional_extractions=[a['extraction']])
        result=compare_context(a,b);self.assertFalse(result['has_key_discrepancy'])
        self.assertEqual([(p['chatgpt_index'],p['claude_gemini_index']) for p in result['pairs']],[(0,1),(1,0)])
    def test_excluded_and_extra_records(self):
        excluded={'final_status':'EXCLUDE','extraction':self.estimate()}
        self.assertEqual(compare_context(excluded,excluded)['pairs'],[])
        r=compare_context(self.record(),excluded)
        self.assertEqual(r['pairs'][0]['differences'],['total_n','effect_type','effect_size','ci','poolability_status'])
        self.assertIsNone(r['pairs'][0]['claude_gemini'])
    def test_readonly_and_nonkey_nested_fill(self):
        preferred={'extraction':self.estimate(),'evidence':{'context':None},'design':'NA','raw_response':{'context':None}}
        donor={'extraction':self.estimate(effect_size=1.2),'evidence':{'context':'population'},'design':'cohort','raw_response':{'context':'model'}}
        before=copy.deepcopy(preferred);merged,fills=merge_missing_fields(preferred,donor)
        self.assertEqual(preferred,before);self.assertEqual(merged['extraction']['effect_size'],.8)
        self.assertEqual(merged['evidence']['context'],'population');self.assertEqual(merged['raw_response'],preferred['raw_response'])
    def test_missing_effect_type_can_use_valid_other_type_for_wald(self):
        a=self.estimate(p_value=.03);b=self.estimate(effect_type=None,p_value=.5)
        self.assertIsNotNone(resolve_p_value(a,b)['wald_p_value'])

if __name__=='__main__':unittest.main()
