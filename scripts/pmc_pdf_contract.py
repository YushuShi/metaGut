"""Strict offline validation for official PMC-linked PDF full-text fallbacks."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Mapping


PDF_RECEIPT_SCHEMA_VERSION = 2
PDF_LINK_RECEIPT_SCHEMA_VERSION = 1
PINNED_POPPLER_VERSION = "26.07.0"
MINIMUM_PDF_BYTES = 20_000
MINIMUM_EXTRACTED_CHARACTERS = 5_000
MINIMUM_PAGE_CHARACTERS = 100
MAXIMUM_PAGES = 200
POW_COOKIE_NAME = "cloudpmc-viewer-pow"
POW_DIFFICULTY = 4
MAX_POW_NONCE = 5_000_000


class PmcPdfContractError(RuntimeError):
    """Raised whenever an official PMC PDF source violates the exact contract."""


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def digest_json(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def one_line(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalize_pmcid(value: Any) -> str:
    match = re.fullmatch(r"(?:PMC)?(\d+)", one_line(value), re.I)
    return f"PMC{match.group(1)}" if match else ""


def normalize_pmid(value: Any) -> str:
    text = one_line(value)
    return text if re.fullmatch(r"\d+", text) else ""


def normalize_doi(value: Any) -> str:
    text = one_line(value).casefold()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
    return text


def normalize_identity_text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    text = text.translate(
        str.maketrans(
            {
                "\u2010": "-",
                "\u2011": "-",
                "\u2012": "-",
                "\u2013": "-",
                "\u2014": "-",
                "\u2212": "-",
            }
        )
    )
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


class _PmcPdfLinkParser(HTMLParser):
    """Collect exact head-scoped identity metadata from one canonical PMC page."""

    def __init__(self, expected_pmcid: str) -> None:
        super().__init__(convert_charrefs=True)
        self.expected_pmcid = expected_pmcid
        self.html_count = 0
        self.head_count = 0
        self.head_depth = 0
        self.identity_outside_head = 0
        self.canonical_urls: list[str] = []
        self.fulltext_urls: list[str] = []
        self.pdf_urls: list[str] = []
        self.pmids: list[str] = []
        self.titles: list[str] = []
        self.dois: list[str] = []
        self.article_container_ids: list[str] = []

    @staticmethod
    def _attrs(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
        return {str(key).casefold(): str(value or "") for key, value in attrs}

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        name = str(tag).casefold()
        attributes = self._attrs(attrs)
        if name == "html":
            self.html_count += 1
        if name == "head":
            self.head_count += 1
            self.head_depth += 1
        if name == "meta":
            meta_name = attributes.get("name", "").casefold()
            content = one_line(attributes.get("content"))
            relevant = {
                "citation_pmid",
                "citation_title",
                "citation_doi",
                "citation_fulltext_html_url",
                "citation_pdf_url",
            }
            if meta_name in relevant and self.head_depth <= 0:
                self.identity_outside_head += 1
            elif meta_name == "citation_pmid" and content:
                self.pmids.append(content)
            elif meta_name == "citation_title" and content:
                self.titles.append(content)
            elif meta_name == "citation_doi" and content:
                self.dois.append(content)
            elif meta_name == "citation_fulltext_html_url" and content:
                self.fulltext_urls.append(content)
            elif meta_name == "citation_pdf_url" and content:
                self.pdf_urls.append(content)
        if name == "link" and "canonical" in set(
            attributes.get("rel", "").casefold().split()
        ):
            if self.head_depth <= 0:
                self.identity_outside_head += 1
            elif attributes.get("href"):
                self.canonical_urls.append(one_line(attributes["href"]))
        classes = set(attributes.get("class", "").casefold().split())
        if name == "div" and "pmc-article-section" in classes:
            self.article_container_ids.append(
                one_line(attributes.get("data-article-id"))
            )

    def handle_endtag(self, tag: str) -> None:
        if str(tag).casefold() == "head":
            if self.head_depth <= 0:
                self.identity_outside_head += 1
            else:
                self.head_depth -= 1


def validate_pmc_pdf_link_html(
    html_bytes: bytes,
    *,
    expected_pmcid: str,
    expected_pmid: str,
    expected_title: str,
    expected_doi: str,
) -> dict[str, Any]:
    """Validate one canonical PMC page and its one official PDF link."""
    if not isinstance(html_bytes, bytes) or not html_bytes:
        raise PmcPdfContractError("PMC PDF-link HTML must be nonempty bytes")
    try:
        decoded = html_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PmcPdfContractError("PMC PDF-link HTML is not strict UTF-8") from exc
    pmcid = normalize_pmcid(expected_pmcid)
    pmid = normalize_pmid(expected_pmid)
    doi = normalize_doi(expected_doi)
    if not pmcid or not pmid or not expected_title or not doi:
        raise PmcPdfContractError("Expected PMC PDF identity is incomplete")
    parser = _PmcPdfLinkParser(pmcid)
    parser.feed(decoded)
    parser.close()
    canonical_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
    if parser.html_count != 1 or parser.head_count != 1 or parser.head_depth:
        raise PmcPdfContractError("PMC PDF-link page lacks one closed html/head")
    if parser.identity_outside_head:
        raise PmcPdfContractError("PMC PDF-link identity occurs outside head")
    if parser.canonical_urls != [canonical_url]:
        raise PmcPdfContractError("PMC PDF-link canonical URL mismatch")
    if parser.fulltext_urls != [canonical_url]:
        raise PmcPdfContractError("PMC PDF-link full-text URL mismatch")
    if parser.pmids != [pmid]:
        raise PmcPdfContractError("PMC PDF-link PMID mismatch")
    if len(parser.titles) != 1 or normalize_identity_text(
        parser.titles[0]
    ) != normalize_identity_text(expected_title):
        raise PmcPdfContractError("PMC PDF-link title mismatch")
    if len(parser.dois) != 1 or normalize_doi(parser.dois[0]) != doi:
        raise PmcPdfContractError("PMC PDF-link DOI mismatch")
    if len(parser.article_container_ids) != 1 or normalize_pmcid(
        parser.article_container_ids[0]
    ) != pmcid:
        raise PmcPdfContractError("PMC PDF-link article-container identity mismatch")
    if len(parser.pdf_urls) != 1:
        raise PmcPdfContractError("PMC PDF-link page must declare exactly one PDF")
    pdf_url = parser.pdf_urls[0]
    if not re.fullmatch(
        rf"https://pmc\.ncbi\.nlm\.nih\.gov/articles/{re.escape(pmcid)}/pdf/[^/?#]+\.pdf",
        pdf_url,
    ):
        raise PmcPdfContractError("PMC PDF URL is outside the exact article path")
    receipt: dict[str, Any] = {
        "schema_version": PDF_LINK_RECEIPT_SCHEMA_VERSION,
        "pmcid": pmcid,
        "pmid": pmid,
        "title": one_line(parser.titles[0]),
        "doi": doi,
        "canonical_url": canonical_url,
        "pdf_url": pdf_url,
        "raw_html_sha256": sha256_bytes(html_bytes),
        "raw_html_bytes": len(html_bytes),
    }
    receipt["receipt_sha256"] = digest_json(receipt)
    return receipt


def _tool_version(tool: str) -> str:
    executable = shutil.which(tool)
    if not executable:
        raise PmcPdfContractError(f"Required Poppler tool is missing: {tool}")
    completed = subprocess.run(
        [executable, "-v"], check=False, capture_output=True, timeout=10
    )
    material = (
        completed.stdout.decode("utf-8", errors="replace")
        + "\n"
        + completed.stderr.decode("utf-8", errors="replace")
    )
    match = re.search(rf"(?m)^{re.escape(tool)} version ([0-9.]+)$", material)
    if match is None or match.group(1) != PINNED_POPPLER_VERSION:
        raise PmcPdfContractError(f"Poppler {tool} version is not exactly pinned")
    return match.group(1)


def _run(command: list[str], timeout: float = 60.0) -> bytes:
    completed = subprocess.run(
        command, check=False, capture_output=True, timeout=timeout
    )
    if completed.returncode != 0:
        detail = one_line(completed.stderr.decode("utf-8", errors="replace"))
        raise PmcPdfContractError(
            f"PDF tool failed ({command[0]}, exit {completed.returncode}): {detail}"
        )
    return completed.stdout


def _parse_colon_fields(raw: bytes, source: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in raw.decode("utf-8", errors="strict").splitlines():
        if not line.strip():
            continue
        if ":" not in line:
            raise PmcPdfContractError(f"Malformed {source} output")
        key, value = line.split(":", 1)
        canonical = key.strip()
        if not canonical or canonical in fields:
            raise PmcPdfContractError(f"Duplicate/empty {source} field")
        fields[canonical] = value.strip()
    return fields


def _normalized_page_text(value: str) -> str:
    return "\n".join(line.rstrip() for line in value.splitlines()).strip()


def inspect_pdf(pdf_bytes: bytes) -> dict[str, Any]:
    """Inspect one PDF with one pinned Poppler installation."""
    versions = {tool: _tool_version(tool) for tool in ("pdfinfo", "pdftotext", "pdfdetach")}
    with tempfile.TemporaryDirectory(prefix="metagut-pmc-pdf-") as directory:
        path = Path(directory) / "source.pdf"
        path.write_bytes(pdf_bytes)
        info = _parse_colon_fields(
            _run([str(shutil.which("pdfinfo")), str(path)]), "pdfinfo"
        )
        javascript = _run([str(shutil.which("pdfinfo")), "-js", str(path)])
        urls = _run([str(shutil.which("pdfinfo")), "-url", str(path)])
        attachments = _run([str(shutil.which("pdfdetach")), "-list", str(path)])
        extracted = _run(
            [
                str(shutil.which("pdftotext")),
                "-layout",
                "-enc",
                "UTF-8",
                str(path),
                "-",
            ],
            timeout=120,
        ).decode("utf-8", errors="strict")
    attachment_match = re.fullmatch(
        r"\s*(\d+) embedded files?\s*", attachments.decode("utf-8", errors="strict")
    )
    if attachment_match is None:
        raise PmcPdfContractError("Unable to parse PDF attachment inventory")
    pages = [
        _normalized_page_text(page)
        for page in extracted.replace("\r\n", "\n").replace("\r", "\n").split("\f")
        if page.strip()
    ]
    text = "\n\n".join(pages).strip()
    return {
        "versions": versions,
        "info": info,
        "javascript": javascript.decode("utf-8", errors="strict").strip(),
        "urls_sha256": sha256_bytes(urls),
        "embedded_file_count": int(attachment_match.group(1)),
        "pages": pages,
        "text": text,
    }


def validate_and_extract_pmc_pdf(
    html_bytes: bytes,
    pdf_bytes: bytes,
    *,
    expected_pmcid: str,
    expected_pmid: str,
    expected_title: str,
    expected_doi: str,
) -> tuple[str, dict[str, Any]]:
    """Validate a complete official PMC-linked PDF and return deterministic text."""
    link = validate_pmc_pdf_link_html(
        html_bytes,
        expected_pmcid=expected_pmcid,
        expected_pmid=expected_pmid,
        expected_title=expected_title,
        expected_doi=expected_doi,
    )
    if not isinstance(pdf_bytes, bytes) or len(pdf_bytes) < MINIMUM_PDF_BYTES:
        raise PmcPdfContractError("Official PMC PDF is below the minimum byte size")
    if not pdf_bytes.startswith(b"%PDF-") or not pdf_bytes.rstrip().endswith(b"%%EOF"):
        raise PmcPdfContractError("Official PMC PDF container is not closed")
    inspection = inspect_pdf(pdf_bytes)
    info = inspection["info"]
    try:
        page_count = int(info.get("Pages") or 0)
    except ValueError as exc:
        raise PmcPdfContractError("Official PMC PDF page count is invalid") from exc
    if not 1 <= page_count <= MAXIMUM_PAGES or len(inspection["pages"]) != page_count:
        raise PmcPdfContractError("Official PMC PDF page/text count mismatch")
    encryption_metadata = one_line(info.get("Encrypted"))
    encryption_status = encryption_metadata.split(" ", 1)[0].casefold()
    if encryption_status not in {"no", "yes"}:
        raise PmcPdfContractError("Official PMC PDF encryption metadata is invalid")
    # Some legacy PMC scans carry an encryption permissions dictionary even
    # though no password is needed to inspect or extract them.  Every Poppler
    # command above is deliberately invoked without -opw/-upw; reaching this
    # point therefore proves deterministic passwordless readability.  Such a
    # file remains acceptable only if the active-content and substantive-text
    # checks below also pass, and the exceptional state is explicit in the
    # cryptographic receipt.
    encrypted_but_readable = encryption_status == "yes"
    if one_line(info.get("JavaScript")).casefold() != "no":
        raise PmcPdfContractError("Official PMC PDF JavaScript inventory is nonempty")
    if one_line(info.get("Form")).casefold() != "none":
        raise PmcPdfContractError("Official PMC PDF form inventory is nonempty")
    if inspection["javascript"] or inspection["embedded_file_count"] != 0:
        raise PmcPdfContractError("Official PMC PDF contains active/embedded content")
    text = inspection["text"]
    page_characters = [len(page) for page in inspection["pages"]]
    if len(text) < MINIMUM_EXTRACTED_CHARACTERS:
        raise PmcPdfContractError(
            f"Official PMC PDF text is not substantive ({len(text)} characters)"
        )
    if any(value < MINIMUM_PAGE_CHARACTERS for value in page_characters):
        raise PmcPdfContractError("Official PMC PDF has a non-substantive page")
    first_pages = " ".join(inspection["pages"][:2])
    if normalize_identity_text(expected_title) not in normalize_identity_text(first_pages):
        raise PmcPdfContractError("Official PMC PDF first pages do not contain its title")
    receipt: dict[str, Any] = {
        "schema_version": PDF_RECEIPT_SCHEMA_VERSION,
        "source_format": "pmc_pdf",
        "source_route": "canonical_pmc_html_declared_pdf",
        "pmcid": normalize_pmcid(expected_pmcid),
        "pmid": normalize_pmid(expected_pmid),
        "title": one_line(expected_title),
        "doi": normalize_doi(expected_doi),
        "source_link_receipt": link,
        "raw_pdf_sha256": sha256_bytes(pdf_bytes),
        "raw_pdf_bytes": len(pdf_bytes),
        "pdf_version": one_line(info.get("PDF version")),
        "pdf_encryption_metadata": encryption_metadata,
        "encrypted_but_readable": encrypted_but_readable,
        "password_argument_supplied": False,
        "passwordless_operations": [
            "pdfinfo",
            "pdfinfo_-js",
            "pdfinfo_-url",
            "pdfdetach_-list",
            "pdftotext",
        ],
        "pdf_form_metadata": one_line(info.get("Form")),
        "pdf_javascript_metadata": one_line(info.get("JavaScript")),
        "pages": page_count,
        "page_characters": page_characters,
        "characters": len(text),
        "text_sha256": sha256_bytes((text + "\n").encode("utf-8")),
        "page_sha256": [sha256_bytes(page.encode("utf-8")) for page in inspection["pages"]],
        "poppler_versions": inspection["versions"],
        "pdf_url_inventory_sha256": inspection["urls_sha256"],
        "javascript_characters": len(inspection["javascript"]),
        "embedded_file_count": inspection["embedded_file_count"],
    }
    receipt["receipt_sha256"] = digest_json(receipt)
    return text, receipt


def validate_pmc_pdf_receipt(
    html_bytes: bytes,
    pdf_bytes: bytes,
    text_bytes: bytes,
    receipt: Any,
    *,
    expected_pmcid: str,
    expected_pmid: str,
    expected_title: str,
    expected_doi: str,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(receipt, Mapping):
        raise PmcPdfContractError("PMC PDF receipt is missing or invalid")
    supplied = dict(receipt)
    supplied_digest = supplied.pop("receipt_sha256", None)
    if supplied_digest != digest_json(supplied):
        raise PmcPdfContractError("PMC PDF receipt digest is invalid")
    text, expected = validate_and_extract_pmc_pdf(
        html_bytes,
        pdf_bytes,
        expected_pmcid=expected_pmcid,
        expected_pmid=expected_pmid,
        expected_title=expected_title,
        expected_doi=expected_doi,
    )
    if text_bytes != (text + "\n").encode("utf-8"):
        raise PmcPdfContractError("PMC PDF text artifact differs from extraction")
    if dict(receipt) != expected:
        raise PmcPdfContractError("PMC PDF receipt differs from source artifacts")
    return text, expected


_POW_PATTERNS = {
    "challenge": re.compile(r'const\s+POW_CHALLENGE\s*=\s*"([A-Za-z0-9:_-]{16,256})"'),
    "difficulty": re.compile(r'const\s+POW_DIFFICULTY\s*=\s*"([1-6])"'),
    "cookie_name": re.compile(r'const\s+POW_COOKIE_NAME\s*=\s*"([A-Za-z0-9_-]+)"'),
    "cookie_path": re.compile(r'const\s+POW_COOKIE_PATH\s*=\s*"(/)"'),
}


def validate_pow_challenge(html_bytes: bytes) -> dict[str, Any]:
    try:
        html = html_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PmcPdfContractError("PMC PDF proof-of-work page is not UTF-8") from exc
    if html.count("Preparing to download ...") != 2:
        raise PmcPdfContractError("PMC PDF proof-of-work page identity mismatch")
    values: dict[str, str] = {}
    for field, pattern in _POW_PATTERNS.items():
        matches = pattern.findall(html)
        if len(matches) != 1:
            raise PmcPdfContractError(f"PMC PDF proof-of-work {field} count differs")
        values[field] = matches[0]
    if (
        values["cookie_name"] != POW_COOKIE_NAME
        or values["cookie_path"] != "/"
        or int(values["difficulty"]) != POW_DIFFICULTY
    ):
        raise PmcPdfContractError("PMC PDF proof-of-work policy differs")
    return {
        "challenge": values["challenge"],
        "difficulty": int(values["difficulty"]),
        "cookie_name": values["cookie_name"],
        "cookie_path": values["cookie_path"],
        "raw_challenge_sha256": sha256_bytes(html_bytes),
    }


def solve_pow_challenge(challenge: Mapping[str, Any]) -> dict[str, Any]:
    value = str(challenge.get("challenge") or "")
    difficulty = challenge.get("difficulty")
    if not value or difficulty != POW_DIFFICULTY:
        raise PmcPdfContractError("PMC PDF proof-of-work challenge is malformed")
    prefix = "0" * POW_DIFFICULTY
    for nonce in range(MAX_POW_NONCE + 1):
        digest = sha256_bytes(f"{value}{nonce}".encode("utf-8"))
        if digest.startswith(prefix):
            return {
                "challenge_sha256": sha256_bytes(value.encode("utf-8")),
                "difficulty": POW_DIFFICULTY,
                "nonce": nonce,
                "solution_sha256": digest,
            }
    raise PmcPdfContractError("PMC PDF proof-of-work nonce bound was exceeded")


def pow_cookie_value(challenge: Mapping[str, Any], solution: Mapping[str, Any]) -> str:
    value = str(challenge.get("challenge") or "")
    nonce = solution.get("nonce")
    if not value or not isinstance(nonce, int):
        raise PmcPdfContractError("PMC PDF proof-of-work solution is invalid")
    digest = sha256_bytes(f"{value}{nonce}".encode("utf-8"))
    if (
        solution.get("challenge_sha256") != sha256_bytes(value.encode("utf-8"))
        or solution.get("difficulty") != POW_DIFFICULTY
        or solution.get("solution_sha256") != digest
        or not digest.startswith("0" * POW_DIFFICULTY)
    ):
        raise PmcPdfContractError("PMC PDF proof-of-work solution does not verify")
    return f"{value},{nonce}"
