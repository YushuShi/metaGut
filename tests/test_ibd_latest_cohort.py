"""IBD and its children use the mandatory final cohort pooling gate."""
import copy
import json

import pytest

from nonmalignant_disease_config import IBD_DISEASES
from scripts import build_summary_plots as summary


def records(disease):
    base = {
        'Design': 'Prospective cohort', 'Reference': 'Synthetic IBD cohort report',
        'Disease': disease, 'Effect Type': 'RR', 'Effect Size': 0.8,
        'Lower CI': 0.6, 'Upper CI': 1.0, 'SE': .1,
        'Sample Size': 1000, 'Cases': 100, 'Quality Score': 'Good',
        'Quality %': 90, 'final_status': 'include',
        'exposure_measurement_type': 'dietary_intake',
    }
    return [dict(base, **{'Effect ID': effect_id, 'PMID': str(999990001+i),
                         'Study': 'Synthetic report '+str(i), 'Year': year,
                         'cohort_name': cohort, **extra})
            for i, (effect_id, cohort, year, extra) in enumerate([
                ('older-nhs2', 'NHS II', 2010, {}),
                ('newer-nhs2', 'NHS II', 2020, {}),
                ('nhs3', 'NHS III', 2018, {}),
                ('unnamed', '', 2022, {}),
                ('ineligible-newer-nhs3', 'NHS III', 2025,
                 {'scientific_pooling_eligible': False}),
            ])]


@pytest.mark.parametrize('disease', IBD_DISEASES)
@pytest.mark.parametrize('dietary', [False, True])
def test_latest_ibd_pooling_keeps_rounds_unknowns_and_all_saved_information(
        tmp_path, disease, dietary, monkeypatch):
    # Any model path is a regression: the view must use saved evidence only.
    for helper in ('extract_data_llm', 'extract_info_llm', 'extract_info_gemini',
                   'screen_article_relevance_llm'):
        monkeypatch.setattr(summary.meta_analysis, helper,
            lambda *a, **k: pytest.fail('Cohort selection must not invoke a model'))
    rows = records(disease)
    original = copy.deepcopy(rows)
    cache = tmp_path/'cache.json'
    cache.write_text(json.dumps({'studies': rows}))
    before = cache.read_bytes()
    default = summary.summarize_cache(cache, disease, 'coffee', dietary)
    latest = summary.summarize_cache(cache, disease, 'coffee', dietary,
                                    keep_latest_cohort=True)
    former_opt_out = summary.summarize_cache(cache, disease, 'coffee', dietary,
                                            keep_latest_cohort=False)
    assert default['number studies'] == former_opt_out['number studies'] == 3
    assert latest['number studies'] == 3
    assert latest['total N'] == 3000
    assert latest['total Cases'] == 300
    assert latest['cohort_selection']['excluded_rows'] == 1
    excluded = latest['cohort_selection']['excluded'][0]
    assert excluded['pmid'] == '999990001'
    assert excluded['retained_pmid'] == '999990002'
    assert latest['cohort_selection']['unknown_cohort_rows'] == 1
    assert rows == original
    assert cache.read_bytes() == before


@pytest.mark.parametrize('disease', IBD_DISEASES)
def test_tied_latest_publications_contribute_once_for_ibd(tmp_path, disease):
    rows = records(disease)[:2]
    rows[0]['Year'] = rows[1]['Year'] = 2020
    cache = tmp_path/'cache.json'
    cache.write_text(json.dumps({'studies': rows}))
    latest = summary.summarize_cache(cache, disease, 'coffee', False,
                                    keep_latest_cohort=True)
    assert latest['number studies'] == 1
    assert latest['cohort_selection']['excluded_rows'] == 1
    assert latest['cohort_selection']['excluded'][0]['date_order_uncertain']
