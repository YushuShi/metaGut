import json
from pathlib import Path

import pytest
import app as web
from nonmalignant_disease_config import NEW_DISEASES


@pytest.fixture
def saved_summaries(tmp_path, monkeypatch):
    historical = tmp_path/'historical'
    historical.mkdir()
    new = tmp_path/'new'
    scopes = {}
    for mode in ('yes', 'no'):
        target = new/'subexposure_views'/mode/'Plot'
        target.mkdir(parents=True)
        for disease in NEW_DISEASES:
            key = web.summary_scope_key(disease)
            pdf = key+'.pdf'
            workbook = key+'.xlsx'
            (target/pdf).write_bytes(('PDF-'+mode).encode())
            local = target/'locales'/'zh-CN'/pdf
            local.parent.mkdir(parents=True,exist_ok=True)
            local.write_bytes(('Chinese-PDF-'+mode).encode())
            (target/workbook).write_bytes(('Workbook-'+mode).encode())
            scopes[key] = {'disease':disease, 'plots':{'forest-protective':{
                'available':True,'filename':pdf,'locales':{'zh-CN':'locales/zh-CN/'+pdf}}},
                'workbooks':{'combined':{'available':True,'filename':workbook,'exposure_count':2},
                             'dietary':{'available':False,'filename':None,'exposure_count':0}}}
            for plot in web.SUMMARY_PLOT_NAMES:
                scopes[key]['plots'].setdefault(plot, {'available':False})
        (target/'summary_manifest.json').write_text(json.dumps({'scopes':scopes}))
    old_manifest = historical/'summary_manifest.json'
    old_scope = json.loads(json.dumps(next(iter(scopes.values()))))
    old_scope['historical'] = True
    old_scope['disease'] = 'Colorectal cancer'
    old_manifest.write_text(json.dumps({'scopes':{'colorectal_cancer':old_scope}}))
    before = old_manifest.read_bytes()
    monkeypatch.setattr(web,'CACHE_DIR',str(tmp_path/'cache'))
    monkeypatch.setattr(web,'PLOT_DIR',str(historical))
    monkeypatch.setattr(web,'NONMALIGNANT_RESULTS_DIR',str(new))
    yield web.app.test_client(),new,historical
    assert old_manifest.read_bytes() == before


@pytest.mark.parametrize('disease',NEW_DISEASES)
@pytest.mark.parametrize('mode',('yes','no'))
def test_new_summary_downloads_use_matching_additive_scope(saved_summaries,disease,mode):
    client,new,old=saved_summaries
    key=web.summary_scope_key(disease)
    pdf=client.get(f'/summary/plots/{key}/forest-protective',query_string={'include_subexposures':mode,'lang':'zh-CN'})
    assert pdf.status_code==200
    assert pdf.data==('Chinese-PDF-'+mode).encode()
    assert 'no-store' in pdf.headers['Cache-Control']
    pdf.close()
    workbook=client.get(f'/summary/workbooks/{key}/combined',query_string={'include_subexposures':mode})
    assert workbook.status_code==200
    assert workbook.data==('Workbook-'+mode).encode()
    workbook.close()
    page=client.get('/summary',query_string={'disease':disease,'include_subexposures':mode})
    assert page.status_code==200
    assert key.encode() in page.data


def test_new_scope_manifest_cannot_replace_historical_scope(saved_summaries):
    client,new,old=saved_summaries
    path=new/'subexposure_views'/'yes'/'Plot'/'summary_manifest.json'
    data=json.loads(path.read_text())
    data['scopes']['colorectal_cancer']={'historical':False}
    path.write_text(json.dumps(data))
    with web.app.test_request_context('/summary?include_subexposures=yes'):
        assert web.load_summary_manifest()['scopes']['colorectal_cancer']['historical'] is True
        assert web.summary_plot_root('colorectal_cancer')==str(old)


def test_missing_new_asset_does_not_fall_back_to_historical(saved_summaries):
    client,new,old=saved_summaries
    key=web.summary_scope_key(NEW_DISEASES[0])
    (new/'subexposure_views'/'yes'/'Plot'/(key+'.pdf')).unlink()
    (old/(key+'.pdf')).write_bytes(b'wrong historical evidence')
    response=client.get(f'/summary/plots/{key}/forest-protective?include_subexposures=yes')
    assert response.status_code==404


@pytest.fixture
def interim_summaries(saved_summaries):
    import hashlib
    import shutil
    client, new, old = saved_summaries
    view = new/'interim_views'/'verified-001'
    shutil.copytree(new/'subexposure_views', view/'subexposure_views')
    coverage = {'incomplete':True,'original_contexts':100,'retained_contexts':97,'deferred_contexts':3}
    manifest = {'schema_version':1,'campaign':'nonmalignant_extension_2026-09-10',
                'publication_status':'interim_screening_incomplete',
                'view_path':'interim_views/verified-001','screening_coverage':coverage}
    data = json.dumps(manifest).encode()
    (view/'interim_manifest.json').write_bytes(data)
    pointer = {key:manifest[key] for key in ('schema_version','campaign','view_path','screening_coverage')}
    pointer['manifest_sha256'] = hashlib.sha256(data).hexdigest()
    (new/'active_interim_view.json').write_text(json.dumps(pointer))
    return client,new,old,view,pointer


