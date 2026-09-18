import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from scripts import local_retry_policy as policy
from scripts import primary_response_journal as journal


class CaptureTests(unittest.TestCase):
    def test_invalid_model_json_is_saved_before_parse_with_exact_request(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = policy.RetryLedger(Path(directory) / 'attempts.json')
            request = {'model': 'gpt-5.6-luna', 'messages': [
                {'role': 'system', 'content': 'native system'}, {'role': 'user', 'content': 'source-bound native prompt'}],
                'max_completion_tokens': 8192}
            identity = {'kind': 'primary_model', 'stage': 'full_text', 'model': request['model'],
                'prompt_sha256': journal.sha(b'native system\nsource-bound native prompt')}
            raw = b'{"choices":[{"message":{"content":"{invalid JSON"}}]}'
            class Response:
                http_response = SimpleNamespace(content=raw, status_code=200, headers={
                    'X-LiteLLM-Response-Cost': '0.01', 'Set-Cookie': 'SECRET', 'Authorization': 'SECRET'})
                def parse(self):
                    self_outer.assertTrue(list(Path(directory).rglob('*.receipt.json')))
                    return json.loads(self.http_response.content)
            self_outer = self
            calls = []
            def create(**kwargs):
                calls.append(kwargs)
                return Response()
            completions = SimpleNamespace(create=create, with_raw_response=SimpleNamespace(create=create))
            client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
            client.with_options = lambda **kwargs: client
            wrapped = policy.counted_client(client, ledger, identity)
            result = wrapped.chat.completions.with_raw_response.create(**request)
            result.parse()
            self.assertEqual(len(calls), 1)
            saved = next(Path(directory).rglob('*.response.json'))
            self.assertEqual(saved.read_bytes(), raw)
            saved_request = json.loads(next(Path(directory).rglob('*.request.json')).read_text())
            self.assertEqual(saved_request['request'], request)
            self.assertNotIn('SECRET', next(Path(directory).rglob('*.receipt.json')).read_text())
            wrapped.chat.completions.with_raw_response.create(**request)
            with self.assertRaises(policy.LocalRetryExhausted):
                wrapped.chat.completions.with_raw_response.create(**request)
            self.assertEqual(len(calls), 2)

    def test_transport_failure_keeps_bound_request_and_does_not_invent_response(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = policy.RetryLedger(Path(directory) / 'attempts.json')
            request = {'model': 'gpt-5.6-luna', 'messages': [
                {'role': 'system', 'content': 's'}, {'role': 'user', 'content': 'p'}], 'max_completion_tokens': 8192}
            identity = {'kind': 'primary_model', 'stage': 'full_text', 'model': request['model'],
                'prompt_sha256': journal.sha(b's\np')}
            path = journal.begin(ledger, identity, ledger.claim(identity), request)
            journal.failed(path, TimeoutError('not retained sensitive transport text'))
            self.assertTrue(path.with_suffix('.request.json').exists())
            self.assertFalse(path.with_suffix('.response.json').exists())
            self.assertEqual(ledger.count(identity), 1)


if __name__ == '__main__':
    unittest.main()
