"""JBI disagreements that change default pooling eligibility."""
from __future__ import annotations

import re


def assessment(record: dict) -> dict:
    """Read nested and historical flat fields without changing the source claim."""
    saved = record.get("jbi") or record.get("jbi_assessment") or {}
    jbi = dict(saved) if isinstance(saved, dict) else {"grade": saved}
    if not jbi.get("grade"):
        value = (jbi.get("rating") or record.get("jbi_grade") or record.get("jbi_quality")
                 or record.get("quality_grade") or record.get("Quality Score"))
        if value:
            jbi["grade"] = value
    for target, key in (("score_percent", "jbi_quality_percent"), ("answers", "jbi_answers")):
        if target not in jbi and key in record:
            jbi[target] = record[key]
    return jbi


def grade(record: dict) -> str:
    return str(assessment(record).get("grade") or "").strip().casefold()


def crosses_jbi_threshold(left: dict, right: dict) -> bool:
    """An absent assessment is neither an inclusion vote nor a Fair grade."""
    grades = {grade(left), grade(right)}
    return "fair" in grades and bool(grades & {"moderate", "good"})


def review_fields(fields, left: dict, right: dict) -> list[str]:
    """Recheck saved comparisons too. Keep independent reasons and original claims."""
    if isinstance(fields, str):
        fields = [part.strip() for part in fields.split(";") if part.strip()]
    if crosses_jbi_threshold(left, right):
        return list(fields)
    return [field for field in fields
            if not re.match(r"^(?:jbi\b|jbi_|quality[._ ](?:grade|rating|score|percent))", field, re.I)]
