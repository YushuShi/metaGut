#!/usr/bin/env python3
"""Recover the exact legacy MetaGut blockers from official PMC-linked PDFs."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.monthly_evidence_update import (
    artifact_sha256,
    load_json,
    persist_verified_pmc_pdf_source,
    save_json,
)
from scripts.pmc_pdf_contract import (
    POW_COOKIE_NAME,
    PmcPdfContractError,
    pow_cookie_value,
    solve_pow_challenge,
    validate_and_extract_pmc_pdf,
    validate_pmc_pdf_link_html,
    validate_pow_challenge,
)


OUTPUT_DIR = (
    REPO_ROOT / "data" / "monthly_updates" / "all_history_through_2026-08-29"
)
EXPECTED_SECOND_SHA256 = (
    "eb0794cfec083085d5630a31f2cafe09218c2fc3ca8ae4be423fcc87d920a473"
)
EXPECTED_LEGACY_SOURCES = {
    "PMC1418069": "2998541",
    "PMC1731571": "10990479",
    "PMC1968884": "8180027",
    "PMC2001440": "3011051",
    "PMC2002031": "3620314",
    "PMC2008837": "4694388",
    "PMC2011343": "6849792",
    "PMC2362252": "10098773",
    "PMC2364063": "11487265",
}
AUDIT_PATH = OUTPUT_DIR / "legacy_pmc_pdf_fallback_audit.json"


def now() -> str:
    return datetime.now().astimezone().isoformat()


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def exact_get(
    url: str,
    *,
    user_agent: str,
    accept: str,
    cookie: str = "",
) -> tuple[bytes, dict[str, Any]]:
    headers = {"User-Agent": user_agent, "Accept": accept}
    if cookie:
        headers["Cookie"] = cookie
    response = httpx.get(
        url,
        headers=headers,
        follow_redirects=False,
        timeout=httpx.Timeout(60.0),
    )
    body = response.content
    receipt = {
        "url": url,
        "status": response.status_code,
        "content_type": one_line(response.headers.get("content-type")),
        "bytes": len(body),
        "sha256": sha256(body),
        "redirected": bool(response.is_redirect),
        "location": one_line(response.headers.get("location")),
        "accept": accept,
        "cookie_sent": bool(cookie),
        "received_at": now(),
    }
    if response.status_code != 200 or response.is_redirect:
        raise PmcPdfContractError(
            f"Official PMC GET failed closed: {response.status_code} {url}"
        )
    return body, receipt


def download_pdf_once(
    pdf_url: str,
    *,
    user_agent: str,
) -> tuple[bytes, dict[str, Any]]:
    challenge_raw, challenge_transport = exact_get(
        pdf_url,
        user_agent=user_agent,
        accept="application/pdf",
    )
    challenge = validate_pow_challenge(challenge_raw)
    solution = solve_pow_challenge(challenge)
    cookie = f"{POW_COOKIE_NAME}={pow_cookie_value(challenge, solution)}"
    pdf_bytes, pdf_transport = exact_get(
        pdf_url,
        user_agent=user_agent,
        accept="application/pdf",
        cookie=cookie,
    )
    if pdf_transport["content_type"].casefold() not in {
        "application/pdf",
        "application/pdf; charset=utf-8",
    }:
        raise PmcPdfContractError("Official PMC PDF content type is invalid")
    return pdf_bytes, {
        "challenge_transport": challenge_transport,
        "challenge": challenge,
        "solution": solution,
        "download_transport": pdf_transport,
        "cookie_name": POW_COOKIE_NAME,
        "cookie_value_sha256": sha256(cookie.encode("utf-8")),
    }


def main() -> int:
    if artifact_sha256(OUTPUT_DIR / "second_screen.json") != EXPECTED_SECOND_SHA256:
        raise RuntimeError("MetaGut Sol R2 digest differs from the bounded repair scope")
    failures = load_json(OUTPUT_DIR / "full_text_retrieval_failures.json", {})
    observed = {
        str(item.get("pmcid") or ""): str(item.get("pmid") or "")
        for item in failures.get("failures", [])
        if str(item.get("pmcid") or "") != "PMC12917217"
    }
    if observed != EXPECTED_LEGACY_SOURCES:
        raise RuntimeError("Legacy PMC failure scope differs from the exact audit set")
    candidates = load_json(OUTPUT_DIR / "candidates.json", {})
    articles = {
        str(item.get("pmid") or ""): item
        for item in candidates.get("articles", [])
        if isinstance(item, dict)
    }
    load_dotenv(REPO_ROOT / "mykey.env", override=True)
    email = one_line(os.getenv("NCBI_EMAIL") or os.getenv("PUBMED_EMAIL"))
    user_agent = "MetaGut-official-PMC-PDF-audit/1.0"
    if email:
        user_agent += f" (mailto:{email})"
    prior = load_json(AUDIT_PATH, {})
    records = {
        str(item.get("pmcid") or ""): item
        for item in prior.get("records", [])
        if isinstance(item, dict) and item.get("pmcid")
    }
    for pmcid, pmid in sorted(EXPECTED_LEGACY_SOURCES.items()):
        article = articles.get(pmid)
        if not isinstance(article, dict):
            raise RuntimeError(f"Candidate metadata missing for {pmid}")
        title = one_line(article.get("title"))
        doi = one_line(article.get("doi"))
        if records.get(pmcid, {}).get("status") == "accepted":
            full_text_dir = OUTPUT_DIR / "full_text"
            receipt = persist_verified_pmc_pdf_source(
                full_text_dir,
                pmcid=pmcid,
                pmid=pmid,
                title=title,
                doi=doi,
                source_html_bytes=(full_text_dir / f"{pmcid}.source.html").read_bytes(),
                pdf_bytes=(full_text_dir / f"{pmcid}.pdf").read_bytes(),
            )
            records[pmcid].update(
                {
                    "receipt_sha256": receipt["receipt_sha256"],
                    "encrypted_but_readable": bool(
                        receipt.get("encrypted_but_readable")
                    ),
                    "pdf_encryption_metadata": receipt.get(
                        "pdf_encryption_metadata"
                    ),
                    "password_argument_supplied": False,
                    "receipt_schema_version": receipt["schema_version"],
                    "receipt_refreshed_at": now(),
                }
            )
            print(f"Revalidated accepted official PMC PDF: {pmcid}", flush=True)
            continue
        canonical_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
        record: dict[str, Any] = {
            "pmcid": pmcid,
            "pmid": pmid,
            "title": title,
            "doi": doi,
            "started_at": now(),
            "status": "failed",
        }
        try:
            html_bytes, html_transport = exact_get(
                canonical_url,
                user_agent=user_agent,
                accept="text/html,application/xhtml+xml",
            )
            if "text/html" not in html_transport["content_type"].casefold():
                raise PmcPdfContractError("Canonical PMC page is not HTML")
            link_receipt = validate_pmc_pdf_link_html(
                html_bytes,
                expected_pmcid=pmcid,
                expected_pmid=pmid,
                expected_title=title,
                expected_doi=doi,
            )
            pdf_url = str(link_receipt["pdf_url"])
            first_pdf, first_download = download_pdf_once(
                pdf_url, user_agent=user_agent
            )
            time.sleep(0.36)
            second_pdf, second_download = download_pdf_once(
                pdf_url, user_agent=user_agent
            )
            if first_pdf != second_pdf:
                raise PmcPdfContractError(
                    "Two independent official PMC PDF downloads differ"
                )
            text, receipt = validate_and_extract_pmc_pdf(
                html_bytes,
                first_pdf,
                expected_pmcid=pmcid,
                expected_pmid=pmid,
                expected_title=title,
                expected_doi=doi,
            )
            persisted = persist_verified_pmc_pdf_source(
                OUTPUT_DIR / "full_text",
                pmcid=pmcid,
                pmid=pmid,
                title=title,
                doi=doi,
                source_html_bytes=html_bytes,
                pdf_bytes=first_pdf,
            )
            if persisted != receipt:
                raise RuntimeError("Persisted PMC PDF receipt differs from validation")
            record.update(
                {
                    "status": "accepted",
                    "completed_at": now(),
                    "source_format": "pmc_pdf",
                    "source_route": "canonical_pmc_html_declared_pdf",
                    "html_transport": html_transport,
                    "link_receipt": link_receipt,
                    "first_download": first_download,
                    "second_download": second_download,
                    "raw_pdf_sha256": sha256(first_pdf),
                    "raw_pdf_bytes": len(first_pdf),
                    "extracted_text_characters": len(text),
                    "extracted_text_sha256": sha256(
                        (text + "\n").encode("utf-8")
                    ),
                    "receipt_sha256": receipt["receipt_sha256"],
                    "encrypted_but_readable": bool(
                        receipt.get("encrypted_but_readable")
                    ),
                    "pdf_encryption_metadata": receipt.get(
                        "pdf_encryption_metadata"
                    ),
                    "password_argument_supplied": False,
                    "receipt_schema_version": receipt["schema_version"],
                    "prior_rejected_jats": f"{pmcid}.jats_rejected.xml",
                    "prior_rejection": next(
                        item
                        for item in failures["failures"]
                        if item["pmcid"] == pmcid
                    )["error"],
                }
            )
            print(
                f"Accepted official PMC PDF: {pmcid}; "
                f"{receipt['pages']} pages; {len(text):,} characters",
                flush=True,
            )
        except Exception as exc:
            record.update(
                {
                    "completed_at": now(),
                    "error_type": type(exc).__name__,
                    "error": one_line(exc),
                }
            )
            print(
                f"Deferred official PMC PDF: {pmcid}; "
                f"{type(exc).__name__}: {one_line(exc)}",
                flush=True,
            )
        records[pmcid] = record
        save_json(
            AUDIT_PATH,
            {
                "schema_version": 1,
                "audit_type": "exact_legacy_official_pmc_pdf_fallback",
                "source_second_screen_sha256": EXPECTED_SECOND_SHA256,
                "policy": (
                    "Only the nine exact legacy blockers may use a PDF; the PDF "
                    "URL must be declared by identity-matched canonical PMC HTML, "
                    "two independent proof-of-work downloads must match byte for "
                    "byte, and pinned Poppler extraction must be substantive. "
                    "Legacy encryption metadata is accepted only when every "
                    "pinned inspection/extraction command succeeds without a "
                    "password and the inertness checks remain satisfied; this "
                    "exception is explicit in the receipt and audit."
                ),
                "records": [records[key] for key in sorted(records)],
            },
        )
        time.sleep(0.36)
    unresolved = [item for item in records.values() if item.get("status") != "accepted"]
    print(
        json.dumps(
            {
                "accepted": len(records) - len(unresolved),
                "unresolved": len(unresolved),
                "unresolved_pmcids": sorted(item["pmcid"] for item in unresolved),
                "audit": str(AUDIT_PATH),
            },
            indent=2,
        )
    )
    return 1 if unresolved else 0


if __name__ == "__main__":
    raise SystemExit(main())
