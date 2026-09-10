"""Additive nonmalignant scopes; historical cancer queries remain unchanged.

No baseline incidence is inferred from a cancer scope. These scopes use the
existing unavailable-baseline analysis settings until a reference is supplied.
"""
from __future__ import annotations

DISEASES = {
    "Metabolic dysfunction-associated steatotic liver disease (MASLD / NAFLD)": {
        "aliases": (
            "metabolic dysfunction-associated steatotic liver disease",
            "metabolic dysfunction associated steatotic liver disease",
            "MASLD",
            "non-alcoholic fatty liver disease",
            "nonalcoholic fatty liver disease",
            "non alcoholic fatty liver disease",
            "NAFLD",
            "fatty liver, nonalcoholic",
            "nonalcoholic fatty liver",
            "metabolic dysfunction-associated fatty liver disease",
            "metabolic dysfunction associated fatty liver disease",
            "MAFLD",
        ),
        "mesh_terms": ("Non-alcoholic Fatty Liver Disease",),
        "primary_site": "Liver",
        "scope_note": "Require MASLD/NAFLD or its listed nomenclature. Generic fatty liver or hepatic steatosis is insufficient. MASH/NASH alone is not automatically an eligible subtype.",
    },
    "Gallstone disease / cholelithiasis": {
        "aliases": (
            "cholelithiasis", "cholelithiases", "gallstone disease",
            "gallstone diseases", "gallstone", "gallstones", "gall stone",
            "gall stones", "biliary calculi", "biliary calculus",
            "biliary lithiasis", "cholecystolithiasis", "choledocholithiasis",
        ),
        "mesh_terms": ("Cholelithiasis",),
        "primary_site": "Gallbladder and bile duct",
        "scope_note": "Require gallstone disease/cholelithiasis or the listed biliary-calculus diagnoses. Cholecystitis alone is a distinct disease and is not an alias.",
    },
    "Diverticulitis / diverticular disease": {
        "aliases": (
            "diverticulitis", "colonic diverticulitis", "diverticular disease",
            "diverticular diseases", "colonic diverticular disease",
            "diverticular disease of the colon", "diverticular disease of colon",
            "sigmoid diverticulitis",
        ),
        "mesh_terms": ("Diverticular Diseases",),
        "primary_site": "Colon",
        "scope_note": "Require clinically diagnosed diverticular disease/diverticulitis. Incidental asymptomatic diverticula or diverticulosis alone do not establish the requested outcome.",
    },
    "Acute pancreatitis": {
        "aliases": (
            "acute pancreatitis", "pancreatitis, acute",
            "acute edematous pancreatitis", "acute oedematous pancreatitis",
            "acute necrotizing pancreatitis", "acute necrotising pancreatitis",
            "acute hemorrhagic pancreatitis", "acute haemorrhagic pancreatitis",
            "acute biliary pancreatitis", "gallstone pancreatitis",
        ),
        "mesh_terms": (),
        "primary_site": "Pancreas",
        "scope_note": "Require acute pancreatitis or the listed acute forms. Generic pancreatitis or chronic pancreatitis alone does not establish this outcome.",
    },
}

NEW_DISEASES = tuple(DISEASES)


def canonical_disease(value: str) -> str | None:
    """Recognize an explicit new canonical scope without broadening old names."""
    key = str(value or "").strip().casefold()
    return next((name for name in NEW_DISEASES if name.casefold() == key), None)


def is_nonmalignant_disease(value: str) -> bool:
    return canonical_disease(value) is not None


def disease_queries() -> dict[str, str]:
    """Reuse the current query builder and field every supplied exact alias."""
    from digestive_cancer_config import _fielded_phrases

    return {
        name: _fielded_phrases(*record["aliases"], mesh=next(iter(record["mesh_terms"]), None))
        for name, record in DISEASES.items()
    }


def ui_scope_records() -> list[dict[str, object]]:
    """Append standalone disease entries using the current selector schema."""
    return [
        {
            "label": name, "value": name, "primary_site": record["primary_site"],
            "anatomic_subsite": "", "histology": "", "specific_subtype": "",
            "incidence_percent": None, "incidence_basis": "No reference risk supplied",
            "estimate_type": "Nonmalignant disease", "method_and_caveat": record["scope_note"],
            "source_url": "", "children": [], "nonmalignant": True,
        }
        for name, record in DISEASES.items()
    ]
