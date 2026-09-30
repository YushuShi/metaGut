#!/usr/bin/env python3
"""Verify released multi-cancer workbooks against their saved evidence rows."""
import json,math,subprocess,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts import install_multicancer_revision as io
from scripts import multicancer_revision as revision
from scripts import subexposure_policy as policy


def validate():
    import pandas as pd
    from scripts import build_summary_plots as builder
    from scripts import provisional_ui_runtime
    packet=revision.load(ROOT/'combined')
    report=io.read(ROOT/'combined/multicancer_review/application_report.json')
    if not report.get('summaries_rebuilt'):
        raise ValueError('Summary generation has not completed.')
    for group in ['summary_input_sha256','summary_artifact_sha256','source_packets_verified_unchanged']:
        for relative,expected in report[group].items():
            if io.sha(ROOT/relative)!=expected:
                raise ValueError('Release source/artifact checksum mismatch: '+relative)
    if not provisional_ui_runtime.ready(ROOT):
        raise ValueError('Current provisional release source hashes are inconsistent.')
    scopes={(e['record']['exposure'],e['record']['cancer']) for e in packet['entries']}
    checked=0;found=0;books={}
    for base in ['combined','combined/provisional_ui']:
        for mode in ['yes','no']:
            view=ROOT/base/'subexposure_views'/mode
            if hasattr(builder,'SUBEXPOSURE_MODE'):builder.SUBEXPOSURE_MODE=mode
            for exposure,disease in sorted(scopes):
                path=view/'Cached_results'/policy.key(exposure)/(policy.key(disease)+'_incidence_true_all.json')
                for dietary in [False,True]:
                    expected=builder.summarize_cache(path,disease,policy.key(exposure),dietary)
                    workbook=view/'Plot'/('exposures_meta_analysis_'+policy.key(disease)+('_dietary' if dietary else '_combined')+'.xlsx')
                    if workbook not in books:books[workbook]=pd.read_excel(workbook)
                    frame=books[workbook];actual=frame[frame['Exposure']==policy.key(exposure)]
                    if expected is None:
                        if not actual.empty:raise ValueError('Unexpected workbook exposure: '+str(workbook)+' '+exposure)
                    else:
                        if len(actual)!=1:raise ValueError('Missing/duplicate workbook exposure: '+str(workbook)+' '+exposure)
                        row=actual.iloc[0]
                        for key in ['number studies','Pooled RR','lower CI RR','upper CI RR','lower PI RR','upper PI RR','total N','total Cases']:
                            value=expected[key]
                            if value is None or (isinstance(value,float) and not math.isfinite(value)):
                                if not pd.isna(row[key]):raise ValueError('Unexpected workbook value '+key)
                            elif not math.isclose(float(row[key]),float(value),rel_tol=1e-10,abs_tol=1e-10):
                                raise ValueError('Workbook differs from saved source rows: '+str(workbook)+' '+exposure+' '+key)
                        found+=1
                    checked+=1
    result={'version':revision.VERSION,'base_commit':subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
            'reviewed_contexts':len(packet['entries']),'source_bound_effect_rows':report['candidate_effect_rows'],'poolable_effect_rows':report['poolable_effect_rows'],
            'workbook_scope_checks':checked,'verified_present_workbook_rows':found,'verified_workbooks':len(books),'verified_summary_inputs':len(report['summary_input_sha256']),
            'summary_source_and_artifact_hashes_verified':True,'historical_model_sources_unchanged':True,'provisional_runtime_ready':True,
            'reproduction_commands':['python scripts/install_multicancer_revision.py --skip-summaries','python scripts/refresh_multicancer_summaries.py --workers 2','python scripts/validate_multicancer_release.py']}
    io.write(ROOT/'combined/multicancer_review/release_validation.json',result)
    print(json.dumps(result,indent=2))
    return result


if __name__=='__main__':validate()
