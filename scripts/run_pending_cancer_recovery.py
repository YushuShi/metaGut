"""Local pending-only recovery under the saved cancer R3 contract.

Requires explicit --execute after the active campaigns finish. Original accepted
overlays, policy packets, and source caches remain byte-identical. No Astra is
configured. Gemini receives only the saved contract's verified JATS/HTML text.
"""
from __future__ import annotations

import argparse
from collections import Counter
import fcntl
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import retry_unresolved_r3 as native
from scripts import local_retry_policy as bounded
from scripts import primary_response_journal as raw_journal

PREPARED = ROOT / 'outputs/local_completion_2026-09-14/cancer/eligible_recovery_2026-09-14'
OUTPUT = ROOT / 'outputs/local_completion_2026-09-14/cancer/pending_recovery_2026-09-14'


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save(path, value):
    native.save(Path(path), value)


def verify_eligibility():
    manifest = native.read(PREPARED / 'source_snapshot_manifest.json')
    report = native.read(PREPARED / 'pending_eligibility.json')
    if sha(PREPARED / 'pending_eligibility.json') != manifest['eligibility_report_sha256']:
        raise RuntimeError('The frozen pending eligibility report changed.')
    for name, proof in manifest['files'].items():
        if sha(PREPARED / name) != proof['sha256'] or sha(proof['source_path']) != proof['sha256']:
            raise RuntimeError('A saved policy, accepted recovery overlay, or source contract changed.')
    if report['full_text_astra_permitted'] is not False:
        raise RuntimeError('The saved recovery prohibits full-text Astra.')
    return report


def copy_file(path, destination, hashes):
    data = path.read_bytes()
    hashes[str(path)] = hashlib.sha256(data).hexdigest()
    raw_journal.immutable_bytes(destination, data)


def isolated_source_loader(output, source_hashes):
    """All native cache validation/migration occurs on private source copies."""
    monthly, comparison = native.monthly, native.parallel
    manifest_loader = monthly.full_text_source_manifest
    comparison_loader = comparison._load_cached_verified_source

    def primary(directory, requirements, *args, **kwargs):
        directory = Path(directory)
        if directory.is_relative_to(output):
            return manifest_loader(directory, requirements, *args, **kwargs)
        copied = output / 'source_validation' / directory.relative_to(ROOT)
        for pmcid in requirements:
            for path in directory.glob(pmcid + '.*'):
                if path.is_file():
                    snapshot = output / 'original_source_snapshot' / path.relative_to(ROOT)
                    copy_file(path, snapshot, source_hashes)
                    if not (copied / path.name).exists():
                        raw_journal.immutable_bytes(copied / path.name, snapshot.read_bytes())
        return manifest_loader(copied, requirements, *args, **kwargs)

    def comparison_source(directory, pmcid, pmid):
        directory = Path(directory)
        copied = output / 'source_validation' / directory.relative_to(ROOT)
        source = directory / 'verified_pmc_sources' / pmcid
        for path in source.rglob('*'):
            if path.is_file():
                snapshot = output / 'original_source_snapshot' / path.relative_to(ROOT)
                copy_file(path, snapshot, source_hashes)
                destination = copied / path.relative_to(directory)
                if not destination.exists():
                    raw_journal.immutable_bytes(destination, snapshot.read_bytes())
        return comparison_loader(copied, pmcid, pmid)

    monthly.full_text_source_manifest = primary
    comparison._load_cached_verified_source = comparison_source


def belongs_to_article(path, pmcid):
    """Match monthly filenames and exact comparison-cache article folders."""
    path=Path(path)
    return path.name.startswith(pmcid+'.') or pmcid in path.parts


