import json
from pathlib import Path
from types import SimpleNamespace

from scripts import run_pending_cancer_recovery as runner


def fixture(monkeypatch, tmp_path, errors):
    monkeypatch.setattr(runner,'ROOT',tmp_path)
    monkeypatch.setattr(runner.native,'raw_source',lambda row:{'context_id':row['context_id']})
    monkeypatch.setattr(runner.native.parallel,'_r3_prompt',lambda expected,text:'Exact saved instructions '+text)
    monkeypatch.setattr(runner.native.parallel,'_r3_response_schema',lambda:{'schema':{'type':'object'}})
    monkeypatch.setattr(runner.native.parallel,'_chat_completion_text',lambda response:'{"results":[]}')
    monkeypatch.setattr(runner.native.parallel,'_usage_dict',lambda response:{'input_tokens':1,'output_tokens':1})
    monkeypatch.setattr(runner.native.parallel,'_is_gateway_budget_exhausted',lambda exc:False)
    calls=[]
    def create(**kwargs):
        calls.append(kwargs)
        body=json.dumps({'model':'gpt-5.6-luna','choices':[]}).encode()
        http=SimpleNamespace(content=body,headers={'x-litellm-response-cost':'0.01'},status_code=200)
        return SimpleNamespace(http_response=http,headers=http.headers,parse=lambda:SimpleNamespace(model='gpt-5.6-luna'))
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=create,with_raw_response=SimpleNamespace(create=create))))
    client.with_options=lambda **kwargs:client
    def normalize(*args,**kwargs):
        if errors:
            raise ValueError('Invalid saved-schema result')
        return [{'context_id':'1|Exposure|Cancer','final_status':'EXCLUDE'}]
    monkeypatch.setattr(runner.native,'normalize_recovery_payload',normalize)
    row={'context_id':'1|Exposure|Cancer','pmid':'1','pmcid':'PMC1',
        'policy_source':{'original_result_digest':'original'}}
    ledger=runner.bounded.RetryLedger(tmp_path/'journal.json')
    return row,ledger,client,calls


def test_invalid_responses_saved_before_parse_and_total_two_across_restart(monkeypatch,tmp_path):
    row,ledger,client,calls=fixture(monkeypatch,tmp_path,True)
    directory=tmp_path/'track'
    result=runner.run_unit(row,'chatgpt',client,ledger,directory,lambda *_:('Verified source',{'verified':True}))
    assert result['status']=='operationally_deferred' and len(calls)==2
    assert len(list(tmp_path.glob('local_primary_response_receipts/*/*.response.json')))==2
    repeated=runner.run_unit(row,'chatgpt',client,ledger,directory,lambda *_:('Verified source',{'verified':True}))
    assert repeated==result and len(calls)==2


def test_accepted_result_reused_unchanged_without_call(monkeypatch,tmp_path):
    row,ledger,client,calls=fixture(monkeypatch,tmp_path,False)
    result=runner.run_unit(row,'chatgpt',client,ledger,tmp_path/'track',lambda *_:('Verified source',{'verified':True}))
    assert result['status']=='accepted' and len(calls)==1
    assert result['result']['recovery_source_result_digest']=='original'
    envelope=json.loads((tmp_path/result['result']['recovery_receipt']).read_text())
    assert envelope['output_text']=='{"results":[]}'
    assert envelope['receipt']['context_id']==row['context_id']
    assert envelope['receipt']['input_sha256'] and envelope['receipt']['source_sha256']
    assert runner.run_unit(row,'chatgpt',client,ledger,tmp_path/'track',lambda *_:None)==result
    assert len(calls)==1


def test_interrupted_unknown_request_is_held_not_rebilled(monkeypatch,tmp_path):
    row,ledger,client,calls=fixture(monkeypatch,tmp_path,False)
    directory=tmp_path/'track'
    import hashlib
    path=directory/'units'/(hashlib.sha256(row['context_id'].encode()).hexdigest()+'.json')
    runner.save(path,{'context_id':row['context_id'],'status':'request_in_flight','attempts':[]})
    result=runner.run_unit(row,'chatgpt',client,ledger,directory,lambda *_:None)
    assert result['status']=='interrupted_request_hold' and calls==[]


