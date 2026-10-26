"""Completed-policy latest views are additive, sealed and never fall back."""
import hashlib
import json
import shutil
from pathlib import Path

from openpyxl import Workbook,load_workbook
import pytest

import app as web
from cohort_summary_support import bind_cohort_manifest
from ibd_cohort_summary import latest_root,seal_latest_summary,source_binding,install_ibd_summary_adapter
from nonmalignant_disease_config import IBD_DISEASES
from scripts import build_ibd_latest_cohort as producer


def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture
def release(tmp_path,monkeypatch):
    repo=tmp_path/'repo';campaign=repo/'combined/ibd_extension_2026-10-24';view=campaign/'policy_views/source_skips_2026-10-25'
    (repo/'data').mkdir(parents=True);(repo/'data/cohort_registry.json').write_text('{}');(repo/'data/cohort_record_metadata.json').write_text('{}');(repo/'cohort_identity.py').write_text('# fixture policy\n')
    (view/'review').mkdir(parents=True)
    for name in ('discrepancies.csv','skipped_articles.csv'):(view/'review'/name).write_text('pmid,reason\n1,fixture\n')
    scopes={}
    for disease in IBD_DISEASES:
        key=web.summary_scope_key(disease)
        scopes[key]={'label':disease,'workbooks':{'combined':{'filename':'summary.xlsx','available':True,'exposure_count':1},'dietary':{'filename':'summary.xlsx','available':True,'exposure_count':1}},
                     'plots':{name:{'filename':'summary.pdf','available':name=='forest-protective'} for name in web.SUMMARY_PLOT_NAMES}}
    for mode in ('yes','no'):
        cache=view/'subexposure_views'/mode/'Cached_results/coffee';cache.mkdir(parents=True)
        for disease in IBD_DISEASES:(cache/(web.summary_scope_key(disease)+'_incidence_true_all.json')).write_text(json.dumps({'cancer':disease,'exposure':'Coffee','studies':[]}))
        plot=cache.parent.parent/'Plot';plot.mkdir();(plot/'summary.pdf').write_bytes(b'base '+mode.encode());(plot/'summary.xlsx').write_bytes(b'base workbook '+mode.encode());(plot/'summary_manifest.json').write_text(json.dumps({'scopes':scopes}))
    manifest={'schema_version':1,'campaign':'ibd_extension_2026-10-24','publication_status':'complete','policy_id':'full-text-unavailable-skip-2026-10-25-v1',
              'view_path':'policy_views/source_skips_2026-10-25','source_packet_sha256':'a'*64,'excluded_pmids':[str(i) for i in range(1,14)],
              'files':{str(p.relative_to(view)):sha(p) for p in view.rglob('*') if p.is_file()}}
    def save_policy():
        (view/'policy_manifest.json').write_text(json.dumps(manifest))
        (campaign/'active_policy_view.json').write_text(json.dumps({'schema_version':1,'campaign':manifest['campaign'],'view_path':manifest['view_path'],'manifest_sha256':sha(view/'policy_manifest.json')}))
    save_policy()
    monkeypatch.setattr(web,'IBD_RESULTS_DIR',str(campaign));monkeypatch.setattr(web,'BASE_DIR',str(repo));monkeypatch.setattr(web,'NONMALIGNANT_RESULTS_DIR',str(repo/'other'))
    monkeypatch.setattr(web,'PLOT_DIR',str(repo/'historical'));monkeypatch.setattr(web,'CACHE_DIR',str(repo/'cache'));monkeypatch.setattr(web,'SUBEXPOSURE_ROOT',str(repo/'subexposure'))
    with web.app.test_request_context('/summary'):
        selected=web.active_nonmalignant_view(IBD_DISEASES[0])
    originals={str(p):sha(p) for p in view.rglob('*') if p.is_file()}
    for mode in ('yes','no'):
        output=latest_root(selected,mode);output.mkdir(parents=True)
        (output/'summary.pdf').write_bytes(b'latest '+mode.encode());(output/'summary.xlsx').write_bytes(b'latest workbook '+mode.encode())
        summary=bind_cohort_manifest({'include_subexposures':mode,'scopes':json.loads(json.dumps(scopes))},repo)
        (output/'summary_manifest.json').write_text(json.dumps(summary));seal_latest_summary(selected,mode,repo,output)
    return repo,selected,originals,manifest,save_policy


@pytest.mark.parametrize('mode',('yes','no'))
@pytest.mark.parametrize('kind',('plots','workbooks'))
def test_latest_routes_are_separate_and_default_policy_bytes_are_unchanged(release,mode,kind):
    repo,view,originals,_,_=release;key=web.summary_scope_key(IBD_DISEASES[1]);name='forest-protective' if kind=='plots' else 'combined'
    route=f'/summary/{kind}/{key}/{name}?include_subexposures={mode}'
    client=web.app.test_client();latest=client.get(route+'&latest_cohort=yes');default=client.get(route+'&latest_cohort=no')
    assert latest.status_code==default.status_code==200
    assert latest.data==(b'latest ' if kind=='plots' else b'latest workbook ')+mode.encode()
    assert default.data==(b'base ' if kind=='plots' else b'base workbook ')+mode.encode()
    assert all(sha(path)==value for path,value in originals.items())
    latest.close();default.close()


