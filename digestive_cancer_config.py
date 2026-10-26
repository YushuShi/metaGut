"""Shared digestive-cancer scope metadata for search and analysis.

The website hierarchy is sourced from ``digestive_cancer_types.csv``.  This
module gives the analysis and monthly-update pipelines the same labels,
baseline risks, and PubMed aliases without importing the Flask application.
"""

from __future__ import annotations

import csv
import re
from functools import lru_cache
from pathlib import Path


DEFAULT_SCOPES_FILE = Path(__file__).with_name("digestive_cancer_types.csv")

_SITE_LABELS = {
    "Colorectum": "Colorectal cancer",
    "Rectum": "Rectal cancer",
    "Pancreas": "Pancreatic cancer",
}


def _site_cancer_label(primary_site: str) -> str:
    return _SITE_LABELS.get(primary_site, f"{primary_site} cancer")


def _lower_initial(text: str) -> str:
    return text[:1].lower() + text[1:] if text else text


def _scope_label(row: dict[str, str]) -> str:
    histology = (row.get("Histology") or "").strip()
    estimate_type = (row.get("Estimate type") or "").strip().casefold()
    if histology.casefold() == "all histologies" or estimate_type.startswith(
        "parent category"
    ):
        return _site_cancer_label((row.get("Primary site") or "").strip())

    specific_subtype = (row.get("Specific subtype") or "").strip()
    if specific_subtype:
        return specific_subtype
    prefix = (
        (row.get("Anatomic subsite") or "").strip()
        or (row.get("Primary site") or "").strip()
    )
    return f"{prefix} {_lower_initial(histology)}".strip()


@lru_cache(maxsize=4)
def _scope_records(path_text: str) -> tuple[dict[str, object], ...]:
    path = Path(path_text)
    records: list[dict[str, object]] = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        required = {"Primary site", "Histology", "50:50 lifetime risk (%)"}
        missing = required.difference(reader.fieldnames or [])
        if missing:
            raise ValueError(
                f"{path.name} is missing required columns: "
                + ", ".join(sorted(missing))
            )
        for row_number, row in enumerate(reader, start=2):
            label = _scope_label(row)
            raw_risk = (row.get("50:50 lifetime risk (%)") or "").strip()
            try:
                risk_percent = float(raw_risk)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid 50:50 lifetime risk on CSV row {row_number}: {raw_risk}"
                ) from exc
            if not label or not 0 < risk_percent < 100:
                raise ValueError(f"Invalid digestive-cancer scope on CSV row {row_number}")
            records.append(
                {
                    "label": label,
                    "risk_percent": risk_percent,
                    "primary_site": (row.get("Primary site") or "").strip(),
                    "anatomic_subsite": (row.get("Anatomic subsite") or "").strip(),
                    "histology": (row.get("Histology") or "").strip(),
                    "specific_subtype": (row.get("Specific subtype") or "").strip(),
                    "estimate_type": (row.get("Estimate type") or "").strip(),
                }
            )
    return tuple(records)


def disease_scope_records(path: Path | str = DEFAULT_SCOPES_FILE) -> list[dict[str, object]]:
    """Return ordered CSV disease records using the website's exact labels."""
    resolved = str(Path(path).resolve())
    return [dict(record) for record in _scope_records(resolved)]


def disease_scope_values(path: Path | str = DEFAULT_SCOPES_FILE) -> list[str]:
    return [str(record["label"]) for record in disease_scope_records(path)]


def baseline_risk_for_disease(
    disease: str, path: Path | str = DEFAULT_SCOPES_FILE
) -> float | None:
    """Return the selected scope's 50:50 lifetime risk as a proportion."""
    requested = str(disease or "").strip().casefold()
    for record in disease_scope_records(path):
        if str(record["label"]).casefold() == requested:
            return float(record["risk_percent"]) / 100.0
    return None


def _fielded_phrases(*phrases: str, mesh: str | None = None) -> str:
    clauses = []
    if mesh:
        clauses.append(f'"{mesh}"[MeSH Terms]')
    clauses.extend(f'"{phrase}"[Title/Abstract]' for phrase in phrases)
    return "(" + " OR ".join(clauses) + ")"


