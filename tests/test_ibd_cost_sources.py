"""Read-only cost collection checks using synthetic receipt files."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import ibd_cost_sources as costs
from scripts.screening_contract import digest_json


class CostSourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name)

    def save(self, relative, value):
        path = self.run/relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2))
        return path

    @staticmethod
    def entry(ordinal=1, exposure='Fiber', gateway=.2, calculated=.1):
        return {'call': ordinal, 'model': 'gpt-6-luna', 'model_reported': 'gpt-6-luna',
                'exposure': exposure, 'input_tokens': 100, 'cached_input_tokens': 20,
                'output_tokens': 50, 'reasoning_tokens': 30,
                'gateway_reported_cost_usd': gateway, 'calculated_cost_usd': calculated,
                'effective_cost_usd': gateway if gateway is not None else calculated,
                'request_parameters': {'reasoning_effort': 'high', 'drop_params': False}}

    def native(self, relative, entries, input_digest='input-A'):
        return self.save(relative, {'model': 'gpt-6-luna', 'input_digest': input_digest,
                                   'usage': {'model': 'gpt-6-luna', 'call_ledger': entries}})

    def adoption(self, mappings):
        receipt = {'adopted_call_sources': mappings}
        receipt['receipt_digest'] = digest_json(receipt)
        self.save('r1_shard_adoption.json', receipt)

    @staticmethod
    def comparison(receipt_id='receipt-1', cost='.123', exposure='Fiber', attempt=1):
        return {'receipt_id': receipt_id, 'stage': 'claude_r2',
                'model_requested': 'claude-opus-5-5', 'model_reported': 'claude-opus-5-5',
                'exposure_weights': {exposure: 3}, 'attempt': attempt,
                'work_unit_key': 'unit-A', 'input_digest': 'input-A',
                'request_id': 'provider-' + receipt_id,
                'usage': {'input_tokens': 100, 'cached_input_tokens': 10,
                          'output_tokens': 50, 'reasoning_tokens': 30},
                'response_cost_usd': cost,
                'token_provenance': 'provider_reported_via_cornell_gateway_response_usage'}

    def test_partial_adoption_deduplicates_global_copies_but_keeps_new_and_partial_calls(self):
        a = self.run/'streaming_r1/shards/A'
        first = self.entry()
        self.native('streaming_r1/shards/A/first_screen.json', [first], 'shard-A')
        self.native('streaming_r1/shards/B/first_screen_progress.json',
                    [self.entry(exposure='Coffee'), self.entry(2, 'Coffee')], 'shard-B')
        self.native('first_screen_progress.json', [copy.deepcopy(first), self.entry(2, 'Tea')], 'global')
        self.adoption({'1': {'shard': str(a), 'source_call': 1,
                             'source_entry_digest': digest_json(first)}})
        before = {str(path): path.read_bytes() for path in self.run.rglob('*.json')}
        rows = costs.collect_primary_costs(self.run)
        self.assertEqual(len(rows), 4)
        self.assertEqual(sum(row['effective_cost_usd'] for row in rows), .8)
        fiber = next(row for row in rows if row['exposure'] == 'Fiber')
        self.assertIn('first_screen_progress.json', fiber['source_paths'])
        self.assertIn('streaming_r1/shards/A/first_screen.json', fiber['source_paths'])
        self.assertIn('r1_shard_adoption.json', fiber['source_paths'])
        self.assertEqual(before, {str(path): path.read_bytes() for path in self.run.rglob('*.json')})
        self.assertEqual(rows, costs.collect_primary_costs(self.run))

    def test_identical_native_calls_are_distinct_by_ordinal_and_longest_prefix_wins(self):
        first, second = self.entry(), self.entry(2)
        self.native('streaming_r1/shards/A/first_screen.json', [first], 'same')
        self.native('streaming_r1/shards/A/first_screen_progress.json', [first, second], 'same')
        rows = costs.collect_primary_costs(self.run)
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0]['call_id'], rows[1]['call_id'])
        self.assertEqual(sorted(len(row['source_paths']) for row in rows), [1, 2])

    def test_conflicting_final_progress_or_adoption_source_is_rejected(self):
        first = self.entry()
        self.native('first_screen.json', [first])
        changed = {**first, 'input_tokens': 101}
        self.native('first_screen_progress.json', [changed])
        with self.assertRaisesRegex(RuntimeError, 'ledgers conflict'):
            costs.collect_primary_costs(self.run)
        (self.run/'first_screen_progress.json').unlink()
        shard = self.run/'streaming_r1/shards/A'
        self.native('streaming_r1/shards/A/first_screen.json', [first], 'shard')
        self.adoption({'1': {'shard': str(shard), 'source_call': 1, 'source_entry_digest': 'changed'}})
        with self.assertRaisesRegex(RuntimeError, 'entry digest changed'):
            costs.collect_primary_costs(self.run)

    def test_receipt_before_global_adoption_packet_keeps_original_charge_visible(self):
        first = self.entry()
        shard = self.run/'streaming_r1/shards/A'
        self.native('streaming_r1/shards/A/first_screen.json', [first], 'shard')
        self.adoption({'1': {'shard': str(shard), 'source_call': 1,
                             'source_entry_digest': digest_json(first)}})
        self.assertEqual(len(costs.collect_primary_costs(self.run)), 1)

    def test_zero_estimate_and_missing_native_costs_have_distinct_provenance(self):
        self.native('first_screen_progress.json', [self.entry(gateway=0, calculated=.1),
                    self.entry(2, gateway=None, calculated=0),
                    self.entry(3, gateway=None, calculated=None)])
        rows = sorted(costs.collect_primary_costs(self.run), key=lambda row: row['source_paths'])
        by_source = {row['cost_source']: row for row in rows}
        self.assertEqual(by_source['gateway_reported']['effective_cost_usd'], 0)
        self.assertEqual(by_source['published_rate_estimate']['effective_cost_usd'], 0)
        self.assertIsNone(by_source['unavailable']['effective_cost_usd'])
        self.assertEqual(by_source['unavailable']['billing_status'], 'unavailable')

    def test_native_finalization_read_race_rescans_final_without_failing(self):
        self.native('first_screen_progress.json', [self.entry()])
        real_read = costs._read
        replaced = False
        def racing_read(path):
            nonlocal replaced
            if Path(path).name == 'first_screen_progress.json' and not replaced:
                replaced = True
                packet = real_read(path)
                self.save('first_screen.json', packet)
                Path(path).unlink()
                raise FileNotFoundError(path)
            return real_read(path)
        with patch.object(costs, '_read', side_effect=racing_read):
            rows = costs.collect_primary_costs(self.run)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['source_paths'], ['first_screen.json'])

    def test_comparison_ledger_cache_and_bookkeeping_copy_do_not_duplicate(self):
        receipt = self.comparison()
        self.save('validation/gateway_receipts.json', {'receipts': [receipt]})
        self.save('validation/model_response_cache/claude_r2/unit_1.json',
                  {**receipt, 'validation_status': 'valid', 'validated_results': []})
        self.save('validation/archives/gateway_receipts.json', {'receipts': [receipt]})
        rows = costs.collect_comparison_costs(self.run)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]['source_paths']), 2)
        self.assertEqual(rows[0]['effective_cost_usd'], .123)
        self.assertEqual(rows[0]['model'], 'claude-opus-5-5')
        self.assertEqual(rows[0]['exposure'], 'Fiber')

    def test_comparison_retries_and_missing_versus_real_zero_are_preserved(self):
        first = self.comparison('one', cost='0', attempt=1)
        second = self.comparison('two', cost=None, attempt=2)
        second.update(billing_status='unknown_after_gateway_exception',
                      token_provenance='unknown_after_gateway_exception',
                      usage={'input_tokens': 0, 'cached_input_tokens': 0,
                             'output_tokens': 0, 'reasoning_tokens': 0})
        self.save('validation/gateway_receipts.json', {'receipts': [first]})
        self.save('validation/unknown_billing_receipts.json', {'receipts': [second]})
        rows = costs.collect_comparison_costs(self.run)
        self.assertEqual(len(rows), 2)
        known = next(row for row in rows if row['cost_source'] == 'gateway_reported')
        unknown = next(row for row in rows if row['cost_source'] == 'unavailable')
        self.assertEqual(known['effective_cost_usd'], 0)
        self.assertIsNone(unknown['effective_cost_usd'])
        self.assertIsNone(unknown['input_tokens'])
        self.assertFalse(unknown['token_usage_available'])
        self.assertTrue(known['token_usage_available'])
        self.assertEqual(unknown['billing_status'], 'unknown_after_gateway_exception')

    def test_conflicting_duplicate_comparison_receipt_id_is_rejected(self):
        first = self.comparison()
        self.save('validation/gateway_receipts.json', {'receipts': [first]})
        for changed in ({**first, 'response_cost_usd': '.999'}, {**first, 'attempt': 2}):
            self.save('validation/model_response_cache/claude_r2/unit_1.json', changed)
            with self.assertRaisesRegex(RuntimeError, 'receipt conflict'):
                costs.collect_comparison_costs(self.run)

    def test_mixed_exposure_weights_are_visible_without_invented_allocation(self):
        receipt = self.comparison()
        receipt['exposure_weights'] = {'Fiber': 2, 'Coffee': 1}
        self.save('validation/model_response_cache/claude_r2/unit_1.json', receipt)
        row = costs.collect_comparison_costs(self.run)[0]
        self.assertIsNone(row['exposure'])
        self.assertEqual(row['exposure_weights'], {'Coffee': 1, 'Fiber': 2})
        self.assertEqual(row['effective_cost_usd'], .123)

    def test_native_transport_log_preserves_retries_and_omits_sensitive_error_tail(self):
        prefix = 'Progress résumé: retrieval complete\n'
        first = ("Gateway second error: exposure='Vitamin D'; model=gpt-6.1-sol; "
                 'attempt=1/2; elapsed=120.0s; APITimeoutError: DO_NOT_COPY_PRIVATE_ERROR\n')
        retry = ("Gateway second error: exposure='Vitamin D'; model=gpt-6.1-sol; "
                 'attempt=2/2; elapsed=120.1s; APIConnectionError: DO_NOT_COPY_PRIVATE_ERROR\n')
        after_usage = ("Gateway second error: exposure='Vitamin D'; model=gpt-6.1-sol; "
                       'attempt=1/2; elapsed=1.0s; ValueError: response JSON validation\n')
        log = self.run/'logs/native.log'
        log.parent.mkdir()
        log.write_text(prefix + first + retry + after_usage)
        rows = costs.collect_native_unknown_costs(self.run, [log, log])
        self.assertEqual(len(rows), 2)
        self.assertEqual([row['attempt'] for row in rows], [1, 2])
        self.assertEqual(rows[0]['log_evidence']['byte_offset'], len(prefix.encode('utf-8')))
        self.assertEqual(rows[0]['model'], 'gpt-6.1-sol')
        self.assertEqual(rows[0]['exposure'], 'Vitamin D')
        self.assertEqual(rows[0]['stage'], 'r2')
        self.assertNotEqual(rows[0]['call_id'], rows[1]['call_id'])
        self.assertNotIn('DO_NOT_COPY_PRIVATE_ERROR', json.dumps(rows))
        for row in rows:
            self.assertFalse(row['token_usage_available'])
            self.assertIsNone(row['input_tokens'])
            self.assertIsNone(row['effective_cost_usd'])
            self.assertIsNone(row['calculated_cost_usd'])
            self.assertEqual(row['cost_source'], 'unavailable')

    def test_identical_log_errors_at_distinct_offsets_are_distinct_calls(self):
        line = ('Gateway full_text error: exposure="Crohn\'s-related diet"; model=gpt-6-luna; '
                'attempt=1/2; elapsed=180.0s; APITimeoutError: request timed out\n')
        log = self.run/'native.log'
        log.write_text(line + line)
        rows = costs.collect_native_unknown_costs(self.run, log)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['exposure'], "Crohn's-related diet")
        self.assertEqual(rows[0]['stage'], 'r3')
        self.assertNotEqual(rows[0]['call_id'], rows[1]['call_id'])
        self.assertEqual(rows, costs.collect_native_unknown_costs(self.run, log))

    def test_partial_log_line_waits_and_appending_does_not_change_prior_identity(self):
        line = ("Gateway first error: exposure='Coffee'; model=gpt-6-luna; "
                'attempt=1/2; elapsed=90.0s; APITimeoutError: request timed out')
        log = self.run/'native.log'
        log.write_text(line)
        self.assertEqual(costs.collect_native_unknown_costs(self.run, log), [])
        with log.open('a') as output:
            output.write('\n')
        before = costs.collect_native_unknown_costs(self.run, log)
        with log.open('a') as output:
            output.write(line + '\n')
        after = costs.collect_native_unknown_costs(self.run, log)
        self.assertEqual(len(after), 2)
        self.assertEqual(before[0], after[0])

    def test_rewritten_log_content_at_same_offset_does_not_reuse_previous_call_id(self):
        log = self.run/'native.log'
        template = ("Gateway second error: exposure={exposure!r}; model=gpt-6.1-sol; "
                    'attempt=1/2; elapsed=120.0s; APITimeoutError: request timed out\n')
        log.write_text(template.format(exposure='Coffee'))
        first = costs.collect_native_unknown_costs(self.run, log)[0]
        log.write_text(template.format(exposure='Fiber'))
        second = costs.collect_native_unknown_costs(self.run, log)[0]
        self.assertEqual(first['log_evidence']['byte_offset'], second['log_evidence']['byte_offset'])
        self.assertNotEqual(first['call_id'], second['call_id'])
        self.assertEqual(costs.collect_native_unknown_costs(self.run, self.run/'missing.log'), [])


if __name__ == '__main__':
    unittest.main()
