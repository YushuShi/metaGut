#!/usr/bin/env python3
"""One bounded recovery pass with original model histories left unchanged.

Only gpt-5.6-luna and gemini-3.7-flash are allowed. Each pending context gets
one request (SDK retries disabled). Gemini accepts verified JATS/HTML text only;
PDF-only sources are source deferrals, never scientific exclusions. Accepted
results overlay the effective release through build_poolability_effective_results.
"""
from __future__ import annotations
import argparse
from collections import Counter
from copy import deepcopy
import hashlib
import json
import re
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import monthly_evidence_update as monthly
from scripts import run_claude_gemini_parallel_review as parallel
from scripts import key_comparison_policy as key_policy

POLICY_DIR = ROOT / 'data/poolability_policy/2026-09-05'
OUTPUT = ROOT / 'data/r3_recovery/2026-09-07'
MODELS = {'chatgpt': 'gpt-5.6-luna', 'claude_gemini': 'gemini-3.7-flash'}


def read(path, default=None):
    return json.loads(path.read_text()) if path.exists() else ({} if default is None else default)


def save(path, data):
    parallel.save_json(path, monthly.json_compatible(data))


def source_for(row, track):
    """Read/validate source bytes in code; never expose full text to Astra."""
    pmcid, pmid = row['pmcid'], row['pmid']
    if pmid == '41391639':
        raise parallel.SourceVerificationProblem('SOURCE_EMBARGO: PMC12917217 is deferred until 2026-12-12; no text available.')
    # Prefer the existing receipt-bound official article, including ChatGPT's
    # saved source when Gemini never obtained a source of its own.
    candidates = []
    source_run = (ROOT / row['policy_source']['path']).parent
    candidates.append(source_run / 'full_text')
    candidates.extend(sorted((ROOT / 'data/monthly_updates').glob('*/full_text')))
    identity = {'title': row.get('title') or '', 'doi': row.get('doi') or ''}
    if not identity['doi']:
        for article in read(source_run / 'candidates.json').get('articles', []):
            if str(article.get('pmid')) == str(pmid):
                identity = {'title': article.get('title') or identity['title'], 'doi': article.get('doi') or ''}
                break
    for directory in dict.fromkeys(candidates):
        receipt = read(directory / f'{pmcid}.receipt.json')
        if not receipt:
            continue
        if track == 'claude_gemini' and receipt.get('source_format') == 'pmc_pdf':
            continue
        loaded = monthly.full_text_source_manifest(directory, {pmcid: pmid}, expected_identities={pmcid: identity})
        if loaded and loaded[0].get(pmcid):
            return loaded[0][pmcid], {'source_directory': str(directory.relative_to(ROOT)), **loaded[1][pmcid]}
    cg_dir = parallel.OUTPUT_DIR
    receipt = read(cg_dir / 'verified_pmc_sources' / pmcid / 'receipt.json')
    if receipt and (track != 'claude_gemini' or receipt.get('source_format') in {'jats_xml', 'pmc_html'}):
        loaded = parallel._load_cached_verified_source(cg_dir, pmcid, pmid)
        if loaded:
            return loaded
    # Fetch only official textual formats. No PDF fetch/extraction fallback.
    failures = []
    for fmt, fetcher, validator in [
        ('jats_xml', monthly.fetch_pmc_full_text, parallel.screening_contract.validate_and_extract_jats),
        ('pmc_html', monthly.fetch_pmc_html_full_text, parallel.screening_contract.validate_and_extract_pmc_html),
    ]:
        try:
            with parallel._configured_local_entrez():
                raw, _ = fetcher(pmcid)
            text, proof = validator(raw, expected_pmcid=pmcid, expected_pmid=pmid,
                                   minimum_characters=monthly.PMC_MINIMUM_TEXT_CHARACTERS)
            path = OUTPUT / 'verified_sources' / pmcid
            path.mkdir(parents=True, exist_ok=True)
            (path / ('article.xml' if fmt == 'jats_xml' else 'article.html')).write_bytes(raw)
            (path / 'body.txt').write_text(text)
            save(path / 'receipt.json', proof)
            return text, {'source_format': fmt, 'source_directory': str(path.relative_to(ROOT)), **proof}
        except Exception as exc:
            failures.append(fmt + ': ' + parallel.safe_error(exc))
    raise parallel.SourceVerificationProblem('NO_VERIFIED_TEXT_SKIP_PDF: ' + ' | '.join(failures))


def pending_rows(track):
    rows = read(POLICY_DIR / f'{track}_effective_results.json')['results']
    return [r for r in rows if r.get('effective_r3_required') and not r.get('manual_review') and not r.get('manual_adjudication')]


