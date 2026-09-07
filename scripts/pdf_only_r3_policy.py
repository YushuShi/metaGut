"""User-authorized terminal R3 exclusions for positively proven PDF-only sources.

No publication-age cutoff is inferred. Network failures, generic PDF links and
unverified identity remain unresolved. Existing scientific artifacts are untouched.
"""
from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path

from scripts import screening_contract as contract
from scripts import pmc_pdf_contract as pdf_contract

POLICY_VERSION = 'user-request-2026-09-06-pdf-only-r3-v1'
STATUS = 'excluded_pdf_only_user_policy'
CODE = 'R3-PDF-ONLY'
REASON = ('Excluded under the user\'s R3 source-format policy: the exact-identity official PMC '
          'article explicitly provides PDF-only full text, without complete HTML/JATS text. '
          'No model review, extraction or quality appraisal was performed; publication age was not inferred.')


def _digest(value):
    return contract.digest_json(value)


def _marker(text):
    """Only an affirmative availability sentence proves the article is PDF-only."""
    sentences = re.split(r'(?<=[.!?])\s+|[\r\n]+', re.sub(r'[ \t]+', ' ', text).strip())
    subject = r'(?:this article|the article|full[- ]?text) (?:is )?'
    availability = r'(?:available|provided|accessible)'
    pdf = r'(?:a )?PDF(?: format)?'
    patterns = [subject + availability + r' only (?:as|in) ' + pdf + r'[.!]?',
                subject + r'only ' + availability + r' (?:as|in) ' + pdf + r'[.!]?',
                subject + availability + r' (?:as|in) ' + pdf + r' only[.!]?',
                subject + r'(?:available |provided )?(?:in )?PDF[- ]only(?: format)?[.!]?',
                r'full text is available as a scanned copy of the original print version[.!]?']
    return next((sentence.strip() for sentence in sentences for pattern in patterns
                 if re.fullmatch(pattern, sentence.strip(), re.I)), None)


class _ArticleText(HTMLParser):
    def __init__(self, pmcid):
        super().__init__(convert_charrefs=True)
        self.pmcid, self.depth, self.parts, self.skip = pmcid, 0, [], 0
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.depth:
            if tag == 'div': self.depth += 1
            if tag in {'script', 'style'}: self.skip += 1
        elif tag == 'div' and 'pmc-article-section' in attrs.get('class', '').split() and attrs.get('data-article-id') == self.pmcid:
            self.depth = 1
    def handle_endtag(self, tag):
        if self.depth and tag == 'div': self.depth -= 1
        if self.skip and tag in {'script', 'style'}: self.skip -= 1
    def handle_data(self, text):
        if self.depth and not self.skip: self.parts.append(text)


def prove_pdf_only(raw, source_format, *, pmcid, pmid, identity=None):
    """Return immutable source proof only for an explicit, identity-matched stub."""
    identity = identity or {}
    if not re.fullmatch(r'PMC\d+', pmcid) or not re.fullmatch(r'\d+', str(pmid)):
        return None
    try:
        if source_format == 'xml':
            try:
                contract.validate_and_extract_jats(raw, expected_pmcid=pmcid, expected_pmid=pmid)
            except ValueError:
                pass
            else:
                return None  # Full readable text takes precedence over a PDF link.
            root = ET.fromstring(raw)
            articles = list(contract._top_level_articles(root))
            if len(articles) != 1: return None
            article = articles[0]
            pmcids = {value.upper() if value.upper().startswith('PMC') else 'PMC' + value
                      for value in contract._article_id_values(article, 'pmcid')}
            if pmcids != {pmcid} or set(contract._article_id_values(article, 'pmid')) != {str(pmid)}:
                return None
            bodies = contract._direct_children(article, 'body')
            if len(bodies) != 1: return None
            text = contract._safe_text_without_nested_articles(bodies[0])
            marker = _marker(text)
            if not marker: return None
            source_url = f'https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pmc&id={pmcid[3:]}'
        elif source_format == 'html':
            try:
                contract.validate_and_extract_pmc_html(raw, expected_pmcid=pmcid, expected_pmid=pmid)
            except ValueError:
                pass
            else:
                return None
            parser = pdf_contract._PmcPdfLinkParser(pmcid)
            parser.feed(raw.decode('utf-8')); parser.close()
            source_url = f'https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/'
            if (parser.html_count != 1 or parser.head_count != 1 or parser.head_depth or parser.identity_outside_head
                or parser.canonical_urls != [source_url] or parser.fulltext_urls != [source_url]
                or parser.pmids != [str(pmid)] or parser.article_container_ids != [pmcid]
                or len(parser.titles) != 1 or not identity.get('title')
                or pdf_contract.normalize_identity_text(parser.titles[0]) != pdf_contract.normalize_identity_text(identity['title'])):
                return None
            if identity.get('doi') and [pdf_contract.normalize_doi(item) for item in parser.dois] != [pdf_contract.normalize_doi(identity['doi'])]:
                return None
            if len(parser.pdf_urls) != 1 or not re.fullmatch(rf'https://pmc\.ncbi\.nlm\.nih\.gov/articles/{pmcid}/pdf/[^/?#]+\.pdf', parser.pdf_urls[0]):
                return None
            body = _ArticleText(pmcid); body.feed(raw.decode('utf-8')); body.close()
            marker = _marker(' '.join(body.parts))
            if not marker: return None
        else:
            return None
    except (ValueError, ET.ParseError, UnicodeError):
        return None
    receipt = {'schema_version': 1, 'policy_version': POLICY_VERSION, 'status': STATUS,
               'source_format': f'pmc_pdf_only_{source_format}_stub', 'pmcid': pmcid, 'pmid': str(pmid),
               'source_url': source_url, 'source_artifact': f'{pmcid}.pdf_only_policy.{source_format}',
               'source_sha256': hashlib.sha256(raw).hexdigest(), 'source_bytes': len(raw),
               'identity': dict(identity), 'explicit_pdf_only_statement': marker,
               'decision_origin': 'user_source_format_policy', 'model_calls': 0, 'model_cost_usd': 0,
               'exclusion_code': CODE, 'reason': REASON}
    receipt['receipt_sha256'] = _digest(receipt)
    return receipt


