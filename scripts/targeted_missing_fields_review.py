#!/usr/bin/env python3
"""Retry PMC extraction for Moderate/Good records missing core meta-analysis fields."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import monthly_evidence_update as monthly


TARGET_FIELDS = ("total_n", "effect_size", "ci_lower", "ci_upper")
TARGET_SUBDIRECTORY = "targeted_moderate_good_missing_fields"


def qualifies(item: dict[str, Any]) -> bool:
    extraction = item.get("extraction") or {}
    return bool(
        item.get("full_text_status") == "ELIGIBLE_NOT_POOLABLE"
        and (item.get("jbi") or {}).get("grade") in {"Moderate", "Good"}
        and str(item.get("pmcid") or "").strip()
        and any(extraction.get(field) is None for field in TARGET_FIELDS)
    )


def prepare_target_packet(output_dir: Path) -> tuple[Path, dict[str, Any]]:
    final_packet = monthly.load_json(output_dir / "final_screening.json", {})
    second_packet = monthly.load_json(output_dir / "second_screen.json", {})
    targets = [item for item in final_packet.get("results", []) if qualifies(item)]
    target_ids = {item["context_id"] for item in targets}
    selected_second = [
        item
        for item in second_packet.get("results", [])
        if item.get("context_id") in target_ids
    ]
    selected_ids = {item.get("context_id") for item in selected_second}
    missing_ids = sorted(target_ids - selected_ids)
    if missing_ids:
        raise RuntimeError(
            f"Targeted review could not locate {len(missing_ids)} second-screen context(s)"
        )

    target_dir = output_dir / TARGET_SUBDIRECTORY
    target_second = dict(second_packet)
    target_second["results"] = selected_second
    target_second["include"] = len(selected_second)
    target_second["needs_full_text"] = len(selected_second)
    target_second["pmcid_full_text_candidates"] = len(selected_second)
    target_second["targeted_review"] = {
        "jbi_grades": ["Moderate", "Good"],
        "missing_any": list(TARGET_FIELDS),
        "contexts": len(targets),
        "unique_pmids": len({item["pmid"] for item in targets}),
        "unique_pmcids": len({item["pmcid"] for item in targets}),
    }
    monthly.save_json(target_dir / "second_screen.json", target_second)
    return target_dir, target_second["targeted_review"]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--force", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    target_dir, estimate = prepare_target_packet(args.output_dir)
    print(json.dumps({"target_dir": str(target_dir), **estimate}, indent=2), flush=True)
    if args.prepare_only:
        return 0
    packet = monthly.full_text_review(target_dir, force=args.force)
    print(
        json.dumps(
            {
                "targeted_review_complete": True,
                "contexts": packet.get("contexts"),
                "pmc_articles": packet.get("pmc_articles"),
                "llm_review_groups": packet.get("llm_review_groups"),
                "status_counts": packet.get("status_counts"),
                "unresolved_failures": packet.get("unresolved_failures"),
            },
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
