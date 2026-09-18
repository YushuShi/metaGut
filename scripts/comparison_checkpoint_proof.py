"""Read-only proofs for accepted Gut R2 responses; caller configures campaign scope."""
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path


def audit_r2(output_dir, review=None):
    if review is None:
        from scripts import run_claude_gemini_parallel_review as review
    output_dir = Path(output_dir)
    # A stable snapshot is needed; native guard never changes receipts.
    review._assert_no_live_gateway_writer(output_dir)
    hashes = {}
    def read(name):
        path = output_dir / name
        data = path.read_bytes()
        hashes[str(path)] = hashlib.sha256(data).hexdigest()
        return json.loads(data)
    candidates = read('r1_pass_candidates.json')
    first = read('r1_pass_packet.json')
    prepared = review._expected_contexts(candidates)
    review._validate_prepared_r1_queue(output_dir, candidates, first, prepared)
    repaired = read('r2_input_candidates.json')
    metadata = read('r2_official_metadata_repair.json')
    targets = sorted(str(a.get('pmid') or '') for a in candidates['articles'] if not str(a.get('title') or '').strip())
    if (metadata.get('status') != 'complete'
            or metadata.get('source_r1_candidates_digest') != review.stable_digest(candidates)
            or metadata.get('r2_input_candidates_digest') != review.stable_digest(repaired)
            or metadata.get('target_pmids') != targets):
        raise ValueError('Official R2 metadata does not bind the prepared R1 source')
    expected = review._expected_contexts(repaired)
    if set(expected) != set(prepared):
        raise ValueError('Official metadata changed the scientific context set')
    articles = {str(a['pmid']): a for a in repaired['articles']}
    if any(pmid not in articles or not str(articles[pmid].get('title') or '').strip() for pmid in targets):
        raise ValueError('Official metadata target title remains incomplete')
    read('gateway_receipts.json')
    paths = sorted((output_dir / 'model_response_cache/claude_r2').glob('*.json'))
    records = [(path, read(path.relative_to(output_dir))) for path in paths]
    variants, sources, rejected = defaultdict(dict), defaultdict(list), []
    for path, record in records:
        if record.get('validation_status') != 'valid':
            continue
        ids = sorted(record.get('context_ids') or [])
        try:
            if not ids or len(ids) != len(set(ids)) or not set(ids).issubset(expected):
                raise ValueError('Invalid cached context coverage')
            unit = {cid: expected[cid] for cid in ids}
            pmids = list(dict.fromkeys(str(expected[cid]['pmid']) for cid in ids))
            key = review._work_unit_key('claude_r2', ids)
            feedbacks = {''} | {str(prev['validation_error']) for _, prev in records
                if prev.get('work_unit_key') == key and prev.get('validation_error')
                and int(prev.get('attempt') or 0) < int(record.get('attempt') or 0)}
            matched = False
            for feedback in feedbacks:
                _, digest = review._gateway_prompt_contract(stage='claude_r2', model=review.CLAUDE_R2_MODEL,
                    system=review.monthly_evidence_update.SECOND_SCREEN_SYSTEM,
                    prompt=review._r2_prompt([articles[p] for p in pmids], unit),
                    schema=review._response_schema('claude_r2'), last_feedback=feedback)
                if review._cache_matches_current_request(path, record, stage='claude_r2',
                    model=review.CLAUDE_R2_MODEL, base_unit_key=key, dispatch_work_unit_key=key,
                    context_ids=ids, exposure_weights=dict(Counter(v['exposure'] for v in unit.values())), input_digest=digest):
                    matched = True
                    break
            if not matched or record.get('model_reported') != review.CLAUDE_R2_MODEL:
                raise ValueError('Cached request/provider does not match current source/prompt/model')
            accepted = review._accepted_cached_results(output_dir, path, record)
            payload = review.monthly_evidence_update.json_from_model_text(review._verify_cached_raw_output(record))
            reproduced = review._normalise_r2_payload(payload, unit)
            if review.stable_digest(reproduced) != review.stable_digest(accepted):
                raise ValueError('Raw response replay differs from accepted canonical rows')
        except Exception as exc:
            rejected.append({'source_path': str(path), 'context_ids': ids, 'reason': review.safe_error(exc)})
            continue
        for row in reproduced:
            cid = row['context_id']
            variants[cid][review.stable_digest(row)] = row
            sources[cid].append({'source_path': str(path), 'receipt_id': record['receipt_id'],
                                 'input_digest': record['input_digest'], 'output_sha256': record['output_sha256']})
    for name, digest in hashes.items():
        if hashlib.sha256(Path(name).read_bytes()).hexdigest() != digest:
            raise ValueError('Source changed during read-only proof: ' + name)
    competing = sorted(cid for cid, rows in variants.items() if len(rows) > 1)
    accepted = {cid: next(iter(rows.values())) for cid, rows in variants.items() if len(rows) == 1}
    return {'accepted_rows': accepted, 'competing_context_ids': competing,
            'competing_variants': {cid: list(variants[cid].values()) for cid in competing},
            'unproved_context_ids': sorted(set(expected) - set(accepted) - set(competing)),
            'rejected_cache_records': rejected, 'context_proofs': dict(sources),
            'source_file_sha256': hashes, 'source_first_input_digest': first.get('input_digest'),
            'source_r2_input_digest': review.stable_digest({'source_first_input_digest': first.get('input_digest'),
                'r2_input_candidates_digest': metadata.get('r2_input_candidates_digest')}),
            'read_only': True, 'network_calls': 0}


