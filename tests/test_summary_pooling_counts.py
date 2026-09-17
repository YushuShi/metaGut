import json

import pytest

from scripts import build_summary_plots as summary


def row(pmid, **changes):
    return {'Study': f'Author (2025) [{pmid}]', 'PMID': str(pmid),
        'Design': 'Prospective cohort', 'Reference': 'Coffee and acute pancreatitis',
        'Effect Size': 0.81234567, 'Lower CI': 0.61234567, 'Upper CI': 1.01234567,
        'Effect Type': 'RR', 'SE': 0.1, 'Sample Size': 1000, 'Cases': 100,
        'Quality Score': 'Good', 'Quality %': 90, 'final_status': 'include',
        'exposure_measurement_type': 'dietary_intake', **changes}


def test_summary_counts_only_rows_actually_pooled_and_keeps_precision(tmp_path, monkeypatch):
    monkeypatch.setattr(summary.meta_analysis, 'get_funnel_interpretation',
        lambda *a, **k: pytest.fail('Summary building must not request a model'))
    path = tmp_path / 'cache.json'
    rows = [row(1), row(2, pool=False), row(3, policy_poolable=False),
        row(4, scientific_pooling_eligible=False), row(5, ui_display_only=True),
        row(6, final_status='human_review'), row(7, **{'Effect Type': 'HR'}),
        row(8, **{'Quality Score': 'Fair'}), row(9, **{'Cases': 49})]
    path.write_text(json.dumps({'studies': rows}))
    for dietary in (False, True):
        result = summary.summarize_cache(path, 'Acute pancreatitis', 'coffee', dietary)
        assert result['number studies'] == 1
        assert result['total N'] == 1000
        assert result['total Cases'] == 100
        assert result['Pooled RR'] == pytest.approx(0.81234567)
        assert result['lower CI RR'] == pytest.approx(0.61234567)
        assert summary._ordered_plot_rows([result], 'protective') == []


def test_no_poolable_rows_produces_no_summary(tmp_path):
    path = tmp_path / 'cache.json'
    path.write_text(json.dumps({'studies': [row(1, pool=False), row(2, **{'Effect Type': 'OR'})]}))
    assert summary.summarize_cache(path, 'Acute pancreatitis', 'coffee', False) is None


def test_strict_build_does_not_silently_publish_failed_analysis(tmp_path, monkeypatch):
    source = tmp_path / 'cache'
    source.mkdir()
    monkeypatch.setattr(summary, 'inventory', lambda _: {'Acute pancreatitis': [(source, 'coffee')]})
    def broken(*args):
        raise ValueError('invalid source')
    monkeypatch.setattr(summary, 'summarize_cache', broken)
    with pytest.raises(ValueError, match='invalid source'):
        summary.build(source, tmp_path / 'plots', languages=('en',), strict=True)
