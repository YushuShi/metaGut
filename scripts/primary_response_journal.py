"""Retain primary full-text requests and raw HTTP responses before SDK parsing."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def sha(value):
    return hashlib.sha256(value).hexdigest()


def immutable_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != data:
            raise RuntimeError('Primary request journal collision: ' + path.name)
        return
    temporary = path.with_suffix(path.suffix + '.tmp')
    with temporary.open('wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def begin(ledger, identity, attempt, kwargs):
    """Store the exact model request; SDK authentication is not in these kwargs."""
    if identity.get('kind') != 'primary_model' or identity.get('stage') != 'full_text':
        return None
    messages = kwargs.get('messages')
    if (not isinstance(messages, list) or len(messages) != 2 or
            [row.get('role') for row in messages] != ['system', 'user'] or
            sha((messages[0]['content'] + '\n' + messages[1]['content']).encode()) != identity['prompt_sha256'] or
            kwargs.get('model') != identity.get('model')):
        raise RuntimeError('Primary raw-response capture cannot bind the exact native request.')
    if set(kwargs) - {'model', 'messages', 'max_completion_tokens'}:
        raise RuntimeError('Unexpected primary request field; refusing to journal possible transport credentials.')
    path = ledger.path.parent / 'local_primary_response_receipts' / ledger.key(identity) / f'attempt-{attempt:04d}'
    request = {'schema_version': 1, 'identity': identity, 'attempt': attempt,
               'request': kwargs, 'request_sha256': sha(encoded(kwargs))}
    immutable_bytes(path.with_suffix('.request.json'), encoded(request))
    return path


def finish(path, response):
    if path is None:
        return
    http = getattr(response, 'http_response', None)
    content = getattr(http, 'content', None)
    if not isinstance(content, bytes):
        raise RuntimeError('Primary raw HTTP response bytes are unavailable before parsing; response held.')
    raw_path = path.with_suffix('.response.json')
    immutable_bytes(raw_path, content)
    headers = getattr(http, 'headers', {})
    allowed = {'x-request-id', 'request-id', 'x-litellm-response-cost', 'x-litellm-call-id', 'date', 'content-type'}
    safe_headers = {str(k).lower(): str(v) for k, v in headers.items() if str(k).lower() in allowed}
    receipt = {'schema_version': 1, 'status': 'raw_response_durably_saved_before_parsing',
        'saved_at': datetime.now(timezone.utc).isoformat(), 'response_file': raw_path.name,
        'response_sha256': sha(content), 'response_bytes': len(content),
        'request_sha256': sha(path.with_suffix('.request.json').read_bytes()),
        'http_status': getattr(http, 'status_code', None), 'safe_gateway_headers': safe_headers}
    immutable_bytes(path.with_suffix('.receipt.json'), encoded(receipt))


def failed(path, exc):
    if path is None or path.with_suffix('.receipt.json').exists():
        return
    immutable_bytes(path.with_suffix('.error.json'), encoded({'schema_version': 1,
        'status': 'request_attempted_without_a_durable_response_receipt',
        'error_type': type(exc).__name__, 'scientific_decision': None,
        'request_sha256': sha(path.with_suffix('.request.json').read_bytes())}))
