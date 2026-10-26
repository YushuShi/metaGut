"""Publication verification compares scientific inputs, not changing asset URLs."""
import copy
import json
from pathlib import Path

import pytest

from scripts.verify_ibd_source_skip_publication import EXCLUDED_PMIDS, verify_publication


NAME = 'ulcerative_colitis_uc_incidence_{}_{}.json'


def row(pmid, *, pooled=True):
    return {'PMID':str(pmid),'context_id':str(pmid)+'|Calcium|UC','Direct Exposure':'Calcium',
            'Effect Type':'RR','Effect Size':0.8,'Lower CI':0.7,'Upper CI':0.9,
            'Sample Size':1000,'Cases':100,'Quality Score':'Moderate','Quality %':70,
            'JBI':{'q1':'Yes'},'policy_poolable':pooled,'manual_poolable':pooled,
            'Primary Estimate':pooled,'scientific_pooling_eligible':pooled,
            'subexposure_pooling_selected':pooled,'display_only':not pooled,
            'final_status':'INCLUDE_META' if pooled else 'ELIGIBLE_NOT_POOLABLE'}


def cache(rows, *, asset='old'):
    return {'studies':rows,'plot_url':asset+'/forest.pdf','generated_at':asset,
            'headline':{'pooled_es':0.8,'ci_low':0.7,'ci_upp':0.9,'pi_low':None,'pi_upp':None,
                        'i2':0,'tau2':0,'eggers_p':None,
                        'canonical_rr':{'pooled_es':0.8,'ci_low':0.7,'ci_upp':0.9,'pi_low':None,'pi_upp':None}}}


def write_root(root, payload):
    for relative in ['Cached_results', 'subexposure_views/yes/Cached_results', 'subexposure_views/no/Cached_results']:
        directory=root/relative/'calcium';directory.mkdir(parents=True)
        for flag in ['true','false']:
            for suffix in ['core','all']:
                (directory/NAME.format(flag,suffix)).write_text(json.dumps(payload))


@pytest.fixture
def publication(tmp_path):
    old,new=tmp_path/'old',tmp_path/'new'
    write_root(old,cache([row(1),row(2,pooled=False),row(EXCLUDED_PMIDS[0],pooled=False)]))
    write_root(new,cache([row(1),row(2,pooled=False)],asset='new/policy/generation'))
    return old,new


def verify(roots, **kwargs):
    return verify_publication(*roots,excluded_pmids=list(EXCLUDED_PMIDS),
                              expected_displayed_rows=2,expected_pooling_rows=1,**kwargs)


def mutate(path, edit):
    payload=json.loads(path.read_text());edit(payload);path.write_text(json.dumps(payload))


def test_verifier_is_read_only_ignores_paths_and_compares_selected_inputs(publication):
    files={p:p.read_bytes() for root in publication for p in root.rglob('*') if p.is_file()}
    report=verify(publication)
    assert report['valid'] is True and report['read_only'] is True
    assert report['no_view_displayed_rows']==2 and report['no_view_pooling_rows']==1
    assert report['new_cache_files_scanned']==12
    assert len(report['pooled_scopes_checked'])==2
    assert files=={p:p.read_bytes() for p in files}


def test_excluded_article_in_noncanonical_copy_is_caught(publication):
    path=publication[1]/'Cached_results/calcium'/NAME.format('false','all')
    mutate(path,lambda p:p['studies'].append(row(EXCLUDED_PMIDS[-1],pooled=False)))
    report=verify(publication)
    assert report['valid'] is False
    assert report['excluded_hits'][0]['pmids']==[EXCLUDED_PMIDS[-1]]


@pytest.mark.parametrize('field,value', [('Effect Size',0.81),('Sample Size',999),('Cases',99),('JBI',{'q1':'No'}),('Direct Exposure','Other')])
def test_scientific_pooling_input_change_is_rejected(publication,field,value):
    for path in publication[1].rglob('*.json'):
        mutate(path,lambda p:p['studies'][0].__setitem__(field,value))
    report=verify(publication)
    assert report['valid'] is False
    assert any('scientific tuples changed' in error for error in report['errors'])


@pytest.mark.parametrize('field', ['pooled_es','ci_low','ci_upp','i2','tau2','eggers_p'])
def test_numeric_headline_change_is_rejected(publication,field):
    for path in publication[1].rglob('*.json'):
        mutate(path,lambda p:p['headline'].__setitem__(field,0.123))
    report=verify(publication)
    assert report['valid'] is False
    assert any('headline.'+field+' changed' in error for error in report['errors'])


def test_tiny_numeric_noise_is_tolerated_but_canonical_ci_changes_are_not(publication):
    for path in publication[1].rglob('*.json'):
        mutate(path,lambda p:p['headline'].__setitem__('pooled_es',0.8+1e-14))
    assert verify(publication)['valid'] is True
    for path in publication[1].rglob('*.json'):
        mutate(path,lambda p:p['headline']['canonical_rr'].__setitem__('ci_low',0.6))
    assert verify(publication)['valid'] is False


def test_changed_headline_in_all_copy_is_caught(publication):
    path=publication[1]/'subexposure_views/yes/Cached_results/calcium'/NAME.format('true','all')
    mutate(path,lambda p:p['headline'].__setitem__('pooled_es',0.9))
    assert verify(publication)['valid'] is False


def test_wrong_counts_missing_pooled_scope_and_bad_exclusion_inventory_fail(publication):
    assert verify_publication(*publication,excluded_pmids=list(EXCLUDED_PMIDS),expected_displayed_rows=3,expected_pooling_rows=1)['valid'] is False
    assert verify_publication(*publication,excluded_pmids=list(EXCLUDED_PMIDS)[:-1],expected_displayed_rows=2,expected_pooling_rows=1)['valid'] is False
    directory=publication[1]/'subexposure_views/yes/Cached_results/calcium'
    for path in directory.glob('*.json'):path.unlink()
    report=verify(publication)
    assert report['valid'] is False
    assert any('pooled scope appeared or disappeared' in error for error in report['errors'])
