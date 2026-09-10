"""Publication integration uses real row conversion and hierarchy/pooling policy."""
import copy
import json
from pathlib import Path

import pytest

import meta_analysis
from nonmalignant_disease_config import NEW_DISEASES
from scripts import monthly_evidence_update as engine
from scripts import monthly_evidence_update as monthly
from scripts import run_nonmalignant_extension as campaign
from scripts.nonmalignant_reconciliation import NATIVE, digest
from scripts.subexposure_policy import pooling_rows
from test_downstream_hardening import canonical_extraction


def record(pmid='1', *, status='include', exposure='Coffee', disease=None, **changes):
    raw = canonical_extraction()
    raw['effect_type'] = 'RR'
    raw['exposure_measurement_type'] = 'human_biospecimen'
    raw['exposure_subtype'] = 'human_biomarker'
    estimate = engine.normalize_effective_extraction(raw)
    appraisal = engine.normalise_jbi({'checklist_type': 'cohort', 'answers': {f'q{i}': 'Yes' for i in range(1, 12)}})
    assert engine.is_poolable(estimate, appraisal)
    disease = disease or NEW_DISEASES[0]
    result = {'context_id': f'{pmid}|{exposure}|{disease}', 'pmid': pmid,
              'exposure': exposure, 'disease': disease, 'cancer': disease,
              'outcome': 'Incidence', 'endpoint': 'Incidence',
              'published_date': '2025-01-01', 'authors': ['Example A'],
              'title': f'{exposure} and incident {disease}',
              'final_status': NATIVE[status], 'final_classification': status,
              'eligibility': 'EXCLUDE' if status == 'exclude' else 'INCLUDE',
              'display': status != 'exclude', 'pool': status == 'include',
              'final_decision_source': 'astra_abstract', 'selected_pipeline': 'chatgpt',
              'extraction': estimate, 'jbi': appraisal}
    result.update(changes)
    return result


@pytest.fixture
def publication(tmp_path, monkeypatch):
    monkeypatch.setattr(campaign, 'ROOT', tmp_path)
    monkeypatch.setattr(monthly, 'exposure_hierarchy', lambda: {'Child': ('Parent',)})
    calls = []

    def capture(frame, disease, exposure, **kwargs):
        calls.append({'rows': frame.to_dict(orient='records'), 'disease': disease,
                      'exposure': exposure, 'displayed': kwargs['df_all'].to_dict(orient='records')})
        assert kwargs['generate_plots'] is True
        plot_root = Path(kwargs['plot_output_root'])
        view = plot_root.name
        assert view in {'yes', 'no'}
        assert plot_root == tmp_path / 'static' / campaign.RUN_NAME / view
        prefix = f'static/{campaign.RUN_NAME}/{view}'
        assert kwargs['plot_url_prefix'] == prefix
        from scripts.subexposure_policy import key
        return {'plot_url': f'{prefix}/{key(exposure)}/forest.png',
                'funnel_plot_url': f'{prefix}/{key(exposure)}/funnel.png',
                'baujat_plot_url': f'{prefix}/{key(exposure)}/baujat.png'}

    monkeypatch.setattr(meta_analysis, 'perform_meta_analysis', capture)
    run = tmp_path / 'data' / 'monthly_updates' / campaign.RUN_NAME

    def write_packet(rows):
        packet = {'schema_version': 1, 'sealed': True, 'results': copy.deepcopy(rows)}
        packet['packet_digest'] = digest(packet)
        campaign.write(run / 'reconciliation' / 'combined_final_screening.json', packet)
        return packet

    def cache(exposure='Coffee', view='no', disease=None):
        from scripts.subexposure_policy import key
        path = (tmp_path / 'combined' / campaign.RUN_NAME / 'subexposure_views' / view /
                'Cached_results' / key(exposure) /
                f'{key(disease or NEW_DISEASES[0])}_incidence_true_core.json')
        return json.loads(path.read_text())

    return tmp_path, run, calls, write_packet, cache


