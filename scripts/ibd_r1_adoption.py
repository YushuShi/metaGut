"""Adopt immutable early R1 shards without repeating their model calls.

The caller serializes adoption against every writer of the global R1 packet.
Original shard candidates, decisions, usage and seals remain untouched.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime
from pathlib import Path

from scripts.screening_contract import digest_json
from scripts.screening_usage import reconcile_usage_from_ledger


RECEIPT_NAME = "r1_shard_adoption.json"


def _read(path):
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise RuntimeError(f"R1 adoption requires an object: {Path(path).name}")
    return value


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _json_sha(value):
    return hashlib.sha256(json.dumps(value, indent=2, ensure_ascii=False).encode()).hexdigest()


def _contexts(article, exposure):
    return sorted(
        [copy.deepcopy(row) for row in article.get("candidate_contexts", [])
         if row.get("exposure") == exposure],
        key=lambda row: json.dumps(row, sort_keys=True, ensure_ascii=False),
    )


def r1_article_source_digest(article: dict, exposure: str) -> str:
    """Bind all metadata and this exposure's complete disease contexts."""
    return digest_json({
        "article": {key: value for key, value in article.items() if key != "candidate_contexts"},
        "candidate_contexts": _contexts(article, exposure),
    })


def _validate_global(packet, name, candidates, candidate_sha, monthly):
    expected_input = monthly.stage_input_digest(
        "first", monthly.configured_screening_model("first"),
        {"candidates_sha256": candidate_sha},
    )
    if (packet.get("source_candidates_sha256") != candidate_sha
            or packet.get("input_digest") != expected_input):
        raise RuntimeError("Global R1 adoption input lineage changed")
    monthly.validate_first_screen_packet(
        candidates, packet, progress=name == "first_screen_progress.json"
    )
    return (packet.get("results_by_context", {}) if name.endswith("progress.json")
            else {row["context_id"]: row for row in packet["results"]})


def _recover_and_validate_receipt(run, receipt, candidates, candidate_sha, monthly):
    unsigned = {key: value for key, value in receipt.items() if key != "receipt_digest"}
    if (receipt.get("receipt_digest") != digest_json(unsigned)
            or receipt.get("source_candidates_sha256") != candidate_sha
            or receipt.get("model") != monthly.configured_screening_model("first")
            or receipt.get("prompt_contract_digest") != monthly.prompt_contract_digest("first")
            or receipt.get("request_parameters") != monthly.screening_request_parameters("first")
            or receipt.get("target_packet_sha256") != _json_sha(receipt.get("target_packet"))):
        raise RuntimeError("R1 adoption receipt or its campaign lineage changed")
    target = run / "first_screen_progress.json"
    final = run / "first_screen.json"
    current = final if final.exists() else target if target.exists() else None
    base = receipt.get("base_artifact")
    # The receipt is committed first and contains the complete target packet.
    # A crash before packet publication therefore needs no model retry.
    at_base = bool(current and base and current.name == base["name"] and _sha(current) == base["sha256"])
    if current is None or at_base:
        if current is None and base is not None:
            raise RuntimeError("R1 adoption base artifact disappeared")
        monthly.save_json(target, receipt["target_packet"])
        current = target
    packet = _read(current)
    rows = _validate_global(packet, current.name, candidates, candidate_sha, monthly)
    adopted = receipt["target_packet"]["results_by_context"]
    for context_id in receipt["adopted_context_sources"]:
        if rows.get(context_id) != adopted.get(context_id):
            raise RuntimeError("An adopted R1 decision changed or disappeared")
    before = receipt["target_packet"]["usage"]["call_ledger"]
    after = packet["usage"]["call_ledger"]
    if len(after) < len(before) or after[:len(before)] != before:
        raise RuntimeError("Adopted R1 paid-call ledger changed or disappeared")
    return current, packet, rows


