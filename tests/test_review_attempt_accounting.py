from pathlib import Path
import unittest
from scripts.local_retry_policy import RetryLedger
from scripts.review_attempt_accounting import index_attempts, primary_error_events

class AttemptTests(unittest.TestCase):
    def test_two_dispatches_are_distinct_from_one_native_error_event(self):
        identity = {'kind': 'primary_model', 'stage': 'full_text', 'model': 'gpt-5.6-luna', 'prompt_sha256': 'request'}
        key = RetryLedger(Path('/unused')).key(identity)
        ledger = {'units': {key: {'identity': identity, 'attempts': 2}}}
        row = index_attempts(ledger, {'one': (key, identity)}, pre_capture=ledger)['one']
        self.assertEqual(row['primary_r3_dispatch_attempts'], 2)
        self.assertEqual(row['primary_r3_pre_capture_dispatch_attempts'], 2)
        self.assertEqual(row['primary_r3_raw_response_receipts'], 0)
        packet = {'failures': [{'failed_context_ids': ['one'], 'error': 'schema rejected', 'deferred_pass': 0}]}
        self.assertEqual(primary_error_events([packet, packet])['one']['native_primary_error_events'], 1)

    def test_unknown_binding_is_not_reported_as_zero_calls(self):
        self.assertEqual(index_attempts({'units': {}}, {'one': ('missing', {})}), {})

if __name__ == '__main__':
    unittest.main()
