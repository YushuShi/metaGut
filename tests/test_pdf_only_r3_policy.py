"""PDF-only source exclusions are auditable policy decisions, never model calls."""
from unittest.mock import patch

import pytest

from scripts import monthly_evidence_update as monthly
from scripts import pdf_only_r3_policy as policy
from test_downstream_hardening import write_sealed_abstract_pipeline


def stub(pmid='123', statement='Full text is available in PDF format only.'):
    return f'''<pmc-articleset><article><front><article-meta>
    <article-id pub-id-type="pmc">PMC123</article-id>
    <article-id pub-id-type="pmid">{pmid}</article-id>
    <title-group><article-title>Tomato and stomach cancer</article-title></title-group>
    </article-meta></front><body><p>{statement}</p>
    <p><ext-link>Download PDF</ext-link></p></body></article></pmc-articleset>'''.encode()


@pytest.mark.parametrize('raw', [stub('999'), stub(statement='Download the PDF.'), b'502 Bad Gateway', b'<html>Access denied</html>'])
def test_unproven_or_wrong_identity_source_is_not_a_policy_exclusion(raw):
    assert policy.prove_pdf_only(raw, 'xml', pmcid='PMC123', pmid='123') is None


def test_policy_receipt_is_identity_bound_and_tamper_evident(tmp_path):
    receipt = policy.persist_pdf_only_source(tmp_path, stub(), 'xml', pmcid='PMC123', pmid='123')
    assert receipt['status'] == policy.STATUS and receipt['model_calls'] == 0
    assert policy.load_pdf_only_source(tmp_path, pmcid='PMC123', pmid='123') == receipt
    (tmp_path / 'PMC123.pdf_only_policy.xml').write_bytes(stub('999'))
    with pytest.raises(RuntimeError, match='stale/tampered'):
        policy.load_pdf_only_source(tmp_path, pmcid='PMC123', pmid='123')


def test_actual_r3_pdf_only_stage_uses_zero_model_calls_and_reconstructs_final_exclusion(tmp_path):
    cid = write_sealed_abstract_pipeline(tmp_path, exposure='Tomato', gated=True)
    with patch.object(monthly,'load_runtime_environment'), patch.object(monthly,'configure_entrez',return_value='working'), \
         patch.object(monthly,'configure_cornell') as configure, patch.object(monthly,'cornell_json_call') as model_call, \
         patch.object(monthly,'fetch_pmc_full_text',return_value=(stub(),1)), patch.object(monthly,'write_run_cost_report'):
        packet = monthly.full_text_review(tmp_path)
    configure.assert_not_called(); model_call.assert_not_called()
    assert packet['usage']['calls'] == 0 and packet['llm_review_groups'] == 0
    row = packet['results'][0]
    assert row['context_id'] == cid and row['full_text_status'] == 'EXCLUDE'
    assert row['exclusion_code'] == 'R3-PDF-ONLY' and row['source_model'] is None
    assert row['extraction'] is None and row['jbi'] is None and row['model_calls'] == 0
    second = monthly.load_json(tmp_path / 'second_screen.json',{})
    monthly.validate_full_text_screen_packet(second,packet)
    monthly.validate_full_text_lineage_and_sources(tmp_path,second)
    results,_ = monthly.reconstruct_final_results(tmp_path)
    assert len(results) == 1 and results[0]['exclusion_code'] == policy.CODE
    assert not results[0]['poolable'] and results[0]['source_model'] is None
    before = (tmp_path / 'full_text_review.json').read_bytes()
    with patch.object(monthly,'load_runtime_environment'), patch.object(monthly,'configure_entrez') as entrez, \
         patch.object(monthly,'configure_cornell') as configure, patch.object(monthly,'fetch_pmc_full_text') as fetch, \
         patch.object(monthly,'write_run_cost_report'):
        reused = monthly.full_text_review(tmp_path)
    entrez.assert_not_called(); configure.assert_not_called(); fetch.assert_not_called()
    assert reused['packet_digest'] == packet['packet_digest']
    assert (tmp_path / 'full_text_review.json').read_bytes() == before


