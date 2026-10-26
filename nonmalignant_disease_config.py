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

# The completed September campaign is bound to DISEASES / NEW_DISEASES above.
# Keep later additions separate so its queries, prompts and receipts stay valid.
IBD_PARENT = "Inflammatory bowel disease (IBD)"
CROHNS_DISEASE = "Crohn's disease (CD)"
ULCERATIVE_COLITIS = "Ulcerative colitis (UC)"

IBD_DISEASE_CONFIG = {
    IBD_PARENT: {
        "aliases": (
            "inflammatory bowel disease", "inflammatory bowel diseases", "IBD",
            "Crohn disease", "Crohn's disease", "Crohns disease", "Crohn’s disease",
            "regional enteritis", "regional ileitis", "ulcerative colitis",
            "colitis, ulcerative", "ulcerative proctocolitis", "colitis ulcerosa",
        ),
        "mesh_terms": ("Inflammatory Bowel Diseases",),
        "primary_site": "Intestine",
        "scope_note": "Require incident inflammatory bowel disease. Crohn's disease and ulcerative colitis are subtypes, not interchangeable endpoints. Use an explicitly reported overall IBD estimate for the overall outcome; do not invent an overall estimate from subtype estimates or pool overlapping overall and subtype estimates as independent studies. Irritable bowel syndrome, nonspecific colitis, treatment response, relapse and progression are not incident IBD.",
    },
    CROHNS_DISEASE: {
        "aliases": (
            "Crohn disease", "Crohn's disease", "Crohns disease", "Crohn’s disease",
            "regional enteritis", "regional ileitis",
        ),
        "mesh_terms": ("Crohn Disease",),
        "primary_site": "Intestine",
        "parent": IBD_PARENT,
        "scope_note": "Require separable incident Crohn's disease results. An overall IBD estimate or ulcerative colitis estimate alone cannot establish a Crohn's disease outcome. Treatment response, relapse, disease activity, complications and progression after diagnosis are not incidence.",
    },
    ULCERATIVE_COLITIS: {
        "aliases": (
            "ulcerative colitis", "colitis, ulcerative", "ulcerative proctocolitis",
            "colitis ulcerosa",
        ),
        "mesh_terms": ("Colitis, Ulcerative",),
        "primary_site": "Colon and rectum",
        "parent": IBD_PARENT,
        "scope_note": "Require separable incident ulcerative colitis results. An overall IBD estimate or Crohn's disease estimate alone cannot establish an ulcerative colitis outcome. Nonspecific colitis, treatment response, relapse, disease activity and progression after diagnosis are not incidence.",
    },
}
IBD_DISEASES = tuple(IBD_DISEASE_CONFIG)
ALL_DISEASES = {**DISEASES, **IBD_DISEASE_CONFIG}
ALL_NONMALIGNANT_DISEASES = tuple(ALL_DISEASES)


def canonical_disease(value: str) -> str | None:
    """Recognize a canonical scope without broadening historical aliases."""
    key = str(value or "").strip().casefold()
    return next((name for name in ALL_NONMALIGNANT_DISEASES if name.casefold() == key), None)


def is_nonmalignant_disease(value: str) -> bool:
    return canonical_disease(value) is not None


def disease_queries(diseases: tuple[str, ...] = NEW_DISEASES) -> dict[str, str]:
    """Build exact fielded queries; the default preserves the September run."""
    from digestive_cancer_config import _fielded_phrases

    return {
        name: _fielded_phrases(*record["aliases"], mesh=next(iter(record["mesh_terms"]), None))
        for name in diseases
        for record in (ALL_DISEASES[name],)
    }


def ui_scope_records() -> list[dict[str, object]]:
    """Use the existing parent/child selector schema for nonmalignant scopes."""
    scopes = {
        name: {
            "label": name, "value": name, "primary_site": record["primary_site"],
            "anatomic_subsite": "", "histology": "", "specific_subtype": "",
            "incidence_percent": None, "incidence_basis": "No reference risk supplied",
            "estimate_type": "Nonmalignant disease", "method_and_caveat": record["scope_note"],
            "source_url": "", "children": [], "nonmalignant": True,
        }
        for name, record in ALL_DISEASES.items()
    }
    roots = []
    for name, record in ALL_DISEASES.items():
        parent = record.get("parent")
        if parent:
            scopes[parent]["children"].append(scopes[name])
        else:
            roots.append(scopes[name])
    return roots


def flat_ui_scope_records() -> list[dict[str, object]]:
    """Include child scopes when resolving result and Summary routes."""
    return [scope for parent in ui_scope_records()
            for scope in (parent, *parent["children"])]