def persist_pdf_only_source(directory, raw, source_format, *, pmcid, pmid, identity=None):
    receipt = prove_pdf_only(raw, source_format, pmcid=pmcid, pmid=pmid, identity=identity)
    if receipt is None: return None
    directory = Path(directory); directory.mkdir(parents=True, exist_ok=True)
    destinations = [(directory / receipt['source_artifact'], raw),
                    (directory / f'{pmcid}.pdf_only_policy.json', (json.dumps(receipt, sort_keys=True, indent=2) + '\n').encode())]
    for destination, content in destinations:
        temporary = destination.with_suffix(destination.suffix + '.tmp')
        temporary.write_bytes(content); temporary.replace(destination)
    return receipt


def load_pdf_only_source(directory, *, pmcid, pmid, identity=None):
    directory = Path(directory); path = directory / f'{pmcid}.pdf_only_policy.json'
    if not path.exists(): return None
    try:
        receipt = json.loads(path.read_text())
        source_format = {'pmc_pdf_only_xml_stub':'xml', 'pmc_pdf_only_html_stub':'html'}[receipt['source_format']]
        source = directory / f'{pmcid}.pdf_only_policy.{source_format}'
        verified = prove_pdf_only(source.read_bytes(), source_format, pmcid=pmcid, pmid=pmid, identity=identity)
        if verified != receipt: raise ValueError('PDF-only policy receipt or source is stale/tampered')
        return verified
    except (KeyError, OSError, ValueError) as exc:
        raise RuntimeError(f'Invalid PDF-only R3 source receipt for {pmcid}: {exc}') from exc


def exclusion_result(context, receipt):
    return {**context, 'full_text_status':'EXCLUDE', 'eligibility':'EXCLUDE', 'poolable':False,
            'exclusion_code':CODE, 'reason':REASON, 'extraction':None, 'jbi':None,
            'pmc_source_status':STATUS, 'pmc_source_receipt_sha256':receipt['receipt_sha256'],
            'r3_policy_version':POLICY_VERSION, 'decision_origin':'user_source_format_policy',
            'source_model':None, 'model_calls':0, 'model_cost_usd':0}


def validate_exclusion_result(item, source, receipt):
    expected = exclusion_result(source, receipt)
    for key in ('full_text_status','eligibility','poolable','exclusion_code','reason','extraction','jbi',
                'pmc_source_status','pmc_source_receipt_sha256','r3_policy_version','decision_origin',
                'source_model','model_calls','model_cost_usd'):
        if item.get(key) != expected[key]:
            raise RuntimeError(f'PDF-only R3 policy result has invalid {key}')
    if (receipt.get('policy_version') != POLICY_VERSION or receipt.get('model_calls') != 0
        or receipt.get('model_cost_usd') != 0 or receipt.get('status') != STATUS
        or receipt.get('pmcid') != str(source.get('pmcid') or '').upper()
        or receipt.get('pmid') != str(source.get('pmid') or '')
        or receipt.get('receipt_sha256') != _digest({key:value for key,value in receipt.items() if key != 'receipt_sha256'})):
        raise RuntimeError('PDF-only R3 policy source binding is invalid')
