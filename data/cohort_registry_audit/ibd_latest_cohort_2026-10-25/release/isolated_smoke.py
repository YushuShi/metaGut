import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
import app as web
from nonmalignant_disease_config import IBD_DISEASES

web.app.testing = True
client = web.app.test_client()
campaign = Path(web.IBD_RESULTS_DIR)
assert not (Path.cwd()/'data/monthly_updates/ibd_extension_2026-10-24/reconciliation/combined_final_screening.json').exists()
protected = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in campaign.rglob('*.json') if p.is_file() and 'cohort_latest' not in p.parts}
checks = []
for mode in ('yes', 'no'):
    for latest in ('no', 'yes'):
        query = {'include_subexposures': mode, 'latest_cohort': latest}
        for disease in IBD_DISEASES:
            key = web.summary_scope_key(disease)
            response = client.get('/summary', query_string={**query,'disease': disease})
            assert response.status_code == 200, (disease, query, response.get_data(as_text=True)[:400])
            if latest == 'yes': assert 'no pooled comparisons available' in response.get_data(as_text=True)
            response.close()
            with web.app.test_request_context('/summary',query_string=query):
                root = Path(web.summary_plot_root(key));scope = web.load_summary_manifest()['scopes'][key]
            for dataset in ('combined','dietary'):
                item = scope['workbooks'][dataset]
                response = client.get(f'/summary/workbooks/{key}/{dataset}',query_string=query)
                assert response.status_code == 200, (key, query, response.status_code)
                assert response.data == (root/item['filename']).read_bytes()
                response.close()
            exposure = 'Alcohol' if disease == IBD_DISEASES[0] else 'Calcium'
            payload = {'disease': disease,'exposure': exposure,'outcome':'Incidence','exclude_meta':True,
                       'include_subexposures':mode,'analysis_settings':{'keep_latest_cohort':latest=='yes'}}
            response = client.post('/analyze',json=payload)
            assert response.status_code == 200, (payload,response.get_data(as_text=True)[:400])
            data = response.get_json();assert data.get('studies'), (payload,data)
            assert data['analysis_settings']['keep_latest_cohort'] == (latest=='yes')
            assert all(row.get('cohort_record_metadata') is not None for row in data['studies'])
            assert all('Cohort Name' in row and 'Cohort Publication Date' in row for row in data['studies'])
            checks.append({'disease':disease,**query,'displayed_rows':len(data['studies'])})
            response.close()
assert all(hashlib.sha256(p.read_bytes()).hexdigest()==sha for p,sha in protected.items())
print(json.dumps({'status':'passed','root':str(Path.cwd()),'expanded_source_packet_required':False,
                  'summary_pages':12,'workbook_downloads_byte_matched':24,'analysis_requests':checks,
                  'protected_json_files_unchanged':len(protected)},indent=2))