def raw_source(row):
    packet = read(ROOT / row['policy_source']['path'])
    rows = list(packet.get('results_by_context', {}).values()) if isinstance(packet.get('results_by_context'), dict) else packet.get('results', [])
    base = next(r for r in rows if r['context_id'] == row['context_id'])
    if monthly.digest_json(base) != row['policy_source']['original_result_digest']:
        raise RuntimeError('Source digest changed: ' + row['context_id'])
    return base


def normalize_recovery_payload(payload, expected, *, pmcid, source_sha256, full_text_characters):
    """Accept a complete independent R3 bundle when a fill was mislabelled a reaffirmation.

    Existing reported key numbers may not change. Nothing is copied from R2
    into this fallback bundle, and the raw model response remains immutable.
    """
    payload = deepcopy(payload)
    for raw in parallel.screening_contract.exact_model_results(payload, expected):
        extraction = raw.get('extraction')
        p = extraction.get('p_value') if isinstance(extraction, dict) else None
        if isinstance(p, str) and re.fullmatch(r'\s*(?:[<>≤≥]=?)\s*0?\.\d+\s*', p):
            extraction['p_value_reported_as'] = p
            extraction['p_value_relation'] = 'less_than' if re.match(r'\s*[<≤]', p) else 'greater_than'
            extraction['p_value'] = None
    kwargs = dict(pmcid=pmcid, source_sha256=source_sha256, full_text_characters=full_text_characters)
    try:
        return parallel._normalise_r3_payload(payload, expected, **kwargs)
    except ValueError as original:
        if str(original).startswith('new R3 estimate lacks atomic identity fields:'):
            missing = {v.strip() for v in str(original).split(':', 1)[1].split(',')}
            if missing <= {'effect_type', 'effect_size', 'total_n'}:
                result = []
                for raw in parallel.screening_contract.exact_model_results(payload, expected):
                    if raw.get('status') != 'ELIGIBLE_NOT_POOLABLE' or not str(raw.get('reason') or '').strip():
                        raise original
                    extraction = monthly.normalize_effective_extraction(raw.get('extraction'))
                    if not monthly.important_missing_fields(extraction):
                        raise original
                    jbi = monthly.normalise_jbi(raw.get('jbi'))
                    result.append({**expected[raw['context_id']], 'extraction': extraction, 'jbi': jbi,
                        'reason': raw['reason'], 'full_text_status': 'ELIGIBLE_NOT_POOLABLE',
                        'final_status': 'ELIGIBLE_NOT_POOLABLE', 'exclusion_code': None,
                        'reaffirms_r2_estimate': False, 'r3_estimate_source': 'r3_independent_incomplete_bundle',
                        'full_text_characters_reviewed': full_text_characters, 'pmc_source_status': 'verified_full_text',
                        'pmc_source_sha256': source_sha256, 'source_identifier': pmcid,
                        'recovery_review_completed_insufficient_quantitative_data': True,
                        'recovery_reaffirmation_note': 'The model explicitly concluded eligible but not poolable; missing key numbers remain missing, with no R2 values copied.'})
                return result
        if str(original) != 'R3 changed an estimate it claimed to reaffirm':
            raise
        corrected = deepcopy(payload)
        rows = parallel.screening_contract.exact_model_results(corrected, expected)
        for raw in rows:
            base = expected[raw['context_id']].get('extraction') or {}
            if raw.get('reaffirms_r2_estimate') is not True or not monthly.important_missing_fields(base):
                raise original
            left = monthly.normalize_effective_extraction(base)
            right = monthly.normalize_effective_extraction(raw.get('extraction'))
            for key in key_policy.KEY_FIELDS:
                if not key_policy.missing(left.get(key)) and (key_policy.missing(right.get(key)) or not key_policy.numeric_equal(left[key], right[key], key)):
                    raise original
            for key in ('effect_type', 'comparison_direction'):
                old = base.get(key)
                if not key_policy.missing(old) and left.get(key) != right.get(key):
                    raise original
            raw['reaffirms_r2_estimate'] = False
        result = parallel._normalise_r3_payload(corrected, expected, **kwargs)
        for row in result:
            row['recovery_reaffirmation_reinterpreted_as_new_bundle'] = True
            row['recovery_reaffirmation_note'] = 'R3 filled missing R2 fields; every existing key number agrees. Accepted the independent R3 bundle without carrying fields from R2.'
        return result