def _validated_shard(directory, global_candidates, global_articles, monthly):
    candidate_path, result_path = directory / "candidates.json", directory / "first_screen.json"
    if candidate_path.is_symlink() or result_path.is_symlink():
        raise RuntimeError("R1 shard artifacts must not be symlinks")
    candidates, packet = _read(candidate_path), _read(result_path)
    exposures = candidates.get("exposures")
    if not isinstance(exposures, list) or len(exposures) != 1 or not exposures[0]:
        raise RuntimeError("Each completed R1 shard must contain exactly one exposure")
    exposure = exposures[0]
    if exposure not in global_candidates.get("exposures", []):
        raise RuntimeError("R1 shard exposure is absent from the final discovery catalog")
    for field in ("publication_date_start", "publication_date_end", "cancer_types", "catalog"):
        if candidates.get(field) != global_candidates.get(field):
            raise RuntimeError(f"R1 shard discovery scope changed: {field}")
    candidate_sha = _sha(candidate_path)
    expected_input = monthly.stage_input_digest(
        "first", monthly.configured_screening_model("first"),
        {"candidates_sha256": candidate_sha},
    )
    if (packet.get("source_candidates_sha256") != candidate_sha
            or packet.get("input_digest") != expected_input):
        raise RuntimeError("R1 shard is not bound to its exact candidate bytes")
    rows = monthly.validate_first_screen_packet(candidates, packet)
    expected = monthly.candidate_context_map(global_candidates)
    exposure_ids = {cid for cid, row in expected.items() if row["exposure"] == exposure}
    if set(rows) != exposure_ids:
        raise RuntimeError("Completed R1 shard differs from the final exposure context universe")
    articles = candidates.get("articles", [])
    if len({str(row.get("pmid")) for row in articles}) != len(articles):
        raise RuntimeError("R1 shard contains duplicate PMID records")
    source_by_pmid = {}
    for article in articles:
        pmid = str(article.get("pmid"))
        contexts = article.get("candidate_contexts", [])
        if not contexts or any(row.get("exposure") != exposure for row in contexts):
            raise RuntimeError("R1 shard contains a foreign or empty exposure context")
        if pmid not in global_articles:
            raise RuntimeError("R1 shard PMID is absent from final discovery")
        source_hash = r1_article_source_digest(article, exposure)
        if source_hash != r1_article_source_digest(global_articles[pmid], exposure):
            raise RuntimeError(f"R1 article metadata or contexts changed: PMID {pmid}")
        source_by_pmid[pmid] = source_hash
    model = monthly.configured_screening_model("first")
    parameters = monthly.screening_request_parameters("first")
    if not parameters:
        raise RuntimeError("R1 shard adoption requires an explicit model/effort profile")
    for entry in packet["usage"]["call_ledger"]:
        if (entry.get("exposure") != exposure or entry.get("model") != model
                or entry.get("model_reported") != model
                or entry.get("request_parameters") != parameters
                or entry.get("reasoning_effort_reported") not in (None, parameters["reasoning_effort"])):
            raise RuntimeError("R1 shard paid-call model, exposure or reasoning receipt changed")
    sources = {
        cid: {"shard": str(directory),
              "article_source_digest": source_by_pmid[cid.split("|", 1)[0]],
              "source_result_unit_sha256": packet["result_units"][cid]["unit_sha256"]}
        for cid in rows
    }
    manifest = {"path": str(directory), "exposure": exposure,
                "candidates_sha256": candidate_sha, "first_screen_sha256": _sha(result_path),
                "input_digest": expected_input, "packet_digest": packet["packet_digest"],
                "contexts": len(rows), "calls": len(packet["usage"]["call_ledger"])}
    source_path = directory / "stream_source.json"
    if source_path.exists():
        if source_path.is_symlink():
            raise RuntimeError("R1 stream provenance must not be a symlink")
        _read(source_path)
        manifest["stream_source_sha256"] = _sha(source_path)
    return manifest, packet, rows, sources


