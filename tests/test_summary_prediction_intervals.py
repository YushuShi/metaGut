"""Prediction intervals remain visible without changing saved estimates."""
from copy import deepcopy
import math
from pathlib import Path
from unittest.mock import Mock, patch

import matplotlib.pyplot as plt
import pytest
from scripts import build_summary_plots as plots


def row(low=0.7, high=1.3):
    return {'Exposure': 'vitamin_d', 'number studies': 3, 'Pooled RR': 0.9,
            'lower CI RR': 0.8, 'upper CI RR': 1.0, 'lower PI RR': low,
            'upper PI RR': high, 'total N': 1000, 'total Cases': 20,
            'category': plots.exposure_category('vitamin_d')}


@pytest.mark.parametrize('low,high', [(None,1.3), (0.7,None), (float('nan'),1.3),
    (0.7,float('inf')), (-1,1.3), (0,1.3), (1.3,0.7), ('not estimable',1.3)])
def test_invalid_saved_prediction_bounds_are_not_drawn(low, high):
    axis=Mock()
    assert plots.prediction_interval_bounds(row(low,high)) is None
    assert not plots._draw_prediction_interval(axis,row(low,high),2,0.1,10,color='#123456')
    axis.plot.assert_not_called()
    axis.scatter.assert_not_called()


def test_coincident_pi_and_ci_have_separate_line_and_endcaps():
    axis=Mock();saved=row(0.8,1.0);original=deepcopy(saved)
    assert not plots._draw_prediction_interval(axis,saved,2,0.1,10,color='#123456')
    line,*caps=axis.plot.call_args_list
    assert line.args[:2]==([0.8,1.0],[2.2,2.2])
    assert line.kwargs['linestyle']=='--'
    assert line.kwargs['linewidth']>=1
    assert len(caps)==2
    assert all(call.args[1][0]<2.2<call.args[1][1] for call in caps)
    assert saved==original


def test_wide_pi_marks_both_clipped_ends():
    axis=Mock()
    assert plots._draw_prediction_interval(axis,row(0.01,50),1,0.05,20,color='#123456')
    assert axis.plot.call_args.args[:2]==([0.05,20],[1.2,1.2])
    assert {call.kwargs['marker'] for call in axis.scatter.call_args_list}=={'<','>'}


def test_forest_axis_uses_valid_saved_pi_and_preserves_input():
    values=[row(0.08,8)];original=deepcopy(values);captured=[]
    def save(figure,*args,**kwargs):
        captured.append(figure.axes[1].get_xlim())
    with patch('matplotlib.figure.Figure.savefig',autospec=True,side_effect=save):
        count=plots.forest_plot(Path('/tmp/meta-pi-test/forest.pdf'),values,
            'Prostate cancer' if plots.REPO_ROOT.name=='MetaVir' else ('Colorectal cancer' if plots.REPO_ROOT.name=='metaGut' else 'Lung and bronchus cancer'),
            'protective',False)
    assert count==1 and captured
    assert captured[0][0]<=0.08 and captured[0][1]>=8
    assert values==original


def test_caption_has_localized_availability_qualifier():
    phrases={'en':'where available','zh-CN':'如可估计','zh-TW':'如可估計',
             'nl':'indien beschikbaar','ko':'추정 가능한 경우','es':'cuando está disponible','fr':'si disponible'}
    for locale in plots.supported_languages(plots.REPO_ROOT):
        caption=plots.plot_text('prediction_interval_caption',locale)
        assert '95' in caption and phrases[locale] in caption
