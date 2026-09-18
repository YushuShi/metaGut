"""Exercise the real scientific engine under request-local case settings."""
from pathlib import Path
import socket

import pandas as pd
import pytest

import analysis_settings_backend as backend
import meta_analysis


SCOPES = {'metaFemina': 'Breast cancer', 'metaGut': 'Colorectal cancer',
          'metaBreath': 'Lung and bronchus cancer', 'metaThyroid': 'Thyroid cancer',
          'metaPee': 'Bladder cancer', 'MetaVir': 'Prostate cancer',
          'MetaCutis_et_ Capillus': 'Atopic dermatitis'}


@pytest.mark.parametrize('risk,minimum,expected', [(1, 0, 6), (1, 50, 2), (10, 50, 3), (10, 1001, 0)])
def test_real_pooling_uses_current_cases_and_inclusive_cutoff(monkeypatch, risk, minimum, expected):
    def no_network(*args, **kwargs):
        raise AssertionError('Pooling saved studies must not access the network')
    monkeypatch.setattr(socket.socket, 'connect', no_network)
    monkeypatch.setattr(backend, '_forest_plots', lambda *args: {})
    monkeypatch.setattr(backend, '_diagnostic_plots', lambda *args: {})
    repository = Path(__file__).resolve().parents[1].name
    disease = SCOPES[repository]
    rows = [{'Study': f'Case check {i}', 'PMID': str(90000000 + i), 'Effect Type': 'RR',
             'Effect Size': 1.1 + i * .04, 'Lower CI': (1.1 + i * .04) * .8,
             'Upper CI': (1.1 + i * .04) * 1.2, 'SE': .1, 'Quality Score': 'Good',
             'Sample Size': 1000, 'Cases': cases, 'Design': 'Prospective cohort',
             'Timing': 'Prospective', 'exposure_measurement_type': 'dietary_intake'}
            for i, cases in enumerate([0, 1, 49, 50, 51, None])]
    settings = backend.normalize_settings({'baseline_source': 'manual', 'manual_risk_percent': risk}, {})
    context = {'settings': settings, 'baseline': backend.resolve_baseline({}, disease, None, settings),
               'quality_filter': 'Moderate+', 'min_cases': minimum, 'repository': repository,
               'disease': disease, 'exposure': 'Coffee'}
    token = backend._ACTIVE.set(context)
    try:
        result = meta_analysis.perform_meta_analysis(pd.DataFrame(rows), disease, 'Coffee',
            generate_plots=False, exclude_meta=True)
    finally:
        backend._ACTIVE.reset(token)
    assert result.get('success'), result.get('error')
    assert len(context['pooled_study_keys']) == expected
    reported_zero = next(row for row in result['studies'] if row['PMID'] == '90000000')
    missing = next(row for row in result['studies'] if row['PMID'] == '90000005')
    assert reported_zero['Cases'] == 0 and reported_zero['Estimated Cases'] is None
    assert missing['Estimated Cases'] == round(1000 * risk / 100)
    assert rows[-1]['Cases'] is None and 'Estimated Cases' not in rows[-1]