def test_source_cache_migration_only_changes_private_copy(monkeypatch,tmp_path):
    monkeypatch.setattr(runner,'ROOT',tmp_path)
    original=tmp_path/'data/full_text'
    original.mkdir(parents=True)
    (original/'PMC1.receipt.json').write_text('{"original":true}')
    before=(original/'PMC1.receipt.json').read_bytes()
    def loader(directory,requirements,*args,**kwargs):
        (directory/'PMC1.receipt.json').write_text('{"derived_verified":true}')
        return {'verified':True}
    monkeypatch.setattr(runner.native.monthly,'full_text_source_manifest',loader)
    hashes={}
    out=tmp_path/'output'
    runner.isolated_source_loader(out,hashes)
    for _ in range(2):
        assert runner.native.monthly.full_text_source_manifest(original,{'PMC1':'1'})=={'verified':True}
    assert (original/'PMC1.receipt.json').read_bytes()==before
    assert (out/'original_source_snapshot/data/full_text/PMC1.receipt.json').read_bytes()==before


def test_source_validation_gets_one_retry_then_moves_on(monkeypatch,tmp_path):
    row,ledger,client,calls=fixture(monkeypatch,tmp_path,False)
    sources=[]
    def unavailable(*args):
        sources.append(args)
        raise ValueError('Official source is incomplete')
    result=runner.run_unit(row,'chatgpt',client,ledger,tmp_path/'track',unavailable)
    assert result['status']=='source_deferred' and len(sources)==2 and calls==[]
    assert len(result['source_error_events'])==2
    runner.run_unit(row,'chatgpt',client,ledger,tmp_path/'track',unavailable)
    assert len(sources)==2


def test_changed_source_on_retry_keeps_old_binding_and_does_not_reset_budget(monkeypatch,tmp_path):
    row,ledger,client,calls=fixture(monkeypatch,tmp_path,False)
    import hashlib
    old_identity={'kind':'primary_model','stage':'full_text','model':'gpt-5.6-luna','prompt_sha256':'old-prompt'}
    ledger.claim(old_identity)
    directory=tmp_path/'track'
    path=directory/'units'/(hashlib.sha256(row['context_id'].encode()).hexdigest()+'.json')
    runner.save(path,{'context_id':row['context_id'],'status':'retry_available','attempts':[{'number':1,'status':'unresolved'}],
        'request_identity':old_identity,'source_sha256':'old-source','source_proof':{'original':True}})
    original_raw=tmp_path/'original-response.json';original_raw.write_text('{"old_response":true}')
    before=original_raw.read_bytes()
    result=runner.run_unit(row,'chatgpt',client,ledger,directory,lambda *_:('Changed verified source',{'new':True}))
    assert result['status']=='source_or_request_changed_hold' and calls==[]
    assert result['request_identity']==old_identity and result['source_sha256']=='old-source'
    assert result['source_proof']=={'original':True} and len(result['attempts'])==1
    assert ledger.count(old_identity)==1 and len(ledger.read()['units'])==1
    assert original_raw.read_bytes()==before


def test_context_cap_holds_even_when_prompt_ledger_has_no_entries(monkeypatch,tmp_path):
    row,ledger,client,calls=fixture(monkeypatch,tmp_path,False)
    import hashlib
    directory=tmp_path/'track'
    path=directory/'units'/(hashlib.sha256(row['context_id'].encode()).hexdigest()+'.json')
    runner.save(path,{'context_id':row['context_id'],'status':'retry_available','attempts':[{'number':1},{'number':2}]})
    result=runner.run_unit(row,'chatgpt',client,ledger,directory,lambda *_:('Source',{}))
    assert result['status']=='operationally_deferred' and calls==[] and ledger.read()['units']=={}