def _alias(
    *,
    phrases: tuple[str, ...],
    terms: tuple[str, ...],
    mesh: str | None = None,
) -> dict[str, object]:
    pattern = r"\b(?:" + "|".join(
        re.escape(phrase).replace(r"\ ", r"\s+") for phrase in phrases
    ) + r")\b"
    patient_phrases = [
        f"{phrase} patients" for phrase in phrases[:2]
    ] + [f"{phrase} survivors" for phrase in phrases[:2]]
    return {
        "query": _fielded_phrases(*phrases, mesh=mesh),
        "phrases": list(phrases),
        "mesh": mesh,
        "terms": list(terms),
        "patient_phrases": patient_phrases,
        "pattern": pattern,
        "score_terms": list(phrases),
    }


# Keys intentionally match the exact values emitted by /api/disease-scopes.
_ALIASES = {
    "esophagus cancer": _alias(
        phrases=(
            "esophageal cancer", "oesophageal cancer", "esophagus cancer",
            "esophageal carcinoma", "oesophageal carcinoma", "esophageal neoplasm",
        ),
        terms=("esophagus", "esophageal", "oesophageal"),
        mesh="Esophageal Neoplasms",
    ),
    "esophagus squamous cell carcinoma": _alias(
        phrases=(
            "esophageal squamous cell carcinoma",
            "oesophageal squamous cell carcinoma",
            "esophagus squamous cell carcinoma",
            "ESCC",
        ),
        terms=("esophagus", "esophageal", "oesophageal", "escc"),
    ),
    "esophagus adenocarcinoma": _alias(
        phrases=(
            "esophageal adenocarcinoma", "oesophageal adenocarcinoma",
            "esophagus adenocarcinoma",
        ),
        terms=("esophagus", "esophageal", "oesophageal"),
    ),
    "gastroesophageal junction adenocarcinoma": _alias(
        phrases=(
            "gastroesophageal junction adenocarcinoma",
            "gastro-oesophageal junction adenocarcinoma",
            "esophagogastric junction adenocarcinoma",
            "GEJ adenocarcinoma",
            "GOJ adenocarcinoma",
        ),
        terms=("gastroesophageal", "gastro-oesophageal", "esophagogastric", "gej", "goj"),
    ),
    "stomach cancer": _alias(
        phrases=(
            "stomach cancer", "gastric cancer", "stomach carcinoma",
            "gastric carcinoma", "gastric neoplasm",
        ),
        terms=("stomach", "gastric"),
        mesh="Stomach Neoplasms",
    ),
    "stomach adenocarcinoma": _alias(
        phrases=("gastric adenocarcinoma", "stomach adenocarcinoma"),
        terms=("stomach", "gastric"),
    ),
    "stomach gastrointestinal stromal tumor (gist)": _alias(
        phrases=(
            "gastric gastrointestinal stromal tumor",
            "gastric gastrointestinal stromal tumour",
            "gastric GIST",
            "stomach GIST",
        ),
        terms=("stomach", "gastric", "gist"),
    ),
    "small intestine cancer": _alias(
        phrases=(
            "small intestine cancer", "small intestinal cancer", "small bowel cancer",
            "small intestine carcinoma", "small bowel carcinoma",
        ),
        terms=("small intestine", "small intestinal", "small bowel"),
        mesh="Intestinal Neoplasms",
    ),
    "small intestine adenocarcinoma": _alias(
        phrases=(
            "small intestine adenocarcinoma", "small intestinal adenocarcinoma",
            "small bowel adenocarcinoma",
        ),
        terms=("small intestine", "small intestinal", "small bowel"),
    ),
    "jejunum and ileum neuroendocrine tumor (net)": _alias(
        phrases=(
            "jejunal neuroendocrine tumor", "ileal neuroendocrine tumor",
            "jejunoileal neuroendocrine tumor", "small bowel neuroendocrine tumor",
            "small intestinal neuroendocrine tumor",
        ),
        terms=("jejunum", "jejunal", "ileum", "ileal", "jejunoileal", "small bowel"),
    ),
    "ampulla of vater adenocarcinoma": _alias(
        phrases=(
            "ampulla of Vater adenocarcinoma", "ampullary adenocarcinoma",
            "ampulla of Vater cancer", "ampullary cancer",
        ),
        terms=("ampulla of vater", "ampullary"),
    ),
    "colorectal cancer": _alias(
        phrases=(
            "colorectal cancer", "colorectal carcinoma", "colorectal neoplasm",
            "colon cancer", "rectal cancer",
        ),
        terms=("colorectal", "colon", "rectal", "rectum"),
        mesh="Colorectal Neoplasms",
    ),
    "colon adenocarcinoma": _alias(
        phrases=("colon adenocarcinoma", "colonic adenocarcinoma"),
        terms=("colon", "colonic"),
    ),
    "rectum adenocarcinoma": _alias(
        phrases=("rectal adenocarcinoma", "rectum adenocarcinoma"),
        terms=("rectal", "rectum"),
    ),
    "liver and intrahepatic bile duct cancer": _alias(
        phrases=(
            "liver cancer", "hepatic cancer", "primary liver cancer",
            "intrahepatic bile duct cancer", "intrahepatic cholangiocarcinoma",
        ),
        terms=("liver", "hepatic", "intrahepatic", "bile duct", "cholangiocarcinoma"),
        mesh="Liver Neoplasms",
    ),
    "liver hepatocellular carcinoma": _alias(
        phrases=("hepatocellular carcinoma", "primary liver cancer", "hepatoma", "HCC"),
        terms=("liver", "hepatic", "hepatocellular", "hepatoma", "hcc"),
    ),
    "intrahepatic cholangiocarcinoma": _alias(
        phrases=("intrahepatic cholangiocarcinoma", "intrahepatic bile duct cancer", "iCCA"),
        terms=("intrahepatic", "bile duct", "cholangiocarcinoma", "icca"),
    ),
    "perihilar cholangiocarcinoma (klatskin tumor)": _alias(
        phrases=(
            "perihilar cholangiocarcinoma", "hilar cholangiocarcinoma",
            "Klatskin tumor", "Klatskin tumour",
        ),
        terms=("perihilar", "hilar", "cholangiocarcinoma", "klatskin"),
    ),
    "distal extrahepatic cholangiocarcinoma": _alias(
        phrases=(
            "distal extrahepatic cholangiocarcinoma",
            "distal bile duct cancer",
            "extrahepatic cholangiocarcinoma",
        ),
        terms=("distal bile duct", "extrahepatic", "cholangiocarcinoma"),
    ),
    "gallbladder adenocarcinoma": _alias(
        phrases=("gallbladder adenocarcinoma", "gallbladder cancer", "gall bladder cancer"),
        terms=("gallbladder", "gall bladder"),
        mesh="Gallbladder Neoplasms",
    ),
    "pancreatic cancer": _alias(
        phrases=("pancreatic cancer", "pancreas cancer", "pancreatic carcinoma", "pancreatic neoplasm"),
        terms=("pancreas", "pancreatic"),
        mesh="Pancreatic Neoplasms",
    ),
    "pancreatic ductal adenocarcinoma": _alias(
        phrases=("pancreatic ductal adenocarcinoma", "pancreatic adenocarcinoma", "PDAC"),
        terms=("pancreas", "pancreatic", "pdac"),
    ),
    "pancreatic neuroendocrine tumor (pannet)": _alias(
        phrases=(
            "pancreatic neuroendocrine tumor", "pancreatic neuroendocrine tumour",
            "PanNET", "pNET",
        ),
        terms=("pancreas", "pancreatic", "pannet", "pnet"),
    ),
}