def test_nonpoolable_visible_excluded_hidden_and_astra_include_enters_numerical_rows(publication):
    root, run, calls, write_packet, cache = publication
    rows = [record('1'), record('2', status='eligible but not poolable'), record('3', status='exclude')]
    invalid = record('4')
    invalid['extraction']['total_n'] = None
    rows.append(invalid)
    packet = write_packet(rows)
    before = copy.deepcopy(packet)
    report = campaign.publish(run, engine)
    assert packet == before
    assert report['displayed_rows'] == 3
    assert report['pooling_rows'] == 1
    assert report['scopes'][0]['displayed_pmids'] == 3
    assert report['scopes'][0]['pooling_pmids'] == 1
    assert len(calls) == 2  # yes/no projections, same one valid direct record
    assert all({row['PMID'] for row in call['rows']} == {'1'} for call in calls)
    saved = cache()
    assert {row['PMID'] for row in saved['studies']} == {'1', '2', '4'}
    nonpoolable = next(row for row in saved['studies'] if row['PMID'] == '2')
    assert nonpoolable['display_only'] is True
    assert nonpoolable['scientific_pooling_eligible'] is False
    assert nonpoolable['final_classification'] == 'eligible but not poolable'
    assert nonpoolable['subexposure_pooling_selected'] is False
    assert saved['studies'][0]['final_decision_source'] == 'astra_abstract'
    assert len(pooling_rows(saved['studies'])) == 1
    for view in ('yes', 'no'):
        plotted = cache(view=view)
        for field, filename in (('plot_url', 'forest'), ('funnel_plot_url', 'funnel'), ('baujat_plot_url', 'baujat')):
            assert plotted[field] == f'static/{campaign.RUN_NAME}/{view}/coffee/{filename}.png'


def test_additional_correlated_estimates_are_visible_but_count_one_population(publication):
    _, run, calls, write_packet, cache = publication
    primary = record('1')
    additional = copy.deepcopy(primary['extraction'])
    additional.update(effect_size=.9, ci_lower=.8, ci_upper=1.1,
                      comparison_type='Second comparison from the same participants')
    primary['additional_extractions'] = [additional]
    write_packet([primary])
    report = campaign.publish(run, engine)
    assert report['displayed_rows'] == 2
    assert report['pooling_rows'] == 1
    assert report['scopes'][0]['pooling_pmids'] == 1
    assert all(len(call['rows']) == 1 for call in calls)
    assert len(cache()['studies']) == 2
    assert sum(row['subexposure_pooling_selected'] for row in cache()['studies']) == 1


def test_parent_yes_inherits_child_and_parent_no_is_direct_only(publication):
    _, run, calls, write_packet, cache = publication
    write_packet([record('1', exposure='Child')])
    report = campaign.publish(run, engine)
    yes, no = cache('Parent', 'yes'), cache('Parent', 'no')
    assert len(yes['studies']) == 1
    assert yes['studies'][0]['subexposure_source'] == 'Child'
    assert yes['studies'][0]['subexposure_inherited'] is True
    assert no['studies'] == []
    assert len(pooling_rows(yes['studies'])) == 1
    assert [call['exposure'] for call in calls].count('Parent') == 1
    parent_report = next(scope for scope in report['scopes'] if scope['exposure'] == 'Parent')
    assert parent_report['displayed_rows'] == 0
    assert parent_report['pooling_rows'] == 0


@pytest.mark.parametrize('alteration', ['digest', 'historical_disease', 'unsealed'])
def test_untrusted_or_out_of_scope_packets_cannot_publish(publication, alteration):
    root, run, calls, write_packet, _ = publication
    packet = write_packet([record('1')])
    if alteration == 'digest':
        packet['results'][0]['extraction']['effect_size'] = 123.
    elif alteration == 'historical_disease':
        packet['results'][0].update(disease='Stomach cancer', cancer='Stomach cancer')
        packet['packet_digest'] = digest({key: value for key, value in packet.items() if key != 'packet_digest'})
    else:
        packet['sealed'] = False
    campaign.write(run / 'reconciliation' / 'combined_final_screening.json', packet)
    with pytest.raises(RuntimeError):
        campaign.publish(run, engine)
    assert calls == []
    assert not (root / 'combined').exists()


def test_publication_writes_only_new_campaign_paths_and_keeps_source_bytes(publication):
    root, run, _, write_packet, _ = publication
    old_paths = [root / 'Cached_results' / 'coffee' / 'old.json',
                 root / 'combined' / 'provisional_ui' / 'manifest.json',
                 root / 'Plot' / 'old-summary.json']
    for path in old_paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"previous":"immutable"}')
    write_packet([record()])
    before = {path: path.read_bytes() for path in root.rglob('*') if path.is_file()}
    campaign.publish(run, engine)
    assert all(path.read_bytes() == content for path, content in before.items())
    added = {path for path in root.rglob('*') if path.is_file()} - set(before)
    assert added
    assert all(path == run / 'publication_report.json' or path.is_relative_to(root / 'combined' / campaign.RUN_NAME)
               for path in added)
