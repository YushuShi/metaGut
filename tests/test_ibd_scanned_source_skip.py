"""Requested scan skips apply to Astra's source fetch without model or network work."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from scripts import monthly_evidence_update as monthly
from scripts import pdf_only_r3_policy as policy
from scripts import run_nonmalignant_extension as runner
from scripts import run_ibd_extension as ibd
from scripts.nonmalignant_reconciliation import _validate_fulltext


class ScannedSourceSkipTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.run = Path(self.temporary.name)
        self.article = {'pmid': '123', 'pmcid': 'PMC123', 'title': 'Study title', 'doi': ''}
        self.save('campaign_manifest.json', {'campaign': 'test_ibd'})
        self.save('candidates.json', {'articles': [self.article]})
        raw = b'''<html><head>
          <link rel="canonical" href="https://pmc.ncbi.nlm.nih.gov/articles/PMC123/">
          <meta name="citation_fulltext_html_url" content="https://pmc.ncbi.nlm.nih.gov/articles/PMC123/">
          <meta name="citation_pdf_url" content="https://pmc.ncbi.nlm.nih.gov/articles/PMC123/pdf/article.pdf">
          <meta name="citation_pmid" content="123"><meta name="citation_title" content="Study title">
          </head><body><div class="pmc-article-section" data-article-id="PMC123">
          <p>Full text is available in PDF format only.</p></div></body></html>'''
        identity = monthly.full_text_source_identities({'articles': [self.article]}, [self.article])['PMC123']
        self.proof = policy.persist_pdf_only_source(self.run/'full_text', raw, 'html',
                                                    pmcid='PMC123', pmid='123', identity=identity)
        self.authorization = {'schema_version': 1, 'campaign': 'test_ibd',
                              'user_instruction': 'Skip full text of these scanned articles.',
                              'articles': [{'pmid': '123', 'pmcid': 'PMC123',
                                            'official_html_sha256': hashlib.sha256(raw).hexdigest()}]}
        self.save('scanned_article_skip_authorization_2026-10-25.json', self.authorization)
        self.comparison = SimpleNamespace(_verified_pmc_text=Mock(side_effect=AssertionError('Unexpected source fetch')))
        self.monthly = SimpleNamespace(full_text_source_identities=monthly.full_text_source_identities,
                                       configure_entrez=Mock(side_effect=AssertionError('Unexpected NCBI request')))

    def save(self, name, value):
        (self.run/name).write_text(json.dumps(value))

    def tearDown(self):
        self.temporary.cleanup()

    def test_requested_skip_returns_auditable_unavailability_without_fetch(self):
        result = runner.full_text_loader(self.run, self.monthly, self.comparison)(self.article)
        self.assertEqual(_validate_fulltext(result), result)
        self.assertEqual(result['disposition'], 'user_requested_scanned_source_skip')
        self.assertEqual(result['receipts']['source_receipt_sha256'], self.proof['receipt_sha256'])
        self.assertFalse((self.run/'astra_sources').exists())
        self.comparison._verified_pmc_text.assert_not_called()
        self.monthly.configure_entrez.assert_not_called()

    def test_mismatched_article_identity_cannot_reuse_skip(self):
        with self.assertRaisesRegex(RuntimeError, 'identity differs'):
            runner.full_text_loader(self.run, self.monthly, self.comparison)({**self.article, 'pmcid': 'PMC999'})

    def test_changed_authorized_source_hash_cannot_reuse_skip(self):
        self.authorization['articles'][0]['official_html_sha256'] = 'changed'
        self.save('scanned_article_skip_authorization_2026-10-25.json', self.authorization)
        with self.assertRaisesRegex(RuntimeError, 'proof is missing or changed'):
            runner.full_text_loader(self.run, self.monthly, self.comparison)(self.article)

    def test_other_articles_keep_the_existing_source_loader(self):
        self.comparison._verified_pmc_text.side_effect = None
        self.comparison._verified_pmc_text.return_value = ('Verified article text', {'source': 'existing'})
        other = {'pmid': '456', 'pmcid': 'PMC456'}
        result = runner.full_text_loader(self.run, self.monthly, self.comparison)(other)
        self.assertEqual(result['status'], 'full_text')
        self.comparison._verified_pmc_text.assert_called_once_with(self.run/'astra_sources', 'PMC456', '456')

    def test_ibd_adjudication_reuses_revalidated_primary_source_without_fetch(self):
        other = {'pmid':'456','pmcid':'PMC456','title':'Other study','doi':''}
        self.save('candidates.json', {'articles':[self.article,other]})
        proof = {'status':'full_text','receipt_sha256':'verified'}
        self.monthly.full_text_source_manifest = Mock(return_value=({'PMC456':'Verified full article'}, {'PMC456':proof}))
        with runner.campaign_profile(ibd.PROFILE):
            result = runner.full_text_loader(self.run, self.monthly, self.comparison)(other)
        self.assertEqual(result['text'],'Verified full article')
        self.assertEqual(result['receipts'],proof)
        self.monthly.full_text_source_manifest.assert_called_once()
        self.comparison._verified_pmc_text.assert_not_called()
        self.monthly.configure_entrez.assert_not_called()
        self.assertFalse((self.run/'astra_sources').exists())

    def test_ibd_adjudication_reuses_verified_comparison_only_source(self):
        other = {'pmid':'456','pmcid':'PMC456','title':'Other study','doi':''}
        self.save('candidates.json', {'articles':[self.article,other]})
        self.monthly.full_text_source_manifest = Mock(return_value=None)
        proof = {'status':'verified_full_text','receipt_digest':'verified'}
        self.comparison._load_cached_verified_source = Mock(return_value=('Comparison article',proof))
        with runner.campaign_profile(ibd.PROFILE):
            result = runner.full_text_loader(self.run, self.monthly, self.comparison)(other)
        self.assertEqual(result['text'],'Comparison article')
        self.assertEqual(result['receipts'],proof)
        self.comparison._load_cached_verified_source.assert_called_once_with(self.run/'validation','PMC456','456')
        self.comparison._verified_pmc_text.assert_not_called()
        self.monthly.configure_entrez.assert_not_called()


if __name__ == '__main__':
    unittest.main()