def run(track, max_units=0, repair_invalid=False, retry_source_validation=False):
    model = MODELS[track]
    assert model in {'gpt-5.6-luna', 'gemini-3.7-flash'} and 'astra' not in model
    directory = OUTPUT / track
    directory.mkdir(parents=True, exist_ok=True)
    baseline = directory / 'source_effective_results.json'
    if not baseline.exists():
        baseline.write_bytes((POLICY_DIR / f'{track}_effective_results.json').read_bytes())
    ledger_path = directory / 'attempts.json'
    ledger = read(ledger_path, {'track': track, 'model': model, 'attempts': []})
    attempted = {r['context_id'] for r in ledger['attempts']}
    latest = {r['context_id']: r for r in ledger['attempts']}
    results_path = directory / 'results.json'
    accepted = {r['context_id']: r for r in read(results_path, {'results': []})['results']}
    pending = [r for r in pending_rows(track) if r['context_id'] not in attempted]
    if repair_invalid:
        if track != 'claude_gemini':
            raise ValueError('The user requested a single bounded ChatGPT retry; correction attempts are Gemini-only.')
        pending = [r for r in pending_rows(track) if latest.get(r['context_id'], {}).get('status') == 'unresolved'
                   and latest[r['context_id']].get('received_at') and latest[r['context_id']].get('attempt') == 1]
    if retry_source_validation:
        if track != 'chatgpt':
            raise ValueError('Only unattempted ChatGPT source-identity validation failures are eligible.')
        pending = [r for r in pending_rows(track) if latest.get(r['context_id'], {}).get('error', '').startswith('Invalid complete-source PMC cache')
                   and not latest[r['context_id']].get('received_at') and latest[r['context_id']].get('attempt') == 1]
    if max_units:
        pending = pending[:max_units]
    client = parallel._configure_client().with_options(max_retries=0, timeout=600) if pending else None
    stopped = 'bounded_pass_finished'
    for position, row in enumerate(pending, 1):
        cid = row['context_id']
        attempt = 2 if (repair_invalid or retry_source_validation) else 1
        receipt = {'context_id': cid, 'pmid': row['pmid'], 'model_requested': model, 'requested_at': parallel.now(), 'attempt': attempt}
        print(f'{track} {position}/{len(pending)}: {cid}', flush=True)
        try:
            text, proof = source_for(row, track)
            base = raw_source(row)
            source_sha = hashlib.sha256(text.encode()).hexdigest()
            receipt.update(source_sha256=source_sha, source_proof=proof, full_text_characters=len(text))
            prompt = parallel._r3_prompt({cid: base}, text) + '\n\nOUTPUT JSON SCHEMA:\n' + json.dumps(parallel._r3_response_schema()['schema'], ensure_ascii=False)
            if repair_invalid:
                prompt += '\n\nThe previous response failed validation: ' + latest[cid]['error'] + '\nRe-extract from this article. Set reaffirms_r2_estimate=false whenever any estimate identity field changes. Return a coherent, independent new estimate bundle; do not copy missing numerical fields from R2. If no complete estimate is available, report the gap explicitly.'
            receipt['input_sha256'] = hashlib.sha256(prompt.encode()).hexdigest()
            # Journal before sending, so interruptions cannot silently duplicate calls.
            receipt['status'] = 'request_in_flight'
            ledger['attempts'].append(receipt)
            save(ledger_path, ledger)
            response_raw = client.chat.completions.with_raw_response.create(
                model=model, messages=[{'role': 'system', 'content': monthly.FULL_TEXT_SYSTEM}, {'role': 'user', 'content': prompt}],
                max_completion_tokens=65536,
            )
            response = response_raw.parse()
            output = parallel._chat_completion_text(response)
            headers = parallel._safe_headers(response_raw.headers)
            cost, cost_status = parallel._validated_gateway_cost(headers)
            receipt.update(received_at=parallel.now(), model_reported=response.model, usage=parallel._usage_dict(response),
                           response_cost_usd=cost, cost_header_status=cost_status, safe_gateway_headers=headers,
                           output_sha256=hashlib.sha256(output.encode()).hexdigest(), request_id=getattr(response, '_request_id', None))
            response_path = directory / 'responses' / (hashlib.sha256(cid.encode()).hexdigest() + ('' if attempt == 1 else '_2') + '.json')
            receipt['response_path'] = str(response_path.relative_to(ROOT))
            save(response_path, {'receipt': receipt, 'output_text': output})
            if response.model != model:
                raise ValueError('Gateway returned a different model: ' + str(response.model))
            normalized = normalize_recovery_payload(monthly.json_from_model_text(output), {cid: base},
                pmcid=row['pmcid'], source_sha256=source_sha, full_text_characters=len(text))[0]
            normalized.update(third_round_status='COMPLETED', third_round_model=model,
                recovery_source_result_digest=row['policy_source']['original_result_digest'],
                recovery_receipt=str(response_path.relative_to(ROOT)), recovery_source_proof=proof,
                decision_origin='bounded_r3_model_recovery_2026-09-07')
            accepted[cid] = normalized
            receipt['status'] = 'accepted'
            save(results_path, {'track': track, 'model': model, 'results': list(accepted.values()), 'original_model_history_unchanged': True})
        except Exception as exc:
            receipt['error'] = parallel.safe_error(exc)
            receipt['status'] = 'source_deferred' if isinstance(exc, parallel.SourceVerificationProblem) else 'unresolved'
            if parallel._is_gateway_budget_exhausted(exc):
                receipt['status'] = 'infrastructure_budget_exhausted'
                receipt['billing_status'] = 'rejected_before_response_no_model_receipt'
                stopped = 'gateway_budget_exhausted'
            print(receipt['status'] + ': ' + receipt['error'][:600], flush=True)
        finally:
            if not any(r['context_id'] == cid and r.get('attempt') == attempt for r in ledger['attempts']):
                ledger['attempts'].append(receipt)
            save(ledger_path, ledger)
        if stopped == 'gateway_budget_exhausted':
            break
    latest = {r['context_id']: r for r in ledger['attempts']}
    summary = {'track': track, 'model': model, 'stopped_reason': stopped, 'attempt_status_counts': dict(Counter(r['status'] for r in ledger['attempts'])),
               'context_status_counts': dict(Counter(r['status'] for r in latest.values())),
               'accepted_contexts': len(accepted), 'accepted_pmids': len({r['pmid'] for r in accepted.values()}),
               'gateway_cost_usd': sum(float(r.get('response_cost_usd') or 0) for r in ledger['attempts']),
               'source_rule': 'Gemini receives verified JATS/HTML text; no PDF-only fallback. Astra is forbidden for any full text.'}
    save(directory / 'summary.json', summary)
    print(json.dumps(summary, indent=2))
    return summary