def audit_r3(output_dir, r2_rows, review=None):
    """Prove exact raw Gemini results against local full-article receipts only."""
    if review is None:
        from scripts import run_claude_gemini_parallel_review as review
    output_dir=Path(output_dir)
    review._assert_no_live_gateway_writer(output_dir)
    expected = {cid:row for cid,row in r2_rows.items() if row.get('full_text_eligible')}
    hashes={}
    def read(path):
        data=path.read_bytes();hashes[str(path)]=hashlib.sha256(data).hexdigest();return json.loads(data)
    manifest=read(output_dir/'r3_source_manifest.json') if (output_dir/'r3_source_manifest.json').exists() else {}
    if (output_dir/'gateway_receipts.json').exists():read(output_dir/'gateway_receipts.json')
    records=[(path,read(path)) for path in sorted((output_dir/'model_response_cache/gemini_r3').glob('*.json'))]
    variants,sources,rejected=defaultdict(dict),defaultdict(list),[]
    source_cache={}
    for path,record in records:
        if record.get('validation_status')!='valid':continue
        ids=sorted(record.get('context_ids') or [])
        try:
            if not ids or len(ids)!=len(set(ids)) or not set(ids).issubset(expected):
                raise ValueError('Cached Gemini context coverage differs from proved R2 gate')
            unit={cid:expected[cid] for cid in ids}
            identities={(row['pmcid'],str(row['pmid'])) for row in unit.values()}
            if len(identities)!=1:raise ValueError('Gemini unit spans different source articles')
            pmcid,pmid=next(iter(identities))
            if (pmcid,pmid) not in source_cache:
                for source_path in (output_dir/'verified_pmc_sources'/pmcid).rglob('*'):
                    if source_path.is_file():hashes[str(source_path)]=hashlib.sha256(source_path.read_bytes()).hexdigest()
                saved_receipt=read(output_dir/'verified_pmc_sources'/pmcid/'receipt.json')
                if not saved_receipt.get('receipt_digest'):
                    raise ValueError('Legacy receipt needs explicit offline migration before read-only proof')
                loaded=review._load_cached_verified_source(output_dir,pmcid,pmid)
                if loaded is None:raise ValueError('Verified full article is not available locally')
                text,receipt=loaded
                canonical=review._canonical_source_manifest_entry(pmcid,pmid,text,receipt)
                if manifest.get(pmcid)!=canonical:raise ValueError('Full article receipt differs from source manifest')
                source_cache[(pmcid,pmid)]=(text,canonical)
            text,canonical=source_cache[(pmcid,pmid)]
            source_sha=canonical['sha256']
            key=review._work_unit_key('gemini_r3',ids,source_sha)
            dispatch=review._work_unit_key('gemini_r3',ids)
            feedbacks={''}|{str(prev['validation_error']) for _,prev in records if prev.get('work_unit_key')==key
                and prev.get('validation_error') and int(prev.get('attempt') or 0)<int(record.get('attempt') or 0)}
            matched=False
            for feedback in feedbacks:
                _,digest=review._gateway_prompt_contract(stage='gemini_r3',model=review.GEMINI_R3_MODEL,
                    system=review.monthly_evidence_update.FULL_TEXT_SYSTEM,prompt=review._r3_prompt(unit,text),
                    schema=review._response_schema('gemini_r3'),last_feedback=feedback)
                if review._cache_matches_current_request(path,record,stage='gemini_r3',model=review.GEMINI_R3_MODEL,
                    base_unit_key=key,dispatch_work_unit_key=dispatch,context_ids=ids,
                    exposure_weights=dict(Counter(row['exposure'] for row in unit.values())),input_digest=digest):
                    matched=True;break
            if not matched or record.get('model_reported')!=review.GEMINI_R3_MODEL:
                raise ValueError('Gemini request is not bound to current R2/source/prompt/model')
            accepted=review._accepted_cached_results(output_dir,path,record)
            payload=review.monthly_evidence_update.json_from_model_text(review._verify_cached_raw_output(record))
            reproduced=review._normalise_r3_payload(payload,unit,pmcid=pmcid,source_sha256=source_sha,full_text_characters=len(text))
            binding=review._r3_source_binding(canonical)
            for row in reproduced:
                row.update(binding,third_round_status='COMPLETED',third_round_model=review.GEMINI_R3_MODEL,
                    source_claude_r2_context_digest=review.stable_digest(expected[row['context_id']]))
            review._validate_r3_source_proofs(reproduced,{pmcid:canonical},exact_coverage=True)
            if review.stable_digest(reproduced)!=review.stable_digest(accepted):
                raise ValueError('Raw Gemini replay differs from canonical saved results')
        except Exception as exc:
            rejected.append({'source_path':str(path),'context_ids':ids,'reason':review.safe_error(exc)});continue
        for row in reproduced:
            cid=row['context_id'];variants[cid][review.stable_digest(row)]=row
            sources[cid].append({'source_path':str(path),'receipt_id':record['receipt_id'],
                                'input_digest':record['input_digest'],'output_sha256':record['output_sha256']})
    for name,digest in hashes.items():
        if hashlib.sha256(Path(name).read_bytes()).hexdigest()!=digest:raise ValueError('Source changed during proof: '+name)
    competing=sorted(cid for cid,rows in variants.items() if len(rows)>1)
    accepted={cid:next(iter(rows.values())) for cid,rows in variants.items() if len(rows)==1}
    return {'accepted_rows':accepted,'competing_context_ids':competing,
            'competing_variants':{cid:list(variants[cid].values()) for cid in competing},
            'unproved_context_ids':sorted(set(expected)-set(accepted)-set(competing)),
            'rejected_cache_records':rejected,'context_proofs':dict(sources),'source_file_sha256':hashes,
            'read_only':True,'network_calls':0}
