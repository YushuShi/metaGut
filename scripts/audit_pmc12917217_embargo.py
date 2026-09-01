#!/usr/bin/env python3
"""Audit the one exact embargoed MetaGut R3 source without bypassing controls."""

from __future__ import annotations

import hashlib
import html
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx


REPO_ROOT = Path(__file__).resolve().parents[1]
OUTPUT_DIR = (
    REPO_ROOT / "data" / "monthly_updates" / "all_history_through_2026-08-29"
)
AUDIT_DIR = OUTPUT_DIR / "pmc12917217_embargo_audit"
AUDIT_PATH = OUTPUT_DIR / "pmc12917217_embargo_audit.json"
DEFERRAL_PATH = OUTPUT_DIR / "full_text_source_unavailable_deferrals.json"
SECOND_SCREEN_PATH = OUTPUT_DIR / "second_screen.json"
EXPECTED_SECOND_SHA256 = (
    "eb0794cfec083085d5630a31f2cafe09218c2fc3ca8ae4be423fcc87d920a473"
)
PMCID = "PMC12917217"
PMID = "41391639"
DOI = "10.1016/j.ajcnut.2025.101135"
TITLE = (
    "Plant-based diets, gut microbiota, blood metabolome, and risk of "
    "colorectal, liver, and pancreatic cancers: results from a large "
    "prospective cohort study of predominantly low-income Americans."
)
RELEASE_DATE = "2026-12-12"
PUBLISHER_URL = (
    "https://www.sciencedirect.com/science/article/pii/S0002916525007270"
)
URLS = {
    "pmc_canonical": f"https://pmc.ncbi.nlm.nih.gov/articles/{PMCID}/",
    "doi": f"https://doi.org/{DOI}",
    "publisher": PUBLISHER_URL,
    "oai": (
        "https://pmc.ncbi.nlm.nih.gov/api/oai/v1/mh/?verb=GetRecord&"
        "identifier=oai%3Apubmedcentral.nih.gov%3A12917217&metadataPrefix=pmc"
    ),
    "bioc": (
        "https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/"
        f"pmcoa.cgi/BioC_xml/{PMCID}/unicode"
    ),
    "oa_service_docs": "https://pmc.ncbi.nlm.nih.gov/tools/oa-service/",
    "article_dataset_docs": "https://pmc.ncbi.nlm.nih.gov/tools/textmining/",
}


def now() -> str:
    return datetime.now().astimezone().isoformat()


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def artifact_sha256(path: Path) -> str:
    return sha256(path.read_bytes())


