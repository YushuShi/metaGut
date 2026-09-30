DISEASE = 'Colorectal cancer'
from copy import deepcopy
import pandas as pd
import pytest
from scripts import p_value_guard, relaxed_poolability
from scripts.trend_ci_policy import guard_row


def extracted(**changes):
    return {'effect_type': 'RR', 'effect_size': 1.8, 'ci_lower': 1.2683, 'ci_upper': 2.5546,
            'p_value': .001, 'standard_error': .179, 'ci_method': '95% Wald CI from effect and two-sided p value on the log scale',
            'supporting_text': {'effect_size': 'Risk was 1.8 (p for trend = 0.001).'}, **changes}


def test_trend_derived_interval_is_retracted_before_inversion_shortcut():
    row=extracted(inversion_applied=True)
    original=deepcopy(row)
    relaxed_poolability.complete(row)
    assert row['ci_lower'] is None and row['ci_upper'] is None and row['standard_error'] is None
    assert row['effect_size']==original['effect_size'] and row['p_value']==original['p_value']
    assert row['supporting_text']==original['supporting_text']
    assert row['p_value_ci_retraction']['source_evidence']
    again=deepcopy(row);relaxed_poolability.complete(row)
    assert row==again


def test_parent_excerpt_blocks_future_trend_imputation():
    row=extracted(ci_lower=None,ci_upper=None,ci_method=None,supporting_text={})
    p_value_guard.attach_context(row,{'supporting_text':{'effect':'Risk1.8; P = 0.001 for trend.'}})
    relaxed_poolability.complete(row)
    assert row['ci_lower'] is None and row['ci_upper'] is None


def test_independently_reported_interval_survives_matching_trend_p():
    row=extracted(ci_method=None,supporting_text={'effect_size':'RR1.8; 95% CI1.2–2.7; p for trend0.001.','confidence_interval':'Reported95% CI1.2–2.7.'},ci_lower=1.2,ci_upper=2.7)
    original=deepcopy(row);assert not p_value_guard.retract_trend_ci(row)
    assert row['ci_lower']==1.2 and row['ci_upper']==2.7
    assert row['p_value']==original['p_value']


def test_different_trend_p_does_not_remove_target_interval():
    row=extracted(supporting_text={'effect_size':'Contrast p=0.001; P for trend=0.04.'})
    assert not p_value_guard.retract_trend_ci(row)
    assert row['ci_lower']==1.2683


def test_serialized_wald_marker_without_method_and_reported_control():
    row={'PMID':'16201844','Effect Size':1.15,'Lower CI':.9642,'Upper CI':1.3716,'P Value':.12,'SE':.08989,
         'extraction_supporting_text':{'p_value':'P for trend =0.12','confidence_interval':'Computed from the reported ratio effect and two-sided p value using a95% Wald interval on the log scale.'}}
    updated=guard_row(row)
    assert updated['Lower CI'] is None and updated['Upper CI'] is None and updated['SE'] is None
    assert updated['display_only'] is True and updated['P Value']==.12
    assert row['Lower CI']==.9642
    ordinary={'Effect Size':1.2,'Lower CI':1.05,'Upper CI':1.4,'p_value_ci_retraction':'-'}
    assert guard_row(ordinary)==ordinary


def test_analysis_keeps_retracted_row_visible_without_pooling_it():
    import meta_analysis
    base={'Study':'Test','Effect Type':'RR','Sample Size':1000,'Cases':50,'Quality Score':'Good','Primary Estimate':True,'comparison_type':'High versus low'}
    bad={**base,'PMID':'1','Effect Size':1.8,'Lower CI':1.2683,'Upper CI':2.5546,'SE':.179,'P Value':.001,
         'extraction_supporting_text':{'p_value':'p for trend=0.001','confidence_interval':'Computed from ratio effect and p value using a95% Wald interval.'}}
    good={**base,'Study':'Reported','PMID':'2','Effect Size':1.2,'Lower CI':1.05,'Upper CI':1.4,'SE':.0734}
    frame=pd.DataFrame([bad,good])
    result=meta_analysis.perform_meta_analysis(frame,DISEASE,'Vitamin A',df_all=frame,generate_plots=False,exclude_meta=True)
    assert result.get('headline',{}).get('pooled_es')==pytest.approx(1.2,abs=.005)
    kept=next(r for r in result['studies'] if r['PMID']=='1')
    assert pd.isna(kept['Lower CI']) and pd.isna(kept['Upper CI'])
    assert kept['p_value_ci_retraction']['source_evidence']