@pytest.mark.parametrize('damage',('asset','summary_manifest','registry','record_metadata','policy','seal'))
def test_latest_tampering_or_stale_bindings_fail_closed(release,damage):
    repo,view,_,manifest,save_policy=release;output=latest_root(view,'yes')
    target={'asset':output/'summary.xlsx','summary_manifest':output/'summary_manifest.json','registry':repo/'data/cohort_registry.json','record_metadata':repo/'data/cohort_record_metadata.json','seal':output/'cohort_latest_release.json'}.get(damage)
    if target:target.write_text('[]' if damage=='seal' else '{"changed":true}')
    else:manifest['new_metadata']='updated';save_policy()
    key=web.summary_scope_key(IBD_DISEASES[1]);route=f'/summary/workbooks/{key}/combined?include_subexposures=yes'
    response=web.app.test_client().get(route+'&latest_cohort=yes');assert response.status_code==(503 if damage=='asset' else 404);assert not response.data.startswith(b'base');response.close()
    response=web.app.test_client().get(route+'&latest_cohort=no');assert response.status_code==200;response.close()


def test_missing_latest_mode_never_uses_base_figures(release):
    _,view,_,_,_=release;shutil.rmtree(latest_root(view,'no'))
    key=web.summary_scope_key(IBD_DISEASES[1]);response=web.app.test_client().get(f'/summary/plots/{key}/forest-protective?latest_cohort=yes&include_subexposures=no')
    assert response.status_code==404;assert not response.data.startswith(b'base');response.close()


def test_singleton_only_notice_retains_workbooks_and_disables_plots(release):
    repo,view,_,_,_=release;output=latest_root(view,'yes');path=output/'summary_manifest.json';summary=json.loads(path.read_text());key=web.summary_scope_key(IBD_DISEASES[1])
    scope=summary['scopes'][key];scope['latest_cohort_notice']='Available single-study exposure estimates are retained in the workbooks; forest and heterogeneity plots are unavailable.'
    for plot in scope['plots'].values():plot['available']=False
    path.write_text(json.dumps(summary));seal_latest_summary(view,'yes',repo,output)
    response=web.app.test_client().get('/summary',query_string={'disease':IBD_DISEASES[1],'latest_cohort':'yes','include_subexposures':'yes'})
    assert response.status_code==200;html=response.get_data(as_text=True)
    assert 'no pooled comparisons available' in html;assert scope['latest_cohort_notice'] in html;assert 'Download workbook' in html
    response=web.app.test_client().get(f'/summary/plots/{key}/forest-protective?latest_cohort=yes');assert response.status_code==404;response.close()


def test_sealing_rejects_changed_policy_input(release):
    repo,view,_,_,_=release;binding=source_binding(view,'yes',verify_files=True)
    relative=next(iter(binding['source_files']));(Path(view['root'])/relative).write_text('{"changed":true}')
    with pytest.raises(ValueError,match='missing or changed'):
        seal_latest_summary(view,'yes',repo,latest_root(view,'yes'))


def test_older_apps_without_ibd_policy_routing_are_unchanged():
    namespace={'load_json':object()};assert install_ibd_summary_adapter(namespace) is False;assert len(namespace)==1


def test_local_startup_installs_ibd_adapter_before_serving():
    import subprocess
    import sys

    script = '''
import runpy
from flask import Flask
def verify_startup(app, **kwargs):
    namespace = app.view_functions['summary'].__globals__
    assert namespace.get('_ibd_latest_summary_adapter_installed') is True
    assert namespace['load_json'].__module__ == 'ibd_cohort_summary'
Flask.run = verify_startup
runpy.run_path('app.py', run_name='__main__')
'''
    result = subprocess.run(
        [sys.executable, '-c', script], cwd=Path(web.__file__).parent,
        capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_singleton_workbooks_keep_estimates_and_gain_mode_labels(tmp_path):
    output=tmp_path;book=Workbook();sheet=book.active;sheet.append(['Exposure','number studies']);sheet.append(['Coffee',1]);book.create_sheet('Cohort selection');book.save(output/'summary.xlsx')
    manifest={'scopes':{'cd':{'workbooks':{'combined':{'filename':'summary.xlsx'},'dietary':{'filename':'summary.xlsx'}}}}}
    producer.annotate_ibd_status(output,manifest,'yes','policy-fixture')
    scope=manifest['scopes']['cd'];assert scope['latest_cohort_pooling_status']['combined']=={'exposure_estimates':1,'standalone_exposure_estimates':1,'pooled_exposure_estimates':0}
    assert 'single-study' in scope['latest_cohort_notice']
    book=load_workbook(output/'summary.xlsx',data_only=True);assert list(book.worksheets[0].values)==[('Exposure','number studies'),('Coffee',1)]
    assert ('Include subexposures','yes') in list(book['Cohort selection'].values);book.close()


def test_promotion_preserves_previous_latest_and_removes_only_obsolete_latest(tmp_path,monkeypatch):
    monkeypatch.setattr(producer,'REPO',tmp_path);base=tmp_path/'Plot';base.mkdir();(base/'default.pdf').write_bytes(b'immutable')
    target=base/'cohort_latest';target.mkdir();(target/'obsolete.pdf').write_bytes(b'old latest')
    stage=tmp_path/'staging';stage.mkdir();(stage/'summary_manifest.json').write_text('{}');(stage/'new.xlsx').write_bytes(b'new latest')
    report=producer.promote(stage,target)
    assert (Path(report['preserved_previous_latest'])/'obsolete.pdf').read_bytes()==b'old latest'
    assert not (target/'obsolete.pdf').exists();assert (base/'default.pdf').read_bytes()==b'immutable'
    assert (target/'new.xlsx').read_bytes()==b'new latest'
