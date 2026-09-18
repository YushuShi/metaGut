"""Opt-in local initial-plus-one retry limits, with durable dispatch journals."""
from __future__ import annotations

import ast
import functools
import hashlib
import inspect
import json
import threading
import textwrap
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit


class LocalRetryExhausted(RuntimeError):
    pass


class RetryLedger:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()

    def read(self):
        return json.loads(self.path.read_text()) if self.path.exists() else {'schema_version': 1, 'maximum_attempts': 2, 'units': {}}

    def key(self, identity):
        return hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    def count(self, identity):
        with self.lock:
            return self.read()['units'].get(self.key(identity), {}).get('attempts', 0)

    def claim(self, identity, *, inherited_identity=None):
        with self.lock:
            packet = self.read()
            key = self.key(identity)
            inherited = packet['units'].get(self.key(inherited_identity), {}).get('attempts', 0) if inherited_identity else 0
            record = packet['units'].setdefault(key, {'identity': identity, 'attempts': inherited,
                **({'inherited_attempts': inherited, 'inherited_unit_key': self.key(inherited_identity)} if inherited else {})})
            if record['attempts'] >= 2:
                raise LocalRetryExhausted('Initial request and one retry exhausted; retain this operational hold: ' + key)
            record['attempts'] += 1
            # A crash after this write is conservatively an attempted/unknown request.
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix('.tmp')
            with temporary.open('w') as stream:
                json.dump(packet, stream, sort_keys=True)
                stream.flush()
                import os
                os.fsync(stream.fileno())
            temporary.replace(self.path)
            return record['attempts']


def http_identity(url, phase, headers=None, purpose='ordinary'):
    parsed = urlsplit(str(url))
    safe_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, '', ''))
    public = {str(key).lower(): value for key, value in (headers or {}).items()}
    return {'kind': 'source_http_get', 'phase': phase, 'url': safe_url, 'method': 'GET',
        'accept': str(public.get('accept', '')), 'cookie_present': bool(public.get('cookie')),
        'verification_purpose': purpose}


def legacy_http_identity(identity):
    return {key: identity[key] for key in ('kind', 'phase', 'url')}