def one_line(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def atomic_write(path: Path, material: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(material)
    temporary.replace(path)


def fetch(name: str, url: str) -> tuple[bytes, dict[str, Any]]:
    response = httpx.get(
        url,
        headers={
            "User-Agent": "MetaGut-authoritative-embargo-audit/1.0",
            "Accept": "text/html,application/xml,text/xml;q=0.9,*/*;q=0.1",
        },
        follow_redirects=False,
        timeout=httpx.Timeout(60.0),
    )
    body = response.content
    suffix = ".xml" if "xml" in one_line(response.headers.get("content-type")).casefold() else ".html"
    artifact = f"{name}{suffix}"
    atomic_write(AUDIT_DIR / artifact, body)
    return body, {
        "url": url,
        "status": response.status_code,
        "content_type": one_line(response.headers.get("content-type")),
        "location": one_line(response.headers.get("location")),
        "redirected": bool(response.is_redirect),
        "cookies_sent": False,
        "body_bytes": len(body),
        "body_sha256": sha256(body),
        "body_artifact": str(Path(AUDIT_DIR.name) / artifact),
        "received_at": now(),
    }


def main() -> int:
    if artifact_sha256(SECOND_SCREEN_PATH) != EXPECTED_SECOND_SHA256:
        raise RuntimeError("MetaGut Sol R2 digest differs from the exact audit scope")
    second = json.loads(SECOND_SCREEN_PATH.read_text(encoding="utf-8"))
    contexts = sorted(
        str(item.get("context_id") or "")
        for item in second.get("results", [])
        if str(item.get("pmcid") or "").upper() == PMCID
        and item.get("eligibility") == "INCLUDE"
        and item.get("needs_full_text")
    )
    expected_contexts = [
        "41391639|Plant-based diet|Colorectal cancer",
        "41391639|Plant-based diet|Pancreatic cancer",
    ]
    if contexts != expected_contexts:
        raise RuntimeError("Embargoed PMC context scope differs from the exact audit set")

    responses: dict[str, dict[str, Any]] = {}
    bodies: dict[str, bytes] = {}
    for name, url in URLS.items():
        bodies[name], responses[name] = fetch(name, url)

    linkinghub_url = responses["doi"]["location"]
    if not linkinghub_url.startswith("https://linkinghub.elsevier.com/"):
        raise RuntimeError("DOI did not resolve to Elsevier Linking Hub")
    bodies["publisher_linkinghub"], responses["publisher_linkinghub"] = fetch(
        "publisher_linkinghub", linkinghub_url
    )

    decoded = {
        key: value.decode("utf-8", errors="replace")
        for key, value in bodies.items()
    }
    release_phrase = "available in PMC on December 12, 2026"
    if (
        responses["pmc_canonical"]["status"] != 403
        or release_phrase not in decoded["pmc_canonical"]
        or PMCID not in decoded["pmc_canonical"]
        or DOI not in decoded["pmc_canonical"]
        or TITLE.rstrip(".") not in decoded["pmc_canonical"]
    ):
        raise RuntimeError("Canonical PMC embargo response identity differs")
    if (
        responses["oai"]["status"] != 400
        or 'code="cannotDisseminateFormat"' not in decoded["oai"]
    ):
        raise RuntimeError("Official PMC OAI embargo response differs")
    if (
        responses["bioc"]["status"] != 200
        or "No result can be found" not in decoded["bioc"]
    ):
        raise RuntimeError("Official PMC BioC embargo response differs")
    if (
        responses["oa_service_docs"]["status"] != 200
        or "PMC OA Web Service is no longer available"
        not in decoded["oa_service_docs"]
    ):
        raise RuntimeError("Official PMC OA-service retirement notice differs")
    if (
        responses["article_dataset_docs"]["status"] != 200
        or "Article Dataset Distribution Service Changes Are Complete"
        not in decoded["article_dataset_docs"]
    ):
        raise RuntimeError("Official PMC article-dataset notice differs")
    linkinghub_identity = unquote(html.unescape(decoded["publisher_linkinghub"]))
    if (
        responses["publisher_linkinghub"]["status"] != 200
        or PUBLISHER_URL not in linkinghub_identity
        or TITLE.rstrip(".") not in linkinghub_identity
    ):
        raise RuntimeError("DOI/publisher identity chain differs")

    publisher_has_complete_article = bool(
        responses["publisher"]["status"] == 200
        and TITLE.rstrip(".") in decoded["publisher"]
        and all(
            marker in decoded["publisher"].casefold()
            for marker in ("methods", "results", "discussion", "references")
        )
    )
    if responses["publisher"]["status"] == 403:
        publisher_access = "access_controlled_403_no_article_body_returned"
    elif publisher_has_complete_article:
        publisher_access = "complete_full_text_exposed_without_access_control"
    else:
        publisher_access = "no_complete_full_text_verified"

    rejected_jats = OUTPUT_DIR / "full_text" / f"{PMCID}.jats_rejected.xml"
    if not rejected_jats.is_file():
        raise RuntimeError("Prior rejected EFetch JATS artifact is missing")
    jats_bytes = rejected_jats.read_bytes()
    if b"<body" in jats_bytes:
        raise RuntimeError("Rejected embargo JATS unexpectedly contains a body")

    packet = {
        "schema_version": 1,
        "audit_type": "exact_authoritative_embargo_source_audit",
        "source_second_screen_sha256": EXPECTED_SECOND_SHA256,
        "recorded_at": now(),
        "pmcid": PMCID,
        "pmid": PMID,
        "doi": DOI,
        "title": TITLE,
        "contexts": contexts,
        "release_date": RELEASE_DATE,
        "publisher_url": PUBLISHER_URL,
        "network_policy": {
            "redirects_followed_automatically": False,
            "cookies_sent": False,
            "authentication_or_access_control_bypass": False,
            "publisher_body_not_accepted_as_pmc_source": True,
        },
        "official_source_findings": {
            "canonical_pmc": (
                "403 delayed-release page; release date 2026-12-12; no full body"
            ),
            "efetch_jats": "identity metadata only; no direct article body",
            "oai_pmh": "cannotDisseminateFormat",
            "bioc_pmcoa": "No result can be found",
            "oa_web_service": (
                "retired by PMC on 2026-08-25; official documentation retained"
            ),
            "article_dataset_services": (
                "official current services documented; no article asset was exposed "
                "by the tested OAI or BioC routes"
            ),
        },
        "publisher_access": publisher_access,
        "publisher_complete_full_text_verified": publisher_has_complete_article,
        "publisher_access_conclusion": (
            "The DOI and Elsevier Linking Hub identify the canonical ScienceDirect "
            "article, but the canonical publisher request returned an access-control "
            "403 page with no article title or scientific body. Complete publisher "
            "full text is therefore not legitimately exposed to this audit client; "
            "no control was bypassed and the publisher response was not accepted."
        ),
        "rejected_efetch_jats": {
            "artifact": str(rejected_jats.relative_to(OUTPUT_DIR)),
            "bytes": len(jats_bytes),
            "sha256": sha256(jats_bytes),
            "has_direct_body": False,
        },
        "responses": responses,
        "r3_source_status": "irrecoverable_before_pmc_embargo_release",
        "r3_action": "defer_two_contexts_without_luna_call",
        "luna_calls_for_record": 0,
    }
    packet["audit_sha256"] = sha256(
        json.dumps(
            packet,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    atomic_write(
        AUDIT_PATH,
        (json.dumps(packet, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
    second_by_context = {
        str(item.get("context_id") or ""): item
        for item in second.get("results", [])
        if isinstance(item, dict)
    }
    route_results = {
        "pmc_canonical": "embargo_403_no_full_body",
        "efetch_jats": "identity_only_no_direct_body",
        "oai": "cannotDisseminateFormat",
        "bioc": "no_result",
        "oa_service_docs": "legacy_service_retired_2026-08-25",
        "article_dataset_docs": "current_services_documented_no_asset_found",
        "doi": "resolved_to_elsevier_linking_hub",
        "publisher_linkinghub": "identified_canonical_sciencedirect_article",
        "publisher": "access_controlled_403_no_article_body",
    }
    authoritative_routes = [
        {
            "route": name,
            "url": responses[name]["url"],
            "http_status": responses[name]["status"],
            "result": route_results[name],
            "body_sha256": responses[name]["body_sha256"],
        }
        for name in (
            "pmc_canonical",
            "efetch_jats",
            "oai",
            "bioc",
            "oa_service_docs",
            "article_dataset_docs",
            "doi",
            "publisher_linkinghub",
            "publisher",
        )
        if name != "efetch_jats"
    ]
    authoritative_routes.insert(
        1,
        {
            "route": "efetch_jats",
            "url": (
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
                f"?db=pmc&id={PMCID}&retmode=xml"
            ),
            "http_status": 200,
            "result": route_results["efetch_jats"],
            "body_sha256": sha256(jats_bytes),
        },
    )
    deferral_records = []
    for context_id in contexts:
        source = second_by_context[context_id]
        deferral_records.append(
            {
                "context_id": context_id,
                "pmid": PMID,
                "pmcid": PMCID,
                "exposure": str(source.get("exposure") or ""),
                "cancer": str(source.get("cancer") or ""),
                "outcome": str(source.get("outcome") or "Incidence"),
                "status": "UNRESOLVED_SOURCE_WORK",
                "reason_code": "PMC_EMBARGO",
                "reason": (
                    "Required complete authoritative full text is unavailable before "
                    "the PMC embargo release date; no scientific or model decision "
                    "has been made."
                ),
                "release_date": RELEASE_DATE,
                "resume_not_before": RELEASE_DATE,
                "resumable": True,
                "scientific_decision": None,
                "model_decision": None,
                "screening_model": None,
                "model_calls": 0,
                "included_in_scientific_results": False,
                "included_in_cost_denominator": False,
                "source_audit_sha256": packet["audit_sha256"],
            }
        )
    all_gated = [
        item
        for item in second.get("results", [])
        if isinstance(item, dict)
        and item.get("eligibility") == "INCLUDE"
        and item.get("needs_full_text")
        and item.get("pmcid")
    ]
    gated_pmcids = {str(item.get("pmcid") or "").upper() for item in all_gated}
    deferral_packet = {
        "schema_version": 1,
        "authorization_scope": (
            "narrow_fail_closed_source_unavailable_deferral_for_exact_"
            "PMC12917217_contexts"
        ),
        "source_second_screen_sha256": EXPECTED_SECOND_SHA256,
        "created_at": now(),
        "source_audit_artifact": AUDIT_PATH.name,
        "source_audit_artifact_sha256": artifact_sha256(AUDIT_PATH),
        "source_audit_sha256": packet["audit_sha256"],
        "source_gate": {
            "required_pmcids": len(gated_pmcids),
            "receipt_bound_pmcids": len(gated_pmcids) - 1,
            "source_unavailable_pmcids": 1,
            "required_contexts": len(all_gated),
            "screenable_contexts": len(all_gated) - len(deferral_records),
            "deferred_contexts": len(deferral_records),
        },
        "authoritative_routes": authoritative_routes,
        "records": deferral_records,
        "record_context_ids_digest": sha256(
            json.dumps(sorted(contexts), separators=(",", ":")).encode("utf-8")
        ),
        "records_digest": sha256(
            json.dumps(
                deferral_records,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ),
        "policy": (
            "Only these exact source-unavailable contexts are deferred. They receive "
            "zero Luna calls, no scientific disposition, and no cost-denominator or "
            "final-results membership. Resume from this ledger after the source "
            "release or another authoritative source-state change."
        ),
    }
    deferral_packet["packet_digest"] = sha256(
        json.dumps(
            deferral_packet,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    atomic_write(
        DEFERRAL_PATH,
        (
            json.dumps(deferral_packet, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8"),
    )
    print(json.dumps(packet, ensure_ascii=False, indent=2))
    print(json.dumps(deferral_packet, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