def test_source_failures_remain_retryable_and_do_not_create_policy_records(tmp_path):
    write_sealed_abstract_pipeline(tmp_path, exposure='Tomato', gated=True)
    with patch.object(monthly,'load_runtime_environment'), patch.object(monthly,'configure_entrez',return_value='working'), \
         patch.object(monthly,'configure_cornell') as configure, \
         patch.object(monthly,'fetch_pmc_full_text',side_effect=monthly.PmcSourceFetchError('timeout',1)):
        with pytest.raises(RuntimeError,match='source preparation remains unresolved'):
            monthly.full_text_review(tmp_path)
    configure.assert_not_called()
    assert not (tmp_path / 'full_text_review.json').exists()
    assert not list((tmp_path / 'full_text').glob('*.pdf_only_policy.json'))
    assert (tmp_path / 'full_text_retrieval_failures.json').exists()


def html_stub(statement='Full text is available in PDF format only.', title='Tomato and stomach cancer'):
    return f'''<html><head><link rel="canonical" href="https://pmc.ncbi.nlm.nih.gov/articles/PMC123/">
    <meta name="citation_fulltext_html_url" content="https://pmc.ncbi.nlm.nih.gov/articles/PMC123/">
    <meta name="citation_pdf_url" content="https://pmc.ncbi.nlm.nih.gov/articles/PMC123/pdf/source.pdf">
    <meta name="citation_pmid" content="123"><meta name="citation_title" content="{title}">
    </head><body><div class="pmc-article-section" data-article-id="PMC123"><p>{statement}</p></div></body></html>'''.encode()


def test_html_policy_requires_exact_official_identity_and_explicit_pdf_only_statement():
    identity = {'title':'Tomato and stomach cancer'}
    proof = policy.prove_pdf_only(html_stub(), 'html', pmcid='PMC123', pmid='123', identity=identity)
    assert proof['source_format'] == 'pmc_pdf_only_html_stub'
    for raw in (html_stub(statement='Download PDF'), html_stub(title='Unrelated article'),
                html_stub().replace(b'https://pmc.ncbi.nlm.nih.gov/',b'https://example.com/')):
        assert policy.prove_pdf_only(raw,'html',pmcid='PMC123',pmid='123',identity=identity) is None


def test_complete_text_takes_precedence_over_pdf_only_marker():
    from test_downstream_hardening import CompletePmcContractTests
    full = CompletePmcContractTests()._xml()
    full = full.replace(b'<body>',b'<body><p>Full text is available in PDF format only.</p>',1)
    assert policy.prove_pdf_only(full,'xml',pmcid='PMC123',pmid='123') is None


def test_policy_packet_rejects_forged_cost_and_receipt():
    receipt = policy.prove_pdf_only(stub(),'xml',pmcid='PMC123',pmid='123')
    context = {'context_id':'synthetic','pmcid':'PMC123','pmid':'123'}
    row = policy.exclusion_result(context,receipt)
    for altered in ({**row,'model_calls':1},{**row,'extraction':{'effect_size':.8}}):
        with pytest.raises(RuntimeError,match='policy result'):
            policy.validate_exclusion_result(altered,context,receipt)
    with pytest.raises(RuntimeError,match='source binding'):
        policy.validate_exclusion_result(row,context,{**receipt,'source_sha256':'forged'})


@pytest.mark.parametrize('statement', [
    'Full text is not only available in PDF but also as HTML.',
    'This article is not available only as PDF.',
    'Only supplementary material for this article is available as PDF.',
    'This article provides supplementary information in PDF only.',
    'It is not true that full text is available only as PDF.',
    'The previous paper states: full text is available only as PDF.',
])
@pytest.mark.parametrize('source_format', ['xml', 'html'])
def test_negation_or_supplement_statement_is_not_pdf_only_proof(statement, source_format):
    raw = stub(statement=statement) if source_format == 'xml' else html_stub(statement=statement)
    assert policy.prove_pdf_only(raw, source_format, pmcid='PMC123', pmid='123',
                                identity={'title': 'Tomato and stomach cancer'}) is None


@pytest.mark.parametrize('statement', [
    'Full text is available in PDF format only.',
    'This article is available only as a PDF.',
    'The article is only available in PDF format.',
    'Full text is available as a scanned copy of the original print version.',
])
def test_affirmative_article_availability_sentence_is_accepted(statement):
    assert policy.prove_pdf_only(stub(statement=statement), 'xml', pmcid='PMC123', pmid='123')
