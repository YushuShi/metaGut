#!/usr/bin/env python3
"""Prepare saved-view summary rows without authoring spreadsheet files."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts import build_summary_plots as summary

SCOPES = {
    "esophagus_cancer": ("Esophagus cancer", "alcohol"),
    "liver_and_intrahepatic_bile_duct_cancer":
        ("Liver and intrahepatic bile duct cancer", "bcaas"),
    "liver_hepatocellular_carcinoma":
        ("Liver hepatocellular carcinoma", "bcaas"),
}
VIEWS = {
    "combined_yes": ROOT / "combined/subexposure_views/yes",
    "combined_no": ROOT / "combined/subexposure_views/no",
    "provisional_yes": ROOT / "combined/provisional_ui/subexposure_views/yes",
    "provisional_no": ROOT / "combined/provisional_ui/subexposure_views/no",
}


def main():
    result = {"columns": summary.COLUMNS, "views": {}}
    for view_id, view_root in VIEWS.items():
        view = {"root": str(view_root.relative_to(ROOT)), "scopes": {}}
        for slug, (disease, exposure) in SCOPES.items():
            datasets = {}
            for name, dietary in (("combined", False), ("dietary", True)):
                path = (view_root / "Cached_results" / exposure /
                        f"{slug}_incidence_true_all.json")
                datasets[name] = summary.summarize_cache(
                    path, disease, exposure, dietary)
            view["scopes"][slug] = {
                "label": disease, "exposure": exposure, "datasets": datasets}
        result["views"][view_id] = view
    target = Path(__file__).with_name("summary_rows_after.json")
    target.write_text(json.dumps(result, indent=2, ensure_ascii=False,
                                 allow_nan=False) + "\n", encoding="utf-8")
    print(target)


if __name__ == "__main__":
    main()