def revalidate_saved(track):
    """Re-apply deterministic validators to saved answers without model calls."""
    directory = OUTPUT / track
    ledger_path = directory / 'attempts.json'
    ledger = read(ledger_path, {'attempts': []})
    records = {r['context_id']: r for r in read(directory / 'source_effective_results.json')['results']}
    results_path = directory / 'results.json'
    accepted = {r['context_id']: r for r in read(results_path, {'results': []})['results']}
    changed = 0
    latest = {r['context_id']: r for r in ledger['attempts']}
    for receipt in ledger['attempts']:
        cid = receipt['context_id']
        if receipt is not latest[cid]:
            continue
        path = ROOT / receipt['response_path'] if receipt.get('response_path') else directory / 'responses' / (hashlib.sha256(cid.encode()).hexdigest() + '.json')
        already = accepted.get(cid)
        if already and already.get('recovery_receipt') == str(path.relative_to(ROOT)):
            continue
        if receipt['status'] not in {'unresolved', 'accepted', 'accepted_after_deterministic_revalidation'} or not path.exists():
            continue
        response = read(path)
        if response['receipt']['model_reported'] != MODELS[track]:
            continue
        if hashlib.sha256(response['output_text'].encode()).hexdigest() != receipt['output_sha256']:
            raise RuntimeError('Saved response digest changed: ' + cid)
        row = records[cid]
        try:
            result = normalize_recovery_payload(monthly.json_from_model_text(response['output_text']), {cid: raw_source(row)},
                pmcid=row['pmcid'], source_sha256=receipt['source_sha256'], full_text_characters=receipt['full_text_characters'])[0]
        except (ValueError, TypeError):
            continue
        result.update(third_round_status='COMPLETED', third_round_model=MODELS[track],
            recovery_source_result_digest=row['policy_source']['original_result_digest'],
            recovery_receipt=str(path.relative_to(ROOT)), recovery_source_proof=receipt['source_proof'],
            decision_origin='bounded_r3_model_recovery_2026-09-07')
        accepted[cid] = result
        if 'error' in receipt:
            receipt['original_validation_failure'] = receipt.pop('error')
        receipt['status'] = 'accepted_after_deterministic_revalidation'
        receipt['revalidation_note'] = result.get('recovery_reaffirmation_note') or 'Per-unit coefficients do not require categorical comparison/reference groups.'
        changed += 1
    save(results_path, {'track': track, 'model': MODELS[track], 'results': list(accepted.values()), 'original_model_history_unchanged': True})
    save(ledger_path, ledger)
    print(json.dumps({'track': track, 'deterministically_recovered': changed, 'new_model_calls': 0}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--track', required=True, choices=MODELS)
    parser.add_argument('--max-units', type=int, default=0)
    parser.add_argument('--revalidate-saved', action='store_true')
    parser.add_argument('--repair-invalid', action='store_true')
    parser.add_argument('--retry-source-validation', action='store_true')
    args = parser.parse_args()
    revalidate_saved(args.track) if args.revalidate_saved else run(args.track, args.max_units, args.repair_invalid, args.retry_source_validation)
