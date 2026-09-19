#!/usr/bin/env python3
"""Rebuild only summary plots affected by the endpoint exclusions."""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts import build_summary_plots as summary
from scripts import human_endpoint_decisions as decisions

AUDIT = ROOT / "outputs/incidence_endpoint_2026-09-19"
BACKUP = AUDIT / "before"
VIEWS = {
    "yes": ROOT / "combined/provisional_ui/subexposure_views/yes",
    "no": ROOT / "combined/provisional_ui/subexposure_views/no",
}
SCOPES = {
    "esophagus_cancer": "Esophagus cancer",
    "liver_and_intrahepatic_bile_duct_cancer":
        "Liver and intrahepatic bile duct cancer",
    "liver_hepatocellular_carcinoma": "Liver hepatocellular carcinoma",
}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_rows(path):
    book = load_workbook(path, read_only=True, data_only=True)
    sheet = book.active
    values = sheet.iter_rows(values_only=True)
    headers = next(values)
    rows = []
    for cells in values:
        row = dict(zip(headers, cells))
        if not row.get("Exposure"):
            continue
        row["category"] = summary.exposure_category(row["Exposure"])
        rows.append(row)
    book.close()
    return rows


def backup(path):
    if not path.exists():
        return
    target = BACKUP / path.relative_to(ROOT)
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def plot_targets(plot_root, filename, languages):
    for locale in languages:
        pdf = summary._localized_plot_path(plot_root, filename, locale)
        yield pdf
        yield pdf.with_suffix(".png")


report = {"version": decisions.VERSION, "views": {}, "outputs": []}
for mode, view_root in VIEWS.items():
    plot_root = view_root / "Plot"
    manifest_path = plot_root / "summary_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    languages = tuple(manifest["languages"])
    view_report = {"scopes": {}}
    for scope_slug, disease in SCOPES.items():
        datasets = {}
        for name in ("combined", "dietary"):
            filename = f"exposures_meta_analysis_{scope_slug}_{name}.xlsx"
            datasets[name] = read_rows(plot_root / filename)
            manifest["scopes"][scope_slug]["workbooks"][name].update(
                available=bool(datasets[name]), exposure_count=len(datasets[name]))
        plots = {}
        for name, (dataset, direction, dietary) in {
            "forest-protective": ("combined", "protective", False),
            "forest-harmful": ("combined", "harmful", False),
            "forest-protective-dietary": ("dietary", "protective", True),
            "forest-harmful-dietary": ("dietary", "harmful", True),
        }.items():
            suffix = f"{scope_slug}_dietary" if dietary else scope_slug
            filename = f"forest_{direction}_{suffix}.pdf"
            for target in plot_targets(plot_root, filename, languages):
                backup(target)
            localized = {}
            count = 0
            for locale in languages:
                target = summary._localized_plot_path(plot_root, filename, locale)
                locale_count = summary.forest_plot(
                    target, datasets[dataset], disease, direction, dietary, locale)
                if locale_count:
                    localized[locale] = str(target.relative_to(plot_root))
                if locale == "en":
                    count = locale_count
            plots[name] = {"filename": filename, "available": count > 0,
                           "exposure_count": count, "locales": localized}
        for name, kind in (("effect-heterogeneity", "effect"),
                           ("egger-heterogeneity", "egger")):
            filename = f"plot_{'es' if kind == 'effect' else 'eggers'}_vs_heterogeneity_{scope_slug}.pdf"
            for target in plot_targets(plot_root, filename, languages):
                backup(target)
            localized = {}
            count = 0
            for locale in languages:
                target = summary._localized_plot_path(plot_root, filename, locale)
                locale_count = summary.heterogeneity_plot(
                    target, datasets["combined"], disease, kind, locale)
                if locale_count:
                    localized[locale] = str(target.relative_to(plot_root))
                if locale == "en":
                    count = locale_count
            plots[name] = {"filename": filename, "available": count > 0,
                           "exposure_count": count, "locales": localized}
        manifest["scopes"][scope_slug]["plots"] = plots
        view_report["scopes"][scope_slug] = {
            "combined_exposures": len(datasets["combined"]),
            "dietary_exposures": len(datasets["dietary"]),
            "plot_counts": {key: value["exposure_count"] for key, value in plots.items()},
        }
    manifest["human_endpoint_decision_version"] = decisions.VERSION
    backup(manifest_path)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    for path in sorted(plot_root.rglob("*.pdf")):
        if path.relative_to(plot_root).parts[0] == "locales" or any(
                scope in path.name for scope in SCOPES):
            report["outputs"].append({"path": str(path.relative_to(ROOT)),
                                      "sha256": sha(path)})
    view_report["manifest_sha256"] = sha(manifest_path)
    report["views"][mode] = view_report

top_path = ROOT / "combined/provisional_ui/manifest.json"
top = json.loads(top_path.read_text())
for mode, view_root in VIEWS.items():
    summary_manifest = json.loads((view_root / "Plot/summary_manifest.json").read_text())
    top.setdefault("summary_modes", {})[mode] = {
        "scopes": len(summary_manifest["scopes"]),
        "pdfs": len(list((view_root / "Plot").rglob("*.pdf"))),
    }
backup(top_path)
top_path.write_text(json.dumps(top, indent=2) + "\n")

(AUDIT / "summary_plot_report.json").write_text(
    json.dumps(report, indent=2) + "\n")
print(json.dumps({"views": list(report["views"]),
                  "pdf_receipts": len(report["outputs"])}, indent=2))
