from html.parser import HTMLParser
import json

import app
import preprint_ui


class Controls(HTMLParser):
    def __init__(self, html):
        super().__init__(); self.labels=[]; self.ids=[]; self.options=[]; self.active=False; self.feed(html)
    def handle_starttag(self, tag, items):
        attrs=dict(items)
        if attrs.get('id'):self.ids.append(attrs['id'])
        if tag=='label':self.labels.append(attrs.get('for'))
        if tag=='select':self.active=attrs.get('id')=='settings-include-preprints'
        if tag=='option' and self.active:self.options.append(attrs['value'])
    def handle_endtag(self, tag):
        if tag=='select':self.active=False


def test_preprint_settings_is_accessible_default_off_and_local_status_is_honest(tmp_path, monkeypatch):
    monkeypatch.setattr(preprint_ui,'preprint_manifest_path',lambda root:tmp_path/'missing.json')
    client=app.app.test_client();response=client.get('/',follow_redirects=True)
    assert response.status_code==200
    controls=Controls(response.get_data(as_text=True))
    assert controls.ids.count('settings-include-preprints')==1
    assert 'settings-include-preprints' in controls.labels
    assert controls.options==['false','true']
    status=client.get('/api/preprint-recovery-status')
    assert status.status_code==200 and not status.json['available']
    assert status.json['contexts']==status.json['records']==0


def test_verified_empty_release_reuses_existing_summary_without_changing_modes(tmp_path, monkeypatch):
    manifest=tmp_path/'empty.json';manifest.write_text(json.dumps(dict(schema_version=1,status='complete',contexts=[])))
    monkeypatch.setattr(preprint_ui,'preprint_manifest_path',lambda root:manifest)
    client=app.app.test_client()
    response=client.get('/summary?include_preprints=yes&latest_cohort=no&include_subexposures=no&lang=en',follow_redirects=True)
    assert response.status_code==200
    assert b'preprints_included/' not in response.data
