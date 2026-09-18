import hashlib
import json
from unittest.mock import patch

from scripts import comparison_checkpoint_proof as proof
from scripts import run_claude_gemini_parallel_review as review
from scripts import run_nonmalignant_extension as campaign
from tests.test_claude_gemini_parallel_review import gateway_cache_record


def test_gemini_raw_replay_and_legacy_receipt_hold_are_read_only(tmp_path):
    cid = '456|Tomato|Acute pancreatitis'
    expected = {cid: {'context_id': cid, 'pmid': '456', 'pmcid': 'PMC123', 'exposure': 'Tomato',
        'cancer': 'Acute pancreatitis', 'title': 'Synthetic source review', 'outcome': 'Incidence', 'eligibility': 'INCLUDE',
        'needs_full_text': True, 'full_text_eligible': True}}
    body = 'This direct body contains substantive digestive disease incidence evidence. ' * 100
    xml = ('<article><front><article-meta><article-id pub-id-type="pmc">123</article-id>'
        '<article-id pub-id-type="pmid">456</article-id></article-meta></front>'
        '<body><sec><p>' + body + '</p></sec></body></article>').encode()
    review._save_bytes(tmp_path / 'verified_pmc_sources/PMC123/article.xml', xml)
    with patch.object(review.monthly_evidence_update, 'fetch_pmc_full_text', side_effect=AssertionError('no network')):
        text, receipt = review._verified_pmc_text(tmp_path, 'PMC123', '456')
    canonical = review._register_r3_source(tmp_path, 'PMC123', '456', text, receipt)
    raw = {'results': [{'context_id': cid, 'status': 'EXCLUDE', 'exclusion_code': 'EXCLUDE_WRONG_EXPOSURE',
        'reason': 'The article evaluates a different exposure.'}]}
    accepted = review._normalise_r3_payload(raw, expected, pmcid='PMC123', source_sha256=canonical['sha256'], full_text_characters=len(text))
    for row in accepted:
        row.update(review._r3_source_binding(canonical), third_round_status='COMPLETED',
            third_round_model=review.GEMINI_R3_MODEL, source_claude_r2_context_digest=review.stable_digest(expected[cid]))
    _, request_digest = review._gateway_prompt_contract(stage='gemini_r3', model=review.GEMINI_R3_MODEL,
        system=review.monthly_evidence_update.FULL_TEXT_SYSTEM, prompt=review._r3_prompt(expected, text),
        schema=review._response_schema('gemini_r3'), last_feedback='')
    cache = gateway_cache_record(cid, input_digest=request_digest)
    output = json.dumps(raw)
    cache.update(work_unit_key=review._work_unit_key('gemini_r3', [cid], canonical['sha256']),
        exposure_weights={'Tomato': 1}, output_text=output, output_sha256=hashlib.sha256(output.encode()).hexdigest(),
        validated_results=accepted)
    path = tmp_path / 'model_response_cache/gemini_r3' / (cache['work_unit_key'] + '_0001.json')
    campaign.write(path, cache)
    campaign.write(tmp_path / 'gateway_receipts.json', {'receipt_count': 1, 'receipts': [cache]})
    before = {path: path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    result = proof.audit_r3(tmp_path, expected)
    assert result['accepted_rows'] == {cid: accepted[0]}
    assert result['rejected_cache_records'] == []
    assert all(path.read_bytes() == data for path, data in before.items())
    receipt_path = tmp_path / 'verified_pmc_sources/PMC123/receipt.json'
    legacy = campaign.read(receipt_path)
    legacy.pop('receipt_digest')
    campaign.write(receipt_path, legacy)
    legacy_bytes = receipt_path.read_bytes()
    result = proof.audit_r3(tmp_path, expected)
    assert not result['accepted_rows']
    assert result['unproved_context_ids'] == [cid]
    assert receipt_path.read_bytes() == legacy_bytes
