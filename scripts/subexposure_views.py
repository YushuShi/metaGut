"""Build reproducible Yes/No exposure-hierarchy UI views from saved direct evidence."""
from __future__ import annotations
import argparse
from collections import defaultdict
import contextlib
import copy
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import math

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import subexposure_policy as policy
from scripts import dietary_only_policy as dietary
import meta_analysis
import pandas as pd

VERSION = "subexposure-views-2026-09-05-v1"
OUT = ROOT / "data/subexposure_views"


def write(path, value):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(clean_json(value), indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    tmp.replace(path)


def clean_json(value):
    if isinstance(value, dict): return {k: clean_json(v) for k,v in value.items()}
    if isinstance(value, (list, tuple)): return [clean_json(v) for v in value]
    if hasattr(value, "item"): return clean_json(value.item())
    if isinstance(value, float) and not math.isfinite(value): return None
    return value


def eligible(row):
    if row.get("ui_display_only") is True: return False
    if row.get("screening_status") in {"EXCLUDE", "ELIGIBLE_NOT_POOLABLE", "PENDING_MANUAL_REVIEW", "UNRESOLVED_R3", "MR_SEPARATE"}: return False
    return policy.eligible_for_selection(row)


def project(sources, target, include=True, hierarchy=None):
    hierarchy = hierarchy if hierarchy is not None else json.loads((ROOT / "data/exposure_hierarchy.json").read_text())
    rows = policy.project_rows(sources, target, hierarchy, include=include, eligible=eligible)
    for row in rows:
        row["source_exposure"] = row["subexposure_source"]
        row["include_subexposures"] = "yes" if include else "no"
    return [dietary.apply_row(row, target, ROOT) for row in rows]


def selected_rows(rows):
    return [copy.deepcopy(r) for r in rows if r.get("subexposure_pooling_selected") is True and eligible(r)]


def submitted_rows(rows, exposure, include):
    sources = defaultdict(list)
    for row in rows:
        source = row.get("subexposure_source") or row.get("Direct Exposure") or row.get("direct_exposure") or exposure
        sources[source].append(row)
    projected = project(sources, exposure, include)
    return selected_rows(policy.analysis_candidates(projected))


def pooling_identity(rows):
    return sorted(policy.row_identity(r, r.get("Direct Exposure") or r.get("direct_exposure") or "") for r in rows)


def calculate(rows, disease, exposure, mode, output, generate_plots=False, subtype=None):
    pooled_rows = selected_rows(rows if subtype else policy.analysis_candidates(rows))
    empty = {"success": True, "pooled_study_count": 0, "headline": None, "plot_url": None,
             "funnel_plot_url": None, "baujat_plot_url": None,
             "summary_html": "<p>No independent estimates meet the pooling criteria.</p>"}
    if not pooled_rows:
        return empty
    if subtype:
        import subcategory_analysis as sub
        estimates=[]
        for row in pooled_rows:
            estimate=sub._estimate(row)
            if estimate is None:continue
            estimates.append({"study":row.get("Study") or str(row.get("PMID")), "pmid":str(row.get("PMID")),
                              **estimate, "lifetime_risk_percent":subtype.get("estimated_lifetime_probability_us_women_percent")})
        headline=sub._pool(estimates)
        result={"success":True,"headline":headline, "plot_url":None,"funnel_plot_url":None,"baujat_plot_url":None,
                "summary_html":"<p>Independent cancer-subtype estimates are pooled for the selected exposure mode.</p>"}
        if generate_plots:
            folder=output/"static"/"subcategories"/subtype["major_site_id"]/subtype["subcategory_slug"]
            for name,fn in [("forest",sub._forest_plot),("funnel",sub._funnel_plot),("baujat",sub._baujat_plot)]:
                filename=policy.key(exposure)+"_"+name+".png";path=folder/filename
                fn(path, f"{exposure} and {disease}", estimates, headline)
                if path.exists():result[{"forest":"plot_url","funnel":"funnel_plot_url","baujat":"baujat_plot_url"}[name]]=f"subexposure-assets/{mode}/subcategories/{subtype['major_site_id']}/{subtype['subcategory_slug']}/{filename}"
        return result
    frame=pd.DataFrame(pooled_rows)
    for col in ("Effect Size","Lower CI","Upper CI","SE","Cases","Estimated Cases"):
        if col in frame:frame[col]=pd.to_numeric(frame[col],errors="coerce")
    with contextlib.redirect_stdout(io.StringIO()):
        result=meta_analysis.perform_meta_analysis(frame,disease,exposure,exclude_meta=True,df_all=pd.DataFrame(rows),
                generate_plots=generate_plots,return_pooling_rows=True,
                plot_output_root=str(output/"static"),plot_url_prefix=f"subexposure-assets/{mode}")
    if result.get("error") == "No conventional non-genetic evidence was identified.":
        return empty
    if not result.get("success"):raise RuntimeError(f"{disease}/{exposure}: {result}")
    result["pooled_study_count"] = len(result.pop("pooling_rows", []))
    return result


def build(source_root=None, output_root=None, generate_plots=False):
    femina=ROOT.name=="metaFemina"
    source_root=Path(source_root or (ROOT/"combined/Cached_results" if femina else ROOT/"Cached_results"))
    output_root=Path(output_root or OUT)
    hierarchy=json.loads((ROOT/"data/exposure_hierarchy.json").read_text())
    inventories=defaultdict(dict); original={}; source_hashes={}
    for path in sorted(source_root.glob("*/*_incidence_true_core.json")):
        payload=json.loads(path.read_text()); cancer=payload.get("cancer")
        if not cancer:continue
        exposure=payload.get("exposure") or path.parent.name
        scope=("parent",cancer)
        inventories[scope][exposure]=policy.direct_rows(payload.get("studies") or [],exposure)
        original[(scope,policy.key(exposure))]=(payload,path.name,None)
        source_hashes[str(path.relative_to(ROOT))]=hashlib.sha256(path.read_bytes()).hexdigest()
    if femina:
        for path in sorted((ROOT/"combined/subcategory_results").glob("*/*/*.json")):
            payload=json.loads(path.read_text()); scope_meta=payload.get("scope") or {}
            cancer=scope_meta.get("subcategory_label") or payload.get("cancer")
            exposure=payload.get("exposure") or path.stem
            scope=("subcategory", path.parent.parent.name, path.parent.name, cancer)
            inventories[scope][exposure]=policy.direct_rows(payload.get("studies") or [],exposure)
            original[(scope,policy.key(exposure))]=(payload,path.name,scope_meta)
            source_hashes[str(path.relative_to(ROOT))]=hashlib.sha256(path.read_bytes()).hexdigest()
    reports={}
    for include in (False,True):
        mode="yes" if include else "no";out=output_root/mode;groups=[];files=[];max_checks=0
        for scope,sources in sorted(inventories.items()):
            targets=set(sources)
            for parents in hierarchy.values(): targets.update(p for p in parents if any(policy.key(x) in {policy.key(s) for s in sources} for x in policy.descendants(p,hierarchy)))
            for target in sorted(targets):
                projected=project(sources,target,include,hierarchy)
                old_info=original.get((scope,policy.key(target)))
                if not projected and old_info is None:continue
                old=copy.deepcopy(old_info[0]) if old_info else {}
                subtype=(old_info[2] if old_info else None) if scope[0]=="subcategory" else None
                if scope[0]=="subcategory" and subtype is None:
                    subtype=next(meta for (s,e),(p,n,meta) in original.items() if s==scope and meta)
                cancer=scope[-1];pool=selected_rows(projected)
                old_pool=[r for r in (old.get("studies") or []) if eligible(r) and r.get("hierarchy_inherited") is not True and r.get("Hierarchy Inherited") is not True and r.get("Pool in Parent Meta-Analysis") is not False and r.get("pool_in_parent_meta_analysis") is not False]
                changed=pooling_identity(pool)!=pooling_identity(old_pool)
                # An identical source list can have a different winner or baseline
                # under today's selection policy. Never reuse an old headline.
                result=calculate(projected,cancer,target,mode,out,generate_plots,subtype)
                count=result.get("pooled_study_count", len(pool))
                changed=changed or count != len(old_pool)
                result={**old,**result,"studies":projected,"exposure":target,"cancer":cancer,"include_subexposures":mode,
                        "subexposure_view_version":VERSION,"pooled_study_count":count,"success":True,
                        "subexposure_sources":sorted({r['subexposure_source'] for r in projected}),
                        "subexposure_pooling_policy":"Select the target population, highest versus lowest eligible exposure categories and most fully adjusted model. Retain the latest eligible report per identified cohort.",
                        "source_screening_unchanged":True}
                result.pop("error",None)
                if subtype:
                    result["scope"]=subtype;result["direct_ncbi_subcategory_search"]=True
                    path=out/"subcategory_results"/scope[1]/scope[2]/(policy.key(target)+".json")
                    write(path,result);files.append(str(path.relative_to(output_root)))
                else:
                    for suffix in ("core","all"):
                        path=out/"Cached_results"/policy.key(target)/(policy.key(cancer)+f"_incidence_true_{suffix}.json")
                        write(path,result);files.append(str(path.relative_to(output_root)))
                if include:
                    parent_ids={policy.row_identity(r,r['subexposure_source']) for r in projected}
                    for child in policy.descendants(target,hierarchy):
                        child_rows=project(sources,child,True,hierarchy)
                        assert {policy.row_identity(r,r['subexposure_source']) for r in child_rows}<=parent_ids,(scope,target,child)
                        max_checks+=1
                groups.append({"scope":list(scope),"exposure":target,"table_rows":len(projected),"pooled_studies":count,"pooling_changed":changed,
                               "inherited_rows":sum(r['subexposure_inherited'] for r in projected)})
        reports[mode]={"version":VERSION,"mode":mode,"groups":groups,"cache_files":len(files),"parent_child_superset_checks":max_checks,
                       "source_sha256":source_hashes,"generated_files":files}
        write(out/"manifest.json",reports[mode])
    write(output_root/"application_summary.json",{m:{k:v for k,v in r.items() if k not in {'source_sha256','generated_files','groups'}} for m,r in reports.items()})
    return reports


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--generate-plots',action='store_true');parser.add_argument('--source-root',type=Path);parser.add_argument('--output-root',type=Path)
    args=parser.parse_args();reports=build(args.source_root,args.output_root,args.generate_plots)
    print(json.dumps({m:{"groups":len(r['groups']),"cache_files":r['cache_files'],"changed_pools":sum(g['pooling_changed'] for g in r['groups']),"superset_checks":r['parent_child_superset_checks']} for m,r in reports.items()},indent=2))

if __name__=='__main__':main()