@pytest.mark.parametrize('mode',('yes','no'))
def test_verified_interim_view_routes_caches_and_summary_together(interim_summaries,mode):
    client,new,old,view,pointer = interim_summaries
    disease = NEW_DISEASES[0]
    with web.app.test_request_context('/analyze?include_subexposures='+mode):
        assert web.summary_plot_root(web.summary_scope_key(disease)) == str(view/'subexposure_views'/mode/'Plot')
        assert web.get_cache_path(disease,'Vitamin D','Incidence',True).startswith(str(view))
        assert web.nonmalignant_screening_coverage(disease) == pointer['screening_coverage']
        assert web.nonmalignant_screening_coverage('Colorectal cancer') is None
        assert web.summary_plot_root('colorectal_cancer') == str(old)
    page = client.get('/summary',query_string={'disease':disease,'include_subexposures':mode})
    assert page.status_code == 200
    assert b'Screening incomplete' in page.data
    assert b'97 / 100' in page.data
    historical = client.get('/summary',query_string={'disease':'Colorectal cancer'})
    assert historical.status_code == 200
    assert b'Screening incomplete' not in historical.data
    with web.app.test_request_context('/analyze',json={'disease':disease}):
        response = web.annotate_screening_coverage(web.jsonify({'success':True,'studies':[]}))
        assert response.get_json()['screening_coverage'] == pointer['screening_coverage']
    with web.app.test_request_context('/reanalyze',json={'disease':'Colorectal cancer'}):
        response = web.annotate_screening_coverage(web.jsonify({'success':True,'screening_coverage':pointer['screening_coverage']}))
        assert 'screening_coverage' not in response.get_json()


@pytest.mark.parametrize('damage',('hash','path','campaign','counts','manifest_shape','pointer_shape'))
def test_damaged_interim_selection_fails_closed_without_blocking_historical(interim_summaries,damage):
    import hashlib
    client,new,old,view,pointer = interim_summaries
    path = new/'active_interim_view.json'
    if damage == 'hash': pointer['manifest_sha256'] = '0'*64
    if damage == 'path': pointer['view_path'] = '../historical'
    if damage == 'campaign': pointer['campaign'] = 'unrelated'
    if damage == 'counts': pointer['screening_coverage']['deferred_contexts'] = 0
    if damage == 'manifest_shape':
        (view/'interim_manifest.json').write_bytes(b'[]')
        pointer['manifest_sha256'] = hashlib.sha256(b'[]').hexdigest()
    if damage == 'pointer_shape': pointer = []
    path.write_text(json.dumps(pointer))
    disease = NEW_DISEASES[0]
    response = client.post('/analyze',json={'disease':disease,'exposure':'Vitamin D'})
    assert response.status_code == 503
    page = client.get('/summary',query_string={'disease':disease})
    assert page.status_code == 503
    historical = client.get('/summary',query_string={'disease':'Colorectal cancer'})
    assert historical.status_code == 200
    assert b'Screening incomplete' not in historical.data


def test_active_interim_selection_is_pinned_within_request(interim_summaries):
    client,new,old,view,pointer = interim_summaries
    with web.app.test_request_context('/analyze'):
        assert web.nonmalignant_result_root() == str(view)
        (new/'active_interim_view.json').write_text('[]')
        assert web.nonmalignant_result_root() == str(view)
    with web.app.test_request_context('/analyze'):
        with pytest.raises(web.InvalidInterimView): web.nonmalignant_result_root()


def test_interim_notice_renders_count_translates_and_resets():
    import subprocess
    root = Path(web.__file__).parent
    source = (root/'static/script.js').read_text().split('// Global Error Handler')[0]
    script = r"""
const assert = require('assert');
const nodes = {'[data-coverage-title]':{},'[data-coverage-body]':{}};
const notice = {hidden:true,classList:{toggle(name,value){notice.hidden=value;}},querySelector(key){return nodes[key];}};
const document = {documentElement:{lang:'en'},getElementById(){return notice;}};
const window = {};
""" + source + r"""
renderScreeningCoverage({incomplete:true,deferred_contexts:1234});
assert.equal(notice.hidden,false);
assert.equal(nodes['[data-coverage-title]'].textContent,'Screening incomplete');
assert(nodes['[data-coverage-body]'].textContent.includes('1,234'));
renderScreeningCoverage({incomplete:true,original_contexts:2000,retained_contexts:766,deferred_contexts:1234});
assert(nodes['[data-coverage-body]'].textContent.includes('766 of 2,000'));
window.MetaGutI18n = {getLanguage:()=> 'es',t:(s,v={})=>'ES '+s.replace('{count}',v.count)};
renderScreeningCoverage(lastScreeningCoverage);
assert(nodes['[data-coverage-title]'].textContent.startsWith('ES '));
renderScreeningCoverage(null);
assert.equal(notice.hidden,true);
assert.equal(lastScreeningCoverage,null);
"""
    subprocess.run(['node','-e',script],check=True,capture_output=True,text=True)
