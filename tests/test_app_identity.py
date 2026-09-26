import json
from pathlib import Path

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]


def test_app_identity_precedes_controls_and_uses_the_saved_date_hook():
    import app as web
    response = web.app.test_client().get('/')
    assert response.status_code == 200
    page = BeautifulSoup(response.data, 'html.parser')
    hero = page.select_one('.hero .app-identity')
    assert hero.h1.get_text() == 'MetaGut'
    assert hero.h1['translate'] == 'no'
    assert hero.select_one('.app-scope').get_text().strip()
    assert len(page.select('#last-updated')) == 1
    assert hero.select_one('.app-updated time#last-updated') is not None
    assert page.select_one('.site-header #last-updated') is None
    source = (ROOT / 'static/script.js').read_text()
    assert 'updateLastUpdated(configData.last_updated)' in source
    assert 'updateLastUpdated(data.last_run)' not in source


def test_chinese_display_labels_use_nutritional_factor_terminology():
    catalog = json.loads((ROOT / 'static/i18n-translations.json').read_text())
    for labels in catalog.values():
        if not isinstance(labels, dict):
            continue
        for locale in ('zh-CN', 'zh-TW'):
            value = labels.get(locale, '')
            assert '暴露' not in value
            assert '营养营养' not in value and '營養營養' not in value
            assert '因子因子' not in value
    assert catalog['Nutritional Exposure']['zh-CN'] == '营养因子'
