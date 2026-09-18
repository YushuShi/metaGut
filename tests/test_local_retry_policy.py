from types import SimpleNamespace
import json
import pytest

from scripts import local_retry_policy as policy
from scripts import monthly_evidence_update as engine
from scripts import run_claude_gemini_parallel_review as comparison


def reviewer_fixture(client, **kwargs):
    for _repair in range(2):
        result = client.chat.completions.create()
        if result == 'invalid schema':
            continue
        return result
    raise RuntimeError('invalid model response')


def test_retry_ledger_preserves_cap_across_process_instances(tmp_path):
    path = tmp_path / 'attempts.json'
    identity = {'kind': 'fixture', 'context_id': '1|Tomato|Acute pancreatitis'}
    policy.RetryLedger(path).claim(identity)
    policy.RetryLedger(path).claim(identity)
    with pytest.raises(policy.LocalRetryExhausted):
        policy.RetryLedger(path).claim(identity)
    assert policy.RetryLedger(path).count(identity) == 2


def test_shared_model_and_source_caps_with_hidden_retries_disabled(tmp_path, monkeypatch):
    model_calls, source_calls, options = [], [], []
    def create():
        model_calls.append(1)
        if len(model_calls) == 1:
            raise TimeoutError('transient fixture timeout')
        return 'invalid schema'
    class Client:
        chat = SimpleNamespace(completions=SimpleNamespace(create=create))
        def with_options(self, **kwargs):
            options.append(kwargs)
            return self
    def fetch(**kwargs):
        source_calls.append(1)
        raise RuntimeError('HTTP 503 fixture source failure')
    monkeypatch.setattr(comparison, '_call_gateway_json', reviewer_fixture)
    monkeypatch.setattr(engine.Entrez, 'efetch', fetch)
    monkeypatch.setattr(engine.Entrez, 'api_key', None)
    monkeypatch.setattr(engine.NCBI_RATE_LIMITER, 'wait', lambda: None)
    monkeypatch.setattr(engine.time, 'sleep', lambda _: None)
    # The production runner is one process; tests restore all opt-in hooks.
    for name in ('cornell_json_call', 'deferred_screening_results', 'configure_entrez',
                 '_entrez_search_page', '_entrez_fetch_batch', 'fetch_pmc_full_text', 'fetch_pmc_html_full_text'):
        monkeypatch.setattr(engine, name, getattr(engine, name))
    for name in ('max_tries', 'esearch', 'efetch', 'elink'):
        monkeypatch.setattr(engine.Entrez, name, getattr(engine.Entrez, name))
    monkeypatch.setattr(engine.httpx, 'get', engine.httpx.get)
    for name in ('_verified_pmc_text_unlocked', '_download_official_pmc_pdf_once'):
        monkeypatch.setattr(comparison, name, getattr(comparison, name))
    from scripts import nonmalignant_reconciliation as reconciliation
    monkeypatch.setattr(reconciliation, '_cached_operation', reconciliation._cached_operation)
    set_stage = policy.install(engine, comparison, tmp_path)
    set_stage('validation-r2')
    arguments = dict(stage='claude_r2', model='claude-opus-5', context_ids=['1|Tomato|Acute pancreatitis'])
    with pytest.raises(RuntimeError):
        comparison._call_gateway_json(Client(), **arguments)
    assert len(model_calls) == 2  # one transport failure + one invalid response, not four requests
    with pytest.raises(RuntimeError):
        comparison._call_gateway_json(Client(), **arguments)
    assert len(model_calls) == 2
    assert options and all(item == {'max_retries': 0} for item in options)
    set_stage('r3')
    with pytest.raises(engine.PmcSourceFetchError):
        engine.fetch_pmc_full_text('PMC123')
    assert len(source_calls) == 2
    with pytest.raises(engine.PmcSourceFetchError):
        engine.fetch_pmc_full_text('PMC123')
    assert len(source_calls) == 2
    assert engine.Entrez.max_tries == 1
    packet = json.loads((tmp_path / 'local_request_attempts_2026-09-14.json').read_text())
    assert all(unit['attempts'] == 2 for unit in packet['units'].values())