def test_new_verified_source_reused_for_shared_article_without_overwrite(monkeypatch,tmp_path):
    monkeypatch.setattr(runner,'ROOT',tmp_path)
    calls=[]
    def loader(row,track):
        calls.append(row['context_id'])
        raw=runner.native.OUTPUT/'verified_sources'/row['pmcid']/'article.xml'
        raw.parent.mkdir(parents=True)
        raw.write_text('<article>Native-verified official source</article>')
        return 'Verified full article',{'pmcid':row['pmcid'],'pmid':row['pmid'],'source_format':'jats_xml','well_formed_jats':True}
    out=tmp_path/'output'
    store=runner.VerifiedSourceStore(out,{},loader)
    first={'context_id':'1|A|Cancer','pmid':'1','pmcid':'PMC1'}
    second={**first,'context_id':'1|B|Cancer'}
    text,proof=store(first,'claude_gemini')
    files={p:p.read_bytes() for p in out.rglob('*') if p.is_file()}
    assert store(second,'claude_gemini')==(text,proof) and len(calls)==1
    assert all(p.read_bytes()==raw for p,raw in files.items())
    # A process restart still validates and reuses the same immutable receipt.
    assert runner.VerifiedSourceStore(out,{},loader)(second,'claude_gemini')==(text,proof)
    assert len(calls)==1
    raw=next(out.rglob('article.xml'));raw.write_text('changed')
    import pytest
    with pytest.raises(RuntimeError,match='artifact changed'):
        store(second,'claude_gemini')
    assert len(calls)==1


def test_shared_article_source_failure_allowance_does_not_reset(monkeypatch,tmp_path):
    monkeypatch.setattr(runner,'ROOT',tmp_path)
    calls=[]
    def unavailable(row,track):
        calls.append(row['context_id'])
        raise ValueError('Native source verification failed')
    store=runner.VerifiedSourceStore(tmp_path/'output',{},unavailable)
    row={'context_id':'1|A|Cancer','pmid':'1','pmcid':'PMC1'}
    import pytest
    for _ in range(2):
        with pytest.raises(ValueError):store(row,'claude_gemini')
    with pytest.raises(runner.native.parallel.SourceVerificationProblem,match='one retry exhausted'):
        store({**row,'context_id':'1|B|Cancer'},'claude_gemini')
    assert len(calls)==2


import pytest


@pytest.mark.parametrize('namespace', ['original', 'source_validation', 'original_source_snapshot'])
@pytest.mark.parametrize('filename', ['article.xml', 'body.txt', 'receipt.json'])
def test_nested_comparison_source_tampering_blocks_reuse(monkeypatch,tmp_path,namespace,filename):
    monkeypatch.setattr(runner,'ROOT',tmp_path)
    original=tmp_path/'data/comparison'
    article=original/'verified_pmc_sources/PMC1'
    article.mkdir(parents=True)
    contents={'article.xml':'<article>Verified source</article>', 'body.txt':'Verified full article',
        'receipt.json':'{"pmcid":"PMC1","pmid":"1","source_format":"jats_xml"}'}
    for name,text in contents.items(): (article/name).write_text(text)
    unrelated=original/'verified_pmc_sources/PMC10/receipt.json'
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text('{"pmcid":"PMC10"}')
    originals={p:p.read_bytes() for p in article.iterdir()}
    calls=[]
    def native_cache(directory,pmcid,pmid):
        calls.append((directory,pmcid,pmid))
        folder=directory/'verified_pmc_sources'/pmcid
        return (folder/'body.txt').read_text(),json.loads((folder/'receipt.json').read_text())
    monkeypatch.setattr(runner.native.parallel,'_load_cached_verified_source',native_cache)
    output=tmp_path/'output'
    hashes={str(unrelated):runner.sha(unrelated)}
    runner.isolated_source_loader(output,hashes)
    def loader(row,track):
        return runner.native.parallel._load_cached_verified_source(original,row['pmcid'],row['pmid'])
    store=runner.VerifiedSourceStore(output,hashes,loader)
    row={'context_id':'1|A|Cancer','pmid':'1','pmcid':'PMC1'}
    text,proof=store(row,'claude_gemini')
    receipt=json.loads((tmp_path/proof['local_source_receipt']).read_text())
    for name in contents:
        assert str(article/name) in receipt['original_source_sha256']
        for where in ('source_validation','original_source_snapshot'):
            assert str(Path(where)/'data/comparison/verified_pmc_sources/PMC1'/name) in receipt['artifact_sha256']
    assert str(unrelated) not in receipt['original_source_sha256']
    assert len(calls)==1
    target=(article if namespace=='original' else output/namespace/'data/comparison/verified_pmc_sources/PMC1')/filename
    target.write_text('tampered nested source artifact')
    restarted=runner.VerifiedSourceStore(output,hashes,loader)
    with pytest.raises(RuntimeError,match='source artifact changed'):
        restarted({**row,'context_id':'1|B|Cancer'},'claude_gemini')
    assert len(calls)==1
    if namespace!='original':
        assert all(path.read_bytes()==raw for path,raw in originals.items())