class VerifiedSourceStore:
    """Reuse a saved native-verified article with immutable bytes and receipts."""
    def __init__(self, output, source_hashes, loader):
        self.output=Path(output)
        self.source_hashes=source_hashes
        self.loader=loader

    def __call__(self, row, track):
        identity={'track':track,'pmcid':row['pmcid'],'pmid':str(row['pmid'])}
        folder=self.output/'verified_source_store'/hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()
        state_path=folder/'source_operation.json'
        state=native.read(state_path,{'identity':identity,'attempts':[]})
        if state['identity']!=identity:
            raise RuntimeError('An isolated source cache has a different article identity.')
        if state.get('status')=='complete':
            receipt_path=folder/state['receipt_path']
            receipt=native.read(receipt_path)
            if sha(receipt_path)!=state['receipt_sha256'] or receipt['identity']!=identity:
                raise RuntimeError('The immutable native-verified source receipt changed.')
            for name,digest in receipt['artifact_sha256'].items():
                if sha(self.output/name)!=digest:
                    raise RuntimeError('A native-verified source artifact changed; no new request is permitted.')
            for name,digest in receipt['original_source_sha256'].items():
                if sha(name)!=digest:
                    raise RuntimeError('An inherited source artifact changed; no new request is permitted.')
            text=(self.output/receipt['text_path']).read_text()
            if hashlib.sha256(text.encode()).hexdigest()!=receipt['text_sha256']:
                raise RuntimeError('The native-verified source text changed.')
            return text,{**receipt['native_source_proof'],'local_source_receipt':str(receipt_path.relative_to(ROOT)),
                'local_source_receipt_sha256':state['receipt_sha256']}
        if state.get('status')=='in_flight':
            raise native.parallel.SourceVerificationProblem('An interrupted source verification has an uncertain outcome; hold without a fresh request.')
        if len(state['attempts'])>=2:
            raise native.parallel.SourceVerificationProblem('Initial source verification and one retry exhausted: '+state.get('error','unknown source failure'))
        attempt={'number':len(state['attempts'])+1,'status':'in_flight','started_at':native.parallel.now()}
        attempt_dir=folder/f"attempt-{attempt['number']:04d}"
        state.update(status='in_flight')
        state['attempts'].append(attempt)
        save(state_path,state)
        previous_output=native.OUTPUT
        try:
            # Every native fresh-source write receives its own namespace. It
            # can never replace bytes already referenced by another context.
            native.OUTPUT=attempt_dir
            text,proof=self.loader(row,track)
            digest=hashlib.sha256(text.encode()).hexdigest()
            generation=folder/'content'/digest
            body=generation/'body.txt'
            raw_journal.immutable_bytes(body,text.encode())
            files={str(path.relative_to(self.output)):sha(path) for path in attempt_dir.rglob('*') if path.is_file()}
            files[str(body.relative_to(self.output))]=sha(body)
            for namespace in ('source_validation','original_source_snapshot'):
                for path in (self.output/namespace).rglob('*'):
                    if path.is_file() and belongs_to_article(path,row['pmcid']):
                        files[str(path.relative_to(self.output))]=sha(path)
            originals={name:value for name,value in self.source_hashes.items() if belongs_to_article(name,row['pmcid'])}
            receipt={'schema_version':1,'identity':identity,'native_source_contract':'scripts.retry_unresolved_r3.source_for',
                'native_source_proof':proof,'text_path':str(body.relative_to(self.output)),'text_sha256':digest,
                'artifact_sha256':files,'original_source_sha256':originals}
            receipt_path=generation/'receipt.json'
            raw_journal.immutable_bytes(receipt_path,raw_journal.encoded(receipt))
            attempt.update(status='complete',completed_at=native.parallel.now())
            state.update(status='complete',receipt_path=str(receipt_path.relative_to(folder)),receipt_sha256=sha(receipt_path))
            save(state_path,state)
        except Exception as exc:
            attempt.update(status='failed',error=native.parallel.safe_error(exc))
            state.update(status='failed',error=attempt['error'])
            save(state_path,state)
            raise
        finally:
            native.OUTPUT=previous_output
        # Successful first calls and reuse take the same receipt validation.
        return self(row,track)


