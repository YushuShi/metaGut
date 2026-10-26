"""IBD hierarchy, retrieval and analysis guards without inference requests."""
import json
import re
from pathlib import Path

import pandas as pd
import pytest

import app as web
import meta_analysis
from digestive_cancer_config import (
    baseline_risk_for_disease, digestive_cancer_queries, get_disease_alias,
)
from nonmalignant_disease_config import (
    ALL_NONMALIGNANT_DISEASES, CROHNS_DISEASE, DISEASES, IBD_DISEASE_CONFIG,
    IBD_DISEASES, IBD_PARENT, NEW_DISEASES, ULCERATIVE_COLITIS,
    canonical_disease, disease_queries, flat_ui_scope_records,
)
from scripts import plot_localization


def test_ibd_addition_preserves_the_original_campaign_and_cancer_query_scopes():
    original = (
        'Metabolic dysfunction-associated steatotic liver disease (MASLD / NAFLD)',
        'Gallstone disease / cholelithiasis',
        'Diverticulitis / diverticular disease',
        'Acute pancreatitis',
    )
    assert tuple(DISEASES) == NEW_DISEASES == original
    assert tuple(disease_queries()) == original
    assert len(digestive_cancer_queries()) == 23
    assert set(IBD_DISEASES).isdisjoint(digestive_cancer_queries())
    assert set(ALL_NONMALIGNANT_DISEASES) == set(original + IBD_DISEASES)


def test_existing_selector_exposes_ibd_once_with_two_selectable_children():
    response = web.app.test_client().get('/api/disease-scopes')
    assert response.status_code == 200
    roots = response.get_json()['scopes']
    assert [scope['value'] for scope in roots[-5:-1]] == list(NEW_DISEASES)
    ibd = roots[-1]
    assert ibd['value'] == IBD_PARENT
    assert [child['value'] for child in ibd['children']] == [CROHNS_DISEASE, ULCERATIVE_COLITIS]
    assert all(child['children'] == [] for child in ibd['children'])
    assert set(IBD_DISEASES).isdisjoint(scope['value'] for scope in roots[:-1])
    flat = flat_ui_scope_records()
    assert len(flat) == len({scope['value'] for scope in flat}) == 7
    for scope in [ibd, *ibd['children']]:
        assert scope['nonmalignant'] is True
        assert scope['incidence_percent'] is None
        assert baseline_risk_for_disease(scope['value']) is None


@pytest.mark.parametrize('disease', IBD_DISEASES)
def test_ibd_queries_and_text_matching_use_full_disease_names_and_mesh(disease):
    record = IBD_DISEASE_CONFIG[disease]
    query = disease_queries(IBD_DISEASES)[disease]
    alias = get_disease_alias(disease)
    assert alias['query'] == query
    assert canonical_disease('  ' + disease.swapcase() + '  ') == disease
    for phrase in record['aliases']:
        assert f'"{phrase}"[Title/Abstract]' in query
        assert re.search(alias['pattern'], phrase, re.IGNORECASE)
    for mesh in record['mesh_terms']:
        assert f'"{mesh}"[MeSH Terms]' in query
    assert '"CD"[Title/Abstract]' not in query
    assert '"UC"[Title/Abstract]' not in query
    assert '"colitis"[Title/Abstract]' not in query
    assert '"irritable bowel syndrome"[Title/Abstract]' not in query


def test_parent_retrieval_finds_both_subtypes_without_cross_matching_children():
    parent = get_disease_alias(IBD_PARENT)['pattern']
    crohn = get_disease_alias(CROHNS_DISEASE)['pattern']
    uc = get_disease_alias(ULCERATIVE_COLITIS)['pattern']
    assert re.search(parent, "incident Crohn's disease", re.IGNORECASE)
    assert re.search(parent, 'incident ulcerative colitis', re.IGNORECASE)
    assert not re.search(crohn, 'ulcerative colitis', re.IGNORECASE)
    assert not re.search(uc, "Crohn's disease", re.IGNORECASE)
    assert not re.search(parent, 'irritable bowel syndrome', re.IGNORECASE)


@pytest.mark.parametrize('disease', IBD_DISEASES)
def test_ibd_or_evidence_stays_visible_without_an_invented_baseline(disease):
    row = {
        'Study': 'Example et al. (2025)', 'PMID': '123',
        'Effect Size': .8, 'Lower CI': .6, 'Upper CI': 1.1,
        'Effect Type': 'OR', 'SE': .15, 'Sample Size': 1000, 'Cases': 100,
        'Quality Score': 'Good', 'Quality %': 90, 'final_status': 'include',
        'policy_poolable': True, 'Primary Estimate': True,
    }
    result = meta_analysis.perform_meta_analysis(
        pd.DataFrame([row]), disease, 'Coffee', generate_plots=False)
    assert result['success'] is True
    assert result['headline'] is None
    assert baseline_risk_for_disease(disease) is None
    with pytest.raises(ValueError, match='reference risk'):
        meta_analysis.convert_effect_to_rr(.8, 'OR', disease)
    assert result['studies'][0]['PMID'] == '123'
    assert result['studies'][0]['ui_display_only'] is True
    assert meta_analysis.convert_effect_to_rr(.8, 'RR', disease) == .8
    assert meta_analysis.convert_effect_to_rr(.8, 'IRR', disease) == .8


def test_ibd_selector_and_plot_labels_cover_the_existing_languages():
    root = Path(__file__).resolve().parents[1]
    translations = json.loads((root / 'static/i18n-translations.json').read_text())
    for disease in IBD_DISEASES:
        for locale in ('zh-CN', 'es', 'fr'):
            assert translations[disease][locale]
            assert plot_localization.disease_label(disease, locale) == translations[disease][locale]