def _is_parent_scope(record: dict[str, object]) -> bool:
    histology = str(record.get("histology") or "").strip().casefold()
    estimate_type = str(record.get("estimate_type") or "").strip().casefold()
    return histology == "all histologies" or estimate_type.startswith("parent category")


def _belongs_to_parent(
    child: dict[str, object], parent: dict[str, object]
) -> bool:
    """Match subtype records to the same explicit parents used by the website."""
    child_site = str(child.get("primary_site") or "").strip().casefold()
    parent_site = str(parent.get("primary_site") or "").strip().casefold()
    if child_site == parent_site:
        return True
    if parent_site == "colorectum" and child_site in {"colon", "rectum"}:
        return True
    if parent_site == "liver and intrahepatic bile duct":
        child_subsite = str(child.get("anatomic_subsite") or "").strip().casefold()
        return child_site == "liver" or (
            child_site == "bile duct" and child_subsite == "intrahepatic bile duct"
        )
    return False


def digestive_cancer_fetch_manifest(
    path: Path | str = DEFAULT_SCOPES_FILE,
) -> list[dict[str, object]]:
    """Return the ordered, auditable disease list used to build PubMed queries.

    Generic family names are metadata for screening and reporting.  The query
    itself remains specific to the canonical CSV scope so subtype searches do
    not silently become broad parent-cancer searches.
    """
    scope_records = disease_scope_records(path)
    parent_records = [record for record in scope_records if _is_parent_scope(record)]
    manifest: list[dict[str, object]] = []
    missing: list[str] = []

    for record in scope_records:
        canonical_scope = str(record["label"])
        alias = _ALIASES.get(canonical_scope.casefold())
        if alias is None:
            missing.append(canonical_scope)
            continue

        matching_parent = next(
            (
                parent
                for parent in parent_records
                if parent is not record and _belongs_to_parent(record, parent)
            ),
            None,
        )
        generic_name = (
            str(matching_parent["label"])
            if matching_parent is not None
            else _site_cancer_label(str(record.get("primary_site") or "").strip())
        )
        is_parent = _is_parent_scope(record)
        query_phrases = [str(value) for value in alias.get("phrases", [])]
        exact_names = {canonical_scope.casefold(), generic_name.casefold()}
        aliases = [
            phrase for phrase in query_phrases if phrase.casefold() not in exact_names
        ]
        risk_percent = float(record["risk_percent"])

        manifest.append(
            {
                "canonical_scope": canonical_scope,
                "generic_name": generic_name,
                "aliases": aliases,
                "subcategory": None if is_parent else canonical_scope,
                "primary_site": str(record.get("primary_site") or ""),
                "anatomic_subsite": str(record.get("anatomic_subsite") or ""),
                "histology": str(record.get("histology") or ""),
                "specific_subtype": str(record.get("specific_subtype") or ""),
                "mesh": alias.get("mesh"),
                "search_phrases": query_phrases,
                "lifetime_risk_percent": risk_percent,
                "lifetime_risk_proportion": risk_percent / 100.0,
                "query": str(alias["query"]),
            }
        )

    if missing:
        raise ValueError("Missing digestive-cancer aliases: " + ", ".join(missing))
    return manifest


