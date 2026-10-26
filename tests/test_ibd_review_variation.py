"""Supplementary reviewer evidence must retain its native source and call identity."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from scripts import run_nonmalignant_extension as runner


class ReviewVariationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.run = Path(self.temporary.name)
        self.cid = '1|Tea|UC'
        self.save('campaign_manifest.json', {'campaign':'test', 'models':{'r3':'gpt-6-luna'},
                                             'reasoning_efforts':{'r3':'high'}})
        self.save('second_screen.json', {'results':[{'context_id':self.cid,'extraction':{'effect_size':.53}}]})
        source = {}
        for name, key in [('raw_xml','xml'), ('text','txt'), ('source_receipt','json')]:
            path = self.save('full_text/source.'+key, {'source':name})
            source[name+'_artifact'] = str(path.relative_to(self.run))
            source['source_receipt_file_sha256' if name=='source_receipt' else name+'_sha256'] = runner.file_hash(path)
        source['source_receipt_sha256'] = 'verified-source'
        manifest = {'PMC1':{'status':'full_text','receipt_sha256':'verified-source'}}
        third = {'input_digest':'input','prompt_contract_digest':'prompt','source_manifest':manifest,
                 'results':[{'context_id':self.cid,'pmcid':'PMC1','pmid':'1','exposure':'Tea'}],
                 'usage':{'call_ledger':[]}}
        reviews = []
        for ordinal in (1,2):
            row = {'context_id':self.cid,'status':'INCLUDE_META','reason':'Original model appraisal',
                   'extraction':{'effect_size':.53},'jbi':{'checklist_type':'case_control','answers':{}},
                   'reaffirms_r2_estimate':True}
            payload = {'results':[row]}
            raw = {'model':'gpt-6-luna','input_digest':'input','request_parameters':{'reasoning_effort':'high'},
                   'pmc_source_receipt_sha256':'verified-source','source_manifest_sha256':runner.digest(manifest),
                   'prompt_contract_digest':'prompt','request_prompt_sha256':'request',
                   'pmcid':'PMC1','exposure':'Tea','expected_context_ids_digest':runner.digest([self.cid]),
                   'usage_call_ordinal':ordinal,'payload':payload,'payload_sha256':runner.digest(payload)}
            raw['receipt_digest'] = runner.digest(raw)
            path = self.save(f'full_text_response_audit/{ordinal}.response.json', raw)
            validation = self.save(f'full_text_response_audit/{ordinal}.validation.json', {})
            reviews.append({**copy.deepcopy(row),'grade':'Fair','score_percent':0,
                            'raw_response_path':str(path.relative_to(self.run)),
                            'raw_response_sha256':runner.file_hash(path),'raw_receipt_digest':raw['receipt_digest'],
                            'validation_artifact':str(validation.relative_to(self.run)),
                            'validation_sha256':runner.file_hash(validation)})
            third['usage']['call_ledger'].append({'call':ordinal,'model':'gpt-6-luna','exposure':'Tea'})
        self.save('full_text_review.json', third)
        self.evidence = {'context_id':self.cid,'pmcid':'PMC1','pmid':'1','input_digest':'input',
                         'model':'gpt-6-luna','reasoning_effort':'high','request_prompt_sha256':'request',
                         'r2':{'artifact':'second_screen.json','artifact_sha256':runner.file_hash(self.run/'second_screen.json'),
                               'extraction':{'effect_size':.53}},'source_evidence':source,'reviews':reviews}
        self.packet = {'schema_version':1,'campaign':'test','additional_reviews_by_context':{self.cid:self.evidence}}
        self.publish()

    def save(self, name, value):
        path = self.run/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
        return path

    def publish(self):
        self.packet.pop('receipt_digest',None)
        self.packet['receipt_digest'] = runner.digest(self.packet)
        self.save('r3_review_variation.json',self.packet)

    def test_original_reviews_and_paid_identities_revalidate(self):
        self.assertEqual(runner.load_additional_reviews_by_context(self.run),{self.cid:self.evidence})

    def test_modified_raw_response_is_rejected(self):
        self.save(self.evidence['reviews'][0]['raw_response_path'],{'changed':True})
        with self.assertRaisesRegex(RuntimeError,'source changed'):
            runner.load_additional_reviews_by_context(self.run)

    def test_forged_grade_is_rejected_even_with_a_recomputed_outer_seal(self):
        self.evidence['reviews'][0]['grade']='Good'
        self.publish()
        with self.assertRaisesRegex(RuntimeError,'appraisal differs'):
            runner.load_additional_reviews_by_context(self.run)

    def test_different_context_cannot_reuse_the_audit(self):
        self.packet['additional_reviews_by_context']={'2|Tea|UC':self.evidence}
        self.publish()
        with self.assertRaisesRegex(RuntimeError,'unknown context'):
            runner.load_additional_reviews_by_context(self.run)


if __name__ == '__main__':
    unittest.main()