def test_exact_saved_projection_proof_retracts_only_matching_interval():
    from scripts.trend_ci_policy import guard_row
    source = dict(effect_size=1.5, ci_lower=1.1, ci_upper=2.0, p_value=.03,
                  ci_method="95% Wald CI from effect and two-sided p value on the log scale",
                  supporting_text={"p_value": "P for trend = .03"})
    row = {"Effect Size": 1.5, "Lower CI": 1.1, "Upper CI": 2.0,
           "combined_source_extraction": source}
    result = guard_row(row)
    assert result["Lower CI"] is None and result["Upper CI"] is None
    assert result["combined_source_extraction"] == source
    assert result["p_value_ci_retraction"]["copied_from"] == "combined_source_extraction"
    mismatch = dict(row, **{"Lower CI": 1.2})
    assert guard_row(mismatch) == mismatch


def test_nonmalignant_prompt_does_not_require_primary_cancer():
    import ast, re
    from pathlib import Path
    source = Path("scripts/run_nonmalignant_extension.py").read_text()
    fn = next(x for x in ast.parse(source).body if isinstance(x, ast.FunctionDef) and x.name == "scoped_prompt")
    namespace = {"re": re}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "scoped_prompt", "exec"), namespace)
    prompt = "Multiple\ncancers are eligible only when the requested primary site/subtype is separable."
    result = namespace["scoped_prompt"](prompt, "Requested nonmalignant disease incidence.")
    assert "Multiple disease outcomes are eligible" in result
    assert "primary site/subtype" not in result


def test_carried_context_is_stable_through_replay_and_keeps_explicit_p_label():
    row = {"p_value": .03}
    parent = {"p_value_reported_as": "P for trend = .03", "supporting_text": {"effect": "Risk1.5; trend P=.03"}}
    p_value_guard.attach_context(row, parent)
    before = deepcopy(row)
    for _ in range(4):
        p_value_guard.attach_context(row, row)
    assert row == before
    assert p_value_guard.trend_evidence(row)


def test_trend_test_comma_p_retracts_source_ci():
    row = extracted(effect_size=.59, ci_lower=.3782624796721628, ci_upper=.9202604506312536,
                    p_value=.02, supporting_text='RRs were 1.00, 0.90, and 0.59 (trend test, P = 0.02).')
    assert p_value_guard.retract_trend_ci(row)
    assert row['ci_lower'] is None and row['ci_upper'] is None


def test_trend_threshold_power_notation_retracts_source_ci():
    row = extracted(effect_size=1.8, ci_lower=1.3386709583914989, ci_upper=2.4203109656558723,
                    p_value=0.0001, ci_source_p_value='<0.0001',
                    supporting_text='Chocolate consumption showed an increasing risk trend with an odds ratio of 1.8 per 10 g average daily intake (p less than 10(-4)).')
    assert p_value_guard.retract_trend_ci(row)
    assert row['ci_lower'] is None and row['ci_upper'] is None


def test_trend_threshold_different_p_preserves_ci():
    row = extracted(effect_size=1.8, ci_lower=1.33, ci_upper=2.42, p_value=.03,
                    supporting_text='An increasing risk trend was seen (p less than 10(-4)).')
    assert not p_value_guard.retract_trend_ci(row)
    assert row['ci_lower'] == 1.33


def test_serialized_cache_with_only_source_p_text_is_retracted():
    row = {'PMID': '9521437', 'Effect Size': .59,
           'Lower CI': .3782624796721628, 'Upper CI': .9202604506312536,
           'extraction_supporting_text': {
               'effect_size': 'RRs were 1.00, 0.90, and 0.59 (trend test, P = 0.02).',
               'p_value': '0.02',
               'confidence_interval': 'Computed from the reported ratio effect and two-sided p value using a 95% Wald interval on the log scale.'}}
    updated = guard_row(row)
    assert updated['Lower CI'] is None and updated['Upper CI'] is None