def run_unit(row, track, client, ledger, directory, source_loader):
    """Only conclusively failed requests can use their one remaining retry."""
    cid = row['context_id']
    unit_path = directory / 'units' / (hashlib.sha256(cid.encode()).hexdigest() + '.json')
    state = native.read(unit_path, {'context_id':cid,'track':track,'model':native.MODELS[track],
        'attempts':[], 'prior_history_preserved':True})
    if state.get('status') in {'accepted','operationally_deferred','source_deferred','interrupted_request_hold','source_or_request_changed_hold'}:
        return state
    if state.get('status') == 'request_in_flight':
        state.update(status='interrupted_request_hold', reason='An interrupted request has an uncertain outcome; no new call was made.')
        save(unit_path,state)
        return state
    if len(state['attempts'])>=2:
        state.update(status='operationally_deferred',reason='The context already used its initial request and one retry.')
        save(unit_path,state)
        return state
    # Transport requests share the durable per-article request ledger. This
    # second pass also permits one retry when HTTP succeeded but source
    # validation failed; it cannot reset an exhausted transport allowance.
    for source_attempt in range(2):
        try:
            text, proof = source_loader(row,track)
            base = native.raw_source(row)
            break
        except Exception as exc:
            state.setdefault('source_error_events',[]).append({'attempt':source_attempt+1,'error':native.parallel.safe_error(exc)})
            save(unit_path,state)
    else:
        state.update(status='source_deferred', reason=state['source_error_events'][-1]['error'])
        save(unit_path,state)
        return state
    source_sha = hashlib.sha256(text.encode()).hexdigest()
    prompt = native.parallel._r3_prompt({cid:base},text) + '\n\nOUTPUT JSON SCHEMA:\n' + json.dumps(native.parallel._r3_response_schema()['schema'],ensure_ascii=False)
    system = native.monthly.FULL_TEXT_SYSTEM
    identity = {'kind':'primary_model','stage':'full_text','model':native.MODELS[track],
        'prompt_sha256':hashlib.sha256((system+'\n'+prompt).encode()).hexdigest()}
    if ((state.get('request_identity') and state['request_identity']!=identity)
            or (state.get('source_sha256') and state['source_sha256']!=source_sha)
            or (state['attempts'] and (not state.get('request_identity') or not state.get('source_sha256')))):
        state.update(status='source_or_request_changed_hold',
            reason='The previously dispatched source/request binding changed or is missing; original binding and responses are preserved without a new model call.',
            observed_changed_source_sha256=source_sha,observed_changed_request_identity=identity)
        save(unit_path,state)
        return state
    state.update(source_sha256=source_sha, source_proof=proof, full_text_characters=len(text),
        request_identity=identity, source_result_digest=row['policy_source']['original_result_digest'])
    if ledger.count(identity) > len(state['attempts']):
        state.update(status='interrupted_request_hold',reason='A journaled request has no conclusive unit outcome; no new call was made.')
        save(unit_path,state)
        return state
    counted = bounded.counted_client(client,ledger,identity)
    while ledger.count(identity) < 2 and len(state['attempts']) < 2:
        state['status']='request_in_flight'
        save(unit_path,state)
        before=ledger.count(identity)
        attempt={'number':before+1,'started_at':native.parallel.now()}
        try:
            raw=counted.chat.completions.with_raw_response.create(model=native.MODELS[track],
                messages=[{'role':'system','content':system},{'role':'user','content':prompt}],max_completion_tokens=65536)
            response=raw.parse()
            output=native.parallel._chat_completion_text(response)
            headers=native.parallel._safe_headers(raw.headers)
            cost,cost_status=native.parallel._validated_gateway_cost(headers)
            attempt.update(received_at=native.parallel.now(),model_reported=response.model,
                usage=native.parallel._usage_dict(response),response_cost_usd=cost,cost_header_status=cost_status,
                output_sha256=hashlib.sha256(output.encode()).hexdigest())
            response_path=directory/'responses'/f"{hashlib.sha256(cid.encode()).hexdigest()}_{attempt['number']}.json"
            attempt['response_path']=str(response_path.relative_to(ROOT))
            # Retain the established recovery response envelope as well as the
            # complete HTTP capture, so native offline replay remains possible.
            response_receipt={**attempt,'context_id':cid,'pmid':row['pmid'],'model_requested':native.MODELS[track],
                'source_sha256':source_sha,'source_proof':proof,'full_text_characters':len(text),
                'input_sha256':hashlib.sha256(prompt.encode()).hexdigest()}
            raw_journal.immutable_bytes(response_path,raw_journal.encoded({'receipt':response_receipt,'output_text':output}))
            if response.model != native.MODELS[track]:
                raise ValueError('Gateway returned a different model: '+str(response.model))
            result=native.normalize_recovery_payload(native.monthly.json_from_model_text(output),{cid:base},
                pmcid=row['pmcid'],source_sha256=source_sha,full_text_characters=len(text))[0]
            result.update(third_round_status='COMPLETED',third_round_model=native.MODELS[track],
                recovery_source_result_digest=row['policy_source']['original_result_digest'],
                recovery_receipt=str(response_path.relative_to(ROOT)),recovery_source_proof=proof,
                decision_origin='bounded_r3_model_recovery_2026-09-14')
            state.update(status='accepted',result=result)
            attempt['status']='accepted'
        except Exception as exc:
            attempt.update(status='unresolved',error=native.parallel.safe_error(exc))
            state.update(status='operationally_deferred' if ledger.count(identity)>=2 else 'retry_available',reason=attempt['error'])
            if ledger.count(identity)<=before:
                state.update(status='operationally_deferred',reason='Deterministic request preparation error; no repeat: '+attempt['error'])
            if native.parallel._is_gateway_budget_exhausted(exc):
                state.update(status='operationally_deferred',infrastructure_budget_exhausted=True)
        finally:
            state['attempts'].append(attempt)
            save(unit_path,state)
        if state['status'] in {'accepted','operationally_deferred'}:
            break
    return state