def get_disease_alias(disease: str) -> dict[str, object]:
    """Return PubMed and text-matching aliases for a digestive scope."""
    key = str(disease or "").strip().casefold()
    alias = _ALIASES.get(key)
    if alias is None:
        from nonmalignant_disease_config import ALL_DISEASES, canonical_disease
        canonical = canonical_disease(disease)
        if canonical is not None:
            record = ALL_DISEASES[canonical]
            alias = _alias(
                phrases=record["aliases"], terms=record["aliases"],
                mesh=next(iter(record["mesh_terms"]), None),
            )
    if alias is None:
        escaped = re.escape(key)
        return {
            "query": _fielded_phrases(str(disease or "").strip()),
            "phrases": [str(disease or "").strip()] if key else [],
            "mesh": None,
            "terms": [key] if key else [],
            "patient_phrases": [],
            "pattern": escaped if key else "",
            "score_terms": [key] if key else [],
        }
    return {
        name: list(value) if isinstance(value, list) else value
        for name, value in alias.items()
    }


def digestive_cancer_queries(
    path: Path | str = DEFAULT_SCOPES_FILE,
) -> dict[str, str]:
    """Return ordered PubMed queries for every CSV-backed scope."""
    return {
        str(record["canonical_scope"]): str(record["query"])
        for record in digestive_cancer_fetch_manifest(path)
    }


DIGESTIVE_AND_OTHER_CANCER_TERMS = (
    "esophagus", "esophageal", "oesophageal", "gastroesophageal", "gastric",
    "stomach", "small intestine", "small bowel", "jejunum", "ileum", "ampulla",
    "colorectal", "colon", "rectal", "rectum", "liver", "hepatic", "bile duct",
    "cholangiocarcinoma", "gallbladder", "pancreas", "pancreatic",
    "breast", "ovarian", "ovary", "uterine", "uterus", "endometrial", "cervical",
    "prostate", "lung", "bladder", "kidney", "renal", "brain", "melanoma",
)