def test_pdf_verification_identities_preserve_both_copies_and_prior_attempts(tmp_path):
    ledger = policy.RetryLedger(tmp_path / 'requests.json')
    url = 'https://pmc.ncbi.nlm.nih.gov/articles/PMC123/bin/article.pdf'
    identities = []
    for purpose in ('pdf_independent_1', 'pdf_independent_2'):
        for cookie in ('', 'NEVER-PERSIST-THIS-COOKIE'):
            identity = policy.http_identity(url, 'validation-r3',
                {'Accept': 'application/pdf', 'Cookie': cookie, 'Authorization': 'NEVER-PERSIST-THIS-KEY'}, purpose)
            ledger.claim(identity, inherited_identity=policy.legacy_http_identity(identity))
            ledger.claim(identity, inherited_identity=policy.legacy_http_identity(identity))
            identities.append(identity)
    assert len({ledger.key(identity) for identity in identities}) == 4
    for identity in identities:
        with pytest.raises(policy.LocalRetryExhausted):
            ledger.claim(identity, inherited_identity=policy.legacy_http_identity(identity))
    saved = ledger.path.read_text()
    assert 'NEVER-PERSIST' not in saved
    # A legacy URL-only attempt conservatively consumes each refined allowance.
    old_url = url.replace('PMC123', 'PMC456')
    old = {'kind': 'source_http_get', 'phase': 'validation-r3', 'url': old_url}
    ledger.claim(old)
    new = policy.http_identity(old_url, 'validation-r3', {'Accept': 'application/pdf'}, 'pdf_independent_1')
    ledger.claim(new, inherited_identity=old)
    assert ledger.count(new) == 2
    with pytest.raises(policy.LocalRetryExhausted):
        ledger.claim(new, inherited_identity=old)


def test_native_pdf_sequence_uses_two_proved_copies_without_extra_retries(tmp_path, monkeypatch):
    calls = []
    url = 'https://pmc.ncbi.nlm.nih.gov/articles/PMC789/bin/article.pdf'
    def get(url, **kwargs):
        calls.append(bool(kwargs['headers'].get('Cookie')))
        return b'fixture'
    def download(url):
        engine.httpx.get(url, headers={'Accept': 'application/pdf'})
        engine.httpx.get(url, headers={'Accept': 'application/pdf', 'Cookie': 'not-recorded'})
        return b'identical-verified-pdf'
    def source():
        first = comparison._download_official_pmc_pdf_once(url)
        second = comparison._download_official_pmc_pdf_once(url)
        assert first == second  # Existing native verification contract remains.
        return first
    monkeypatch.setattr(engine.httpx, 'get', get)
    monkeypatch.setattr(comparison, '_verified_pmc_text_unlocked', source)
    monkeypatch.setattr(comparison, '_download_official_pmc_pdf_once', download)
    monkeypatch.setattr(comparison, '_call_gateway_json', comparison._call_gateway_json)
    for name in ('cornell_json_call', 'deferred_screening_results', 'configure_entrez',
                 '_entrez_search_page', '_entrez_fetch_batch', 'fetch_pmc_full_text', 'fetch_pmc_html_full_text'):
        monkeypatch.setattr(engine, name, getattr(engine, name))
    for name in ('max_tries', 'esearch', 'efetch', 'elink'):
        monkeypatch.setattr(engine.Entrez, name, getattr(engine.Entrez, name))
    from scripts import nonmalignant_reconciliation as reconciliation
    monkeypatch.setattr(reconciliation, '_cached_operation', reconciliation._cached_operation)
    set_stage = policy.install(engine, comparison, tmp_path)
    set_stage('validation-r3')
    assert comparison._verified_pmc_text_unlocked() == b'identical-verified-pdf'
    assert calls == [False, True, False, True]
    assert comparison._verified_pmc_text_unlocked() == b'identical-verified-pdf'
    assert len(calls) == 8
    with pytest.raises(policy.LocalRetryExhausted):
        comparison._verified_pmc_text_unlocked()
    assert len(calls) == 8
    ledger = policy.RetryLedger(tmp_path / 'local_request_attempts_2026-09-14.json').read()
    assert len(ledger['units']) == 4
    assert all(unit['attempts'] == 2 for unit in ledger['units'].values())