def repair_limited(function, limit):
    """Copy only the native repair-loop count; prompts and validators are intact."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    for node in ast.walk(tree):
        if (isinstance(node, ast.For) and isinstance(node.target, ast.Name) and node.target.id == '_repair'
                and isinstance(node.iter, ast.Call) and isinstance(node.iter.func, ast.Name) and node.iter.func.id == 'range'):
            node.iter.args = [ast.Constant(limit)]
    namespace = dict(function.__globals__)
    exec(compile(ast.fix_missing_locations(tree), inspect.getfile(function), 'exec'), namespace)
    return namespace[function.__name__]


def source_limited(function, limit, namespace):
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    for node in ast.walk(tree):
        if (isinstance(node, ast.For) and isinstance(node.target, ast.Name) and node.target.id == 'attempt'
                and isinstance(node.iter, ast.Call) and isinstance(node.iter.func, ast.Name)
                and node.iter.func.id == 'range' and len(node.iter.args) == 1
                and isinstance(node.iter.args[0], ast.Constant) and node.iter.args[0].value in (4, 5)):
            node.iter.args[0] = ast.Constant(limit)
    namespace = dict(namespace)
    exec(compile(ast.fix_missing_locations(tree), inspect.getfile(function), 'exec'), namespace)
    return namespace[function.__name__]


def counted_client(client, ledger, identity):
    client = client.with_options(max_retries=0)
    def wrap(create):
        def request(*args, **kwargs):
            attempt = ledger.claim(identity)
            from scripts import primary_response_journal as raw_journal
            path = raw_journal.begin(ledger, identity, attempt, kwargs)
            try:
                response = create(*args, **kwargs)
                raw_journal.finish(path, response)
                return response
            except Exception as exc:
                raw_journal.failed(path, exc)
                raise
        return request
    completions = client.chat.completions
    chat = SimpleNamespace(create=wrap(completions.create))
    raw = getattr(completions, 'with_raw_response', None)
    if raw is not None:
        chat.with_raw_response = SimpleNamespace(create=wrap(raw.create))
    responses = getattr(client, 'responses', None)
    return SimpleNamespace(chat=SimpleNamespace(completions=chat),
        responses=SimpleNamespace(create=wrap(responses.create)) if responses is not None else None)


def install(engine, comparison, run):
    """Apply to one local process before workers start; no repository defaults change."""
    run = Path(run)
    ledger = RetryLedger(run / 'local_request_attempts_2026-09-14.json')
    phase = {'name': 'initializing'}
    source_context = threading.local()
    native_primary, native_comparison = engine.cornell_json_call, comparison._call_gateway_json
    original_pmc, original_html = engine.fetch_pmc_full_text, engine.fetch_pmc_html_full_text

    def primary(client, model, system, prompt, usage, *, exposure, stage):
        identity = {'kind': 'primary_model', 'stage': stage, 'model': model,
            'prompt_sha256': hashlib.sha256((system + '\n' + prompt).encode()).hexdigest()}
        if ledger.count(identity) >= 2:
            raise LocalRetryExhausted('Primary unit already exhausted its initial request and one retry.')
        return native_primary(counted_client(client, ledger, identity), model, system, prompt, usage,
                              exposure=exposure, stage=stage)

    def reviewer(client, **kwargs):
        identity = {'kind': 'comparison_model', 'stage': kwargs['stage'], 'model': kwargs['model'],
            'context_ids': sorted(kwargs['context_ids']), 'source_sha256': kwargs.get('source_sha256', '')}
        while True:
            before = ledger.count(identity)
            bounded = repair_limited(native_comparison, max(0, 2 - before))
            try:
                return bounded(counted_client(client, ledger, identity), **kwargs)
            except Exception as exc:
                after = ledger.count(identity)
                if comparison._is_gateway_budget_exhausted(exc) or after <= before or after >= 2:
                    raise
                # A transport failure consumed only one request; the native
                # second invocation can use its single remaining dispatch.

    engine.cornell_json_call, comparison._call_gateway_json = primary, reviewer
    deferred = engine.deferred_screening_results
    engine.deferred_screening_results = functools.partial(deferred, max_deferred_passes=0)

    # Native source helpers own the retry loop; prevent hidden BioPython retries.
    engine.Entrez.max_tries = 1
    for name in ('configure_entrez', '_entrez_search_page', '_entrez_fetch_batch',
                 'fetch_pmc_full_text', 'fetch_pmc_html_full_text'):
        function = getattr(engine, name)
        tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
        for node in ast.walk(tree):
            if (isinstance(node, ast.For) and isinstance(node.target, ast.Name) and node.target.id == 'attempt'
                    and isinstance(node.iter, ast.Call) and isinstance(node.iter.func, ast.Name)
                    and node.iter.func.id == 'range' and len(node.iter.args) == 1
                    and isinstance(node.iter.args[0], ast.Constant) and node.iter.args[0].value in (4, 5)):
                node.iter.args[0] = ast.Constant(2)
        exec(compile(ast.fix_missing_locations(tree), inspect.getfile(function), 'exec'), engine.__dict__)

    for name in ('esearch', 'efetch', 'elink'):
        native = getattr(engine.Entrez, name)
        def source_request(*args, _native=native, _name=name, **kwargs):
            identity = {'kind': 'ncbi', 'phase': phase['name'], 'method': _name,
                'positional': [str(value) for value in args],
                'parameters': {key: str(value) for key, value in kwargs.items()
                    if key in {'db', 'dbfrom', 'id', 'term', 'retmode', 'rettype', 'retstart', 'retmax', 'linkname'}}}
            ledger.claim(identity)
            return _native(*args, **kwargs)
        setattr(engine.Entrez, name, source_request)
    native_get = engine.httpx.get
    def source_get(url, *args, **kwargs):
        identity = http_identity(url, phase['name'], kwargs.get('headers'), getattr(source_context, 'purpose', 'ordinary'))
        ledger.claim(identity, inherited_identity=legacy_http_identity(identity))
        return native_get(url, *args, **kwargs)
    engine.httpx.get = source_get
    native_verified_source = comparison._verified_pmc_text_unlocked
    native_pdf_download = comparison._download_official_pmc_pdf_once
    def verified_source(*args, **kwargs):
        prior = (getattr(source_context, 'pdf_pass', 0), getattr(source_context, 'purpose', 'ordinary'))
        source_context.pdf_pass, source_context.purpose = 0, 'ordinary'
        try:
            return native_verified_source(*args, **kwargs)
        finally:
            source_context.pdf_pass, source_context.purpose = prior
    def pdf_download(*args, **kwargs):
        source_context.pdf_pass = getattr(source_context, 'pdf_pass', 0) + 1
        if source_context.pdf_pass > 2:
            raise LocalRetryExhausted('The native source contract requires exactly two independent PDF verification passes.')
        previous = getattr(source_context, 'purpose', 'ordinary')
        source_context.purpose = 'pdf_independent_' + str(source_context.pdf_pass)
        try:
            return native_pdf_download(*args, **kwargs)
        finally:
            source_context.purpose = previous
    comparison._verified_pmc_text_unlocked = verified_source
    comparison._download_official_pmc_pdf_once = pdf_download
    def pmc_fetch(pmcid):
        identity = {'kind': 'ncbi', 'phase': phase['name'], 'method': 'efetch', 'positional': [],
            'parameters': {'db': 'pmc', 'id': str(pmcid), 'retmode': 'xml'}}
        remaining = 2 - ledger.count(identity)
        if remaining <= 0:
            raise engine.PmcSourceFetchError('PMC request retry already exhausted; no new request sent.', 0)
        return source_limited(original_pmc, remaining, engine.__dict__)(pmcid)
    def html_fetch(pmcid):
        identity = http_identity('https://pmc.ncbi.nlm.nih.gov/articles/' + str(pmcid).upper() + '/', phase['name'],
            {'Accept': 'text/html,application/xhtml+xml'})
        remaining = 2 - max(ledger.count(identity), ledger.count(legacy_http_identity(identity)))
        if remaining <= 0:
            raise engine.PmcSourceFetchError('PMC HTML retry already exhausted; no new request sent.', 0)
        return source_limited(original_html, remaining, engine.__dict__)(pmcid)
    engine.fetch_pmc_full_text, engine.fetch_pmc_html_full_text = pmc_fetch, html_fetch

    from scripts import nonmalignant_reconciliation as reconciliation
    cached_operation = reconciliation._cached_operation
    def bounded_operation(folder, request, operation, validator, retry_failed):
        receipt_dir = folder / reconciliation.digest(request)
        while True:
            attempts = sorted(receipt_dir.glob('attempt-*.json'))
            if attempts and json.loads(attempts[-1].read_text()).get('status') != 'complete' and len(attempts) >= 2:
                raise reconciliation.OperationalError('Initial request and one retry exhausted; operational hold retained.')
            try:
                return cached_operation(folder, request, operation, validator, bool(attempts))
            except reconciliation.OperationalError:
                updated = sorted(receipt_dir.glob('attempt-*.json'))
                if len(updated) <= len(attempts) or len(updated) >= 2:
                    raise
    reconciliation._cached_operation = bounded_operation
    def set_stage(stage):
        phase['name'] = stage
    return set_stage
