"""Rendered cohort controls have an accessible label and separate summary group."""
from html.parser import HTMLParser
import re

import app


class Controls(HTMLParser):
    def __init__(self,html):
        super().__init__();self.controls={};self.labels=set();self.ids=set();self.active=None;self.options={};self.feed(html)
    def handle_starttag(self,tag,items):
        attrs=dict(items)
        if attrs.get('id'):self.ids.add(attrs['id'])
        if tag=='label':self.labels.add(attrs.get('for'))
        if tag=='select':
            self.active=attrs.get('id');self.controls[self.active]=attrs;self.options[self.active]=[]
        elif tag=='option' and self.active:self.options[self.active].append(attrs)
    def handle_endtag(self,tag):
        if tag=='select':self.active=None


def test_extracted_evidence_control_is_inside_the_studies_section():
    response=app.app.test_client().get('/',follow_redirects=True)
    assert response.status_code==200
    html=response.get_data(as_text=True);controls=Controls(html)
    key='evidence-keep-latest-cohort'
    assert key in controls.labels
    assert controls.controls[key]['aria-describedby'] in controls.ids
    assert [option['value'] for option in controls.options[key]]==['false','true']
    assert html.index('Extracted Studies') < html.index('id="'+key+'"') < html.index('id="filter-timing"')
    assert html.count('id="'+key+'"')==1


def test_summary_cohort_control_has_its_own_group_and_keeps_query_mode():
    client=app.app.test_client()
    for mode in ['yes','no']:
        response=client.get('/summary?latest_cohort='+mode,follow_redirects=True)
        assert response.status_code==200
        html=response.get_data(as_text=True);controls=Controls(html);key='summary-latest-cohort'
        assert key in controls.labels
        assert controls.controls[key]['aria-describedby'] in controls.ids
        selected=[option['value'] for option in controls.options[key] if 'selected' in option]
        assert selected==[mode]
        # Separate structural groups allow visible spacing without joining label/select text.
        assert re.search(r'<(?:form|fieldset)[^>]*class="[^"]*summary-cohort-control',html)
        assert any(attrs.get('name') in {'scope','disease'} for name,attrs in controls.controls.items() if name!=key)