def run(execute=False):
    report=verify_eligibility()
    if not execute:
        return {'status':'read_only_preflight','eligible':{t:v['eligible_pending_contexts'] for t,v in report['tracks'].items()},'model_calls':0,'source_requests':0}
    OUTPUT.mkdir(parents=True,exist_ok=True)
    with (OUTPUT/'.recovery.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        source_hashes=native.read(OUTPUT/'original_source_sha256.json')
        isolated_source_loader(OUTPUT,source_hashes)
        native.OUTPUT=OUTPUT
        set_stage=bounded.install(native.monthly,native.parallel,OUTPUT)
        set_stage('pending_cancer_recovery')
        ledger=bounded.RetryLedger(OUTPUT/'local_request_attempts_2026-09-14.json')
        sources=VerifiedSourceStore(OUTPUT,source_hashes,native.source_for)
        client=native.parallel._configure_client().with_options(max_retries=0,timeout=600)
        results={}
        for track, details in report['tracks'].items():
            effective={r['context_id']:r for r in native.read(PREPARED/'source_snapshot/data/poolability_policy/2026-09-05'/f'{track}_effective_results.json')['results']}
            states=[]
            for item in details['contexts']:
                if not item['eligible_after_global_phase_transition']:
                    states.append({'context_id':item['context_id'],'track':track,'status':'embargo_hold','reason':item['hold_reason'],'attempts':[]})
                    continue
                row=effective[item['context_id']]
                if any(row.get(key) for key in ('manual_review','manual_adjudication','manual_review_hold')) or not row.get('effective_r3_required'):
                    raise RuntimeError('An approved pending context acquired a manual decision or no longer requires R3.')
                print(json.dumps({'track':track,'context_id':row['context_id'],'status':'starting'}),flush=True)
                state=run_unit(row,track,client,ledger,OUTPUT/track,sources)
                states.append(state)
                save(OUTPUT/'original_source_sha256.json',source_hashes)
                save(OUTPUT/track/'results.json',{'track':track,'model':native.MODELS[track],
                    'results':[s['result'] for s in states if s['status']=='accepted'],'original_model_history_unchanged':True})
                print(json.dumps({'track':track,'context_id':row['context_id'],'status':state['status']}),flush=True)
                if state.get('infrastructure_budget_exhausted'):
                    raise RuntimeError('Shared gateway budget exhausted; remaining local work stays pending.')
            results[track]={'status_counts':dict(Counter(s['status'] for s in states)),'contexts':states}
        verify_eligibility()
        for path,digest in source_hashes.items():
            if sha(path)!=digest:
                raise RuntimeError('An original source cache changed during local recovery.')
        result={'schema_version':1,'tracks':results,'full_text_astra_permitted':False,
            'original_sources_verified':len(source_hashes),'original_evidence_unchanged':True,
            'prior_eligibility_report_sha256':sha(PREPARED/'pending_eligibility.json')}
        save(OUTPUT/'completion_receipt.json',result)
        return {t:v['status_counts'] for t,v in results.items()}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute',action='store_true')
    args=parser.parse_args()
    print(json.dumps(run(args.execute),ensure_ascii=False),flush=True)