def adopt_shards(run: Path, shard_dirs: list[Path], monthly) -> dict:
    """Validate completed exposure shards and atomically seed global R1 progress.

    Repeated calls reuse the existing receipt and never add a shard's charges
    twice. Additional shards may be adopted while the global packet remains
    partial, provided their contexts do not overlap work already performed.
    """
    run = Path(run)
    paths = [str(Path(value).resolve()) for value in shard_dirs]
    if len(paths) != len(set(paths)):
        raise RuntimeError("R1 adoption received duplicate shard directories")
    candidates_path = run / "candidates.json"
    candidates, candidate_sha = _read(candidates_path), _sha(candidates_path)
    expected = monthly.candidate_context_map(candidates)
    articles = candidates.get("articles", [])
    global_articles = {str(row.get("pmid")): row for row in articles}
    if len(global_articles) != len(articles):
        raise RuntimeError("Final discovery contains duplicate PMID records")
    receipt_path = run / RECEIPT_NAME
    old = _read(receipt_path) if receipt_path.exists() else None
    previous_paths = [row["path"] for row in old["shards"]] if old else []
    ordered_paths = previous_paths + sorted(set(paths) - set(previous_paths))
    if not ordered_paths:
        return {"adopted_shards": 0, "adopted_contexts": 0, "status": "no_completed_shards"}
    manifests, packets, shard_rows, context_sources = [], {}, {}, {}
    seen_exposures = set()
    for path in ordered_paths:
        manifest, packet, rows, sources = _validated_shard(
            Path(path), candidates, global_articles, monthly
        )
        if set(rows) & set(shard_rows) or manifest["exposure"] in seen_exposures:
            raise RuntimeError("R1 adoption contains duplicate contexts or exposures across shards")
        seen_exposures.add(manifest["exposure"])
        manifests.append(manifest)
        packets[path] = packet
        shard_rows.update(rows)
        context_sources.update(sources)
    base_path = base_packet = None
    current_rows = {}
    if old:
        if manifests[:len(previous_paths)] != old["shards"]:
            raise RuntimeError("An already adopted R1 shard changed")
        base_path, base_packet, current_rows = _recover_and_validate_receipt(
            run, old, candidates, candidate_sha, monthly
        )
        if len(ordered_paths) == len(previous_paths):
            return old
    elif (run / "first_screen.json").exists() or (run / "first_screen_progress.json").exists():
        raise RuntimeError("Global R1 already exists without this adoption receipt")
    new_paths = ordered_paths[len(previous_paths):]
    old_contexts = set(old["adopted_context_sources"]) if old else set()
    newly_adopted = set(shard_rows) - old_contexts
    if newly_adopted & set(current_rows):
        raise RuntimeError("New R1 shards overlap screening already performed globally")
    if base_path and base_path.name == "first_screen.json":
        raise RuntimeError("Cannot add shards after global R1 was finalized")
    usage = copy.deepcopy(base_packet["usage"]) if base_packet else monthly.empty_stage_usage("first")
    call_sources = copy.deepcopy(old.get("adopted_call_sources", {})) if old else {}
    ledger = usage["call_ledger"]
    for path in new_paths:
        for entry in packets[path]["usage"]["call_ledger"]:
            adopted_entry = copy.deepcopy(entry)
            adopted_entry["call"] = len(ledger) + 1
            ledger.append(adopted_entry)
            call_sources[str(adopted_entry["call"])] = {
                "shard": path, "source_call": entry["call"], "source_entry_digest": digest_json(entry)}
    usage = reconcile_usage_from_ledger(usage)
    results = {**current_rows, **shard_rows}
    packet = {"protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
              "model": monthly.configured_screening_model("first"),
              "input_digest": monthly.stage_input_digest(
                  "first", monthly.configured_screening_model("first"), {"candidates_sha256": candidate_sha}),
              "source_candidates_sha256": candidate_sha,
              "updated_at": datetime.now().astimezone().isoformat(),
              "usage": usage, "results_by_context": results,
              "failure_log": "first_screen_errors.json",
              "unresolved_failures": (base_packet or {}).get("unresolved_failures", 0)}
    monthly.seal_stage_packet(packet, stage="first", results=list(results.values()),
                              expected_context_ids=expected, progress=True)
    monthly.validate_first_screen_packet(candidates, packet, progress=True)
    receipt = {"schema_version": 1, "source_candidates_sha256": candidate_sha,
               "model": monthly.configured_screening_model("first"),
               "request_parameters": monthly.screening_request_parameters("first"),
               "prompt_contract_digest": monthly.prompt_contract_digest("first"),
               "shards": manifests, "adopted_context_sources": context_sources,
               "adopted_call_sources": call_sources,
               "adopted_shards": len(manifests), "adopted_contexts": len(shard_rows),
               "base_artifact": ({"name": base_path.name, "sha256": _sha(base_path)} if base_path else None),
               "previous_receipt_digest": old["receipt_digest"] if old else None,
               "target_artifact": "first_screen_progress.json",
               "target_packet_sha256": _json_sha(packet), "target_packet": packet}
    receipt["receipt_digest"] = digest_json(receipt)
    archived = run / "r1_shard_adoption_receipts" / (receipt["receipt_digest"] + ".json")
    if archived.exists() and _read(archived) != receipt:
        raise RuntimeError("Immutable R1 adoption receipt changed")
    monthly.save_json(archived, receipt)
    monthly.save_json(receipt_path, receipt)
    monthly.save_json(run / "first_screen_progress.json", packet)
    return receipt
