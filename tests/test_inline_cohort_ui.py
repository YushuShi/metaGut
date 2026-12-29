"""Rendered cohort controls have an accessible label and separate summary group."""
from html.parser import HTMLParser

import app


class Controls(HTMLParser):
    def __init__(self,html):
        super().__init__();self.controls={};self.labels=set();self.ids=set();self.active=None;self.options={};self.divs=[];self.containers={};self.forms=[];self.form_stack=[];self.nested_forms=False;self.option_text={};self.option_active=False;self.label_active=None;self.label_text={};self.feed(html)
    def handle_starttag(self,tag,items):
        attrs=dict(items)
        if tag in {'div','form'}:self.divs.append(set(attrs.get('class','').split()))
        if tag=='form':
            if self.form_stack:self.nested_forms=True
            form={'attrs':attrs,'controls':[]};self.forms.append(form);self.form_stack.append(form)
        if tag in {'select','input','button'} and self.form_stack:self.form_stack[-1]['controls'].append({'tag':tag,**attrs})
        if tag in {'select','input','button'} and attrs.get('id'):
            self.containers[attrs['id']]=set().union(*self.divs) if self.divs else set()
        if attrs.get('id'):self.ids.add(attrs['id'])
        if tag=='label':
            self.labels.add(attrs.get('for'));self.label_active=attrs.get('for');self.label_text[self.label_active]=''
        if tag=='select':
            self.active=attrs.get('id');self.controls[self.active]=attrs;self.options[self.active]=[];self.option_text[self.active]=[]
        elif tag=='option' and self.active:
            self.options[self.active].append(attrs);self.option_text[self.active].append('');self.option_active=True
    def handle_endtag(self,tag):
        if tag=='select':self.active=None
        if tag in {'div','form'} and self.divs:self.divs.pop()
        if tag=='form' and self.form_stack:self.form_stack.pop()
        if tag=='option':self.option_active=False
        if tag=='label':self.label_active=None
    def handle_data(self,data):
        if self.option_active and self.active:self.option_text[self.active][-1]+=data
        if self.label_active:self.label_text[self.label_active]+=data


def test_extracted_evidence_control_is_inside_the_studies_section():
    response=app.app.test_client().get('/',follow_redirects=True)
    assert response.status_code==200
    html=response.get_data(as_text=True);controls=Controls(html)
    assert 'evidence-keep-latest-cohort' not in controls.controls
    assert 'settings-keep-latest-cohort' not in controls.controls
    assert html.index('Extracted Studies') < html.index('id="evidence-cohort-help"') < html.index('id="studies-table"')
    assert 'latest eligible publication' in html
    for control in ['filter-timing','filter-min-cases','filter-quality','filter-measure','filter-exposure-type']:
        assert 'evidence-filters' in controls.containers[control]
    for action in ['select-all-btn','deselect-all-btn','update-btn','export-studies-btn']:
        assert 'evidence-filter-actions' in controls.containers[action]
        assert 'evidence-filters' not in controls.containers[action]


def test_about_and_settings_describe_the_same_current_evidence_rules():
    client = app.app.test_client()
    for route in ('/', '/about'):
        response = client.get(route, follow_redirects=True)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert 'latest eligible publication' in html
        assert 'Dietary intake or supplement only' in html
        assert '10-year SEER risk starting at age 60' in html
        assert 'exact two-sided Wald p-value for the same estimate, model and stratum' in html
        assert 'missing sample size alone does not prevent pooling' in html
        assert 'study sample size is still required' not in html


def test_summary_cohort_and_disease_share_a_row_and_keep_get_state():
    client=app.app.test_client()
    for mode in ['yes','no']:
        response=client.get('/summary?latest_cohort='+mode+'&include_subexposures=no&lang=en&source=combined',follow_redirects=True)
        assert response.status_code==200
        html=response.get_data(as_text=True);controls=Controls(html);key='summary-latest-cohort'
        assert key in controls.labels
        # The summary select uses its visible label; the explanatory paragraph
        # was removed at the user's request and has no dangling description.
        assert 'aria-describedby' not in controls.controls[key]
        selected=[option['value'] for option in controls.options[key] if 'selected' in option]
        assert selected==[mode]
        assert 'summary-selector-row' in controls.containers[key]
        disease=next(name for name,attrs in controls.controls.items() if attrs.get('name') in {'scope','disease'} and name!=key)
        assert 'summary-selector-row' in controls.containers[disease]
        assert controls.label_text[key].strip()=='Records from the same cohort'
        assert all('(default)' not in text.casefold() for text in controls.option_text[key])
        assert not controls.nested_forms
        policy_form=next(form for form in controls.forms if any(control.get('id')==key for control in form['controls']))
        disease_form=next(form for form in controls.forms if any(control.get('id')==disease for control in form['controls']))
        for form in [policy_form,disease_form]:
            assert form['attrs'].get('method','get').casefold()=='get'
            hidden={control.get('name'):control.get('value') for control in form['controls'] if control.get('type')=='hidden'}
            assert hidden['include_subexposures']=='no'
            assert hidden['lang']=='en'
        if policy_form is not disease_form:
            assert any(control.get('name')=='source' and control.get('value')=='combined' for control in policy_form['controls'])
            assert any(control.get('name')=='latest_cohort' and control.get('value')==mode for control in disease_form['controls'])


def test_summary_latest_poolable_records_are_the_default():
    response=app.app.test_client().get('/summary',follow_redirects=True)
    assert response.status_code==200
    controls=Controls(response.get_data(as_text=True));key='summary-latest-cohort'
    assert [option['value'] for option in controls.options[key] if 'selected' in option]==['yes']
    assert controls.option_text[key][0].strip()=='Archived results with all records'
