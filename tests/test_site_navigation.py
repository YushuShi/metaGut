from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class Header(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inside = False
        self.controls = []
        self.links = []
        self.brand = None
        self.dialogs = 0

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == 'header' and 'site-header' in attrs.get('class', '').split():
            self.inside = True
        if not self.inside:
            return
        if 'data-language-toggle' in attrs:
            self.controls.append('language')
        elif attrs.get('id') == 'open-analysis-settings':
            self.controls.append('settings')
        elif tag == 'a' and 'data-site-link' in attrs:
            if 'logo' in attrs.get('class', '').split():
                self.brand = attrs['href']
            else:
                self.controls.append(urlparse(attrs['href']).path)
                self.links.append(attrs['href'])
        if tag == 'dialog' and attrs.get('id') == 'analysis-settings-dialog':
            self.dialogs += 1

    def handle_endtag(self, tag):
        if tag == 'header':
            self.inside = False


@pytest.mark.parametrize('path', ['/', '/summary', '/study-selection', '/about'])
def test_every_view_has_the_same_five_controls_and_preserves_mode_and_language(path):
    import app as web
    web.app.testing = True
    response = web.app.test_client().get(path + '?include_subexposures=no&lang=nl')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    header = Header()
    header.feed(html)
    assert header.controls == ['language', 'settings', '/study-selection', '/summary', '/about']
    assert urlparse(header.brand).path == '/'
    assert header.dialogs == 1
    for href in [header.brand, *header.links]:
        query = parse_qs(urlparse(href).query)
        assert query['include_subexposures'] == ['no']
        assert query['lang'] == ['nl']
    assert '← Back to' not in html
    assert 'Return to analysis' not in html
    assert 'site-navigation.css?v=20260925-hero' in html
    assert 'site-navigation.js?v=20260925-hero' in html


def test_settings_is_nonmodal_so_navigation_remains_available():
    source = (ROOT / 'static/settings.js').read_text()
    assert 'dialog.showModal()' not in source
    assert 'dialog.show()' in source
    assert "event.key==='Escape'" in source
    assert '!dialog.contains(event.target)' in source
    css = (ROOT / 'static/site-navigation.css').read_text()
    assert 'background: var(--primary);' in css
    assert 'var(--site-header-height, 84px)' in css


def test_page_intro_and_method_boilerplate_is_removed():
    source = '\n'.join((ROOT / 'templates' / file).read_text() for file in ['index.html', 'summary.html', 'study_selection.html'])
    for text in ['Synthesize Evidence on', 'Explore associations between', 'Cross-exposure overview',
                 'Random-effects estimates grouped by', 'Summary eligibility:',
                 'Choose a disease scope and exposure to inspect', 'The flow begins at screening.']:
        assert text not in source
    assert 'flow.poolable_reports' in source
    assert 'flow.nonpoolable_reports' in source
    assert 'doi.org/10.1371/journal.pmed.1003583' in source
