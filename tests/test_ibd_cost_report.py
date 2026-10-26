"""Offline exact-model cost aggregation, export and durable-journal checks."""
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from scripts import ibd_cost_report as costs


def call(identifier='call-1', **changes):
    value = {'call_id': identifier, 'stage': 'r1', 'model': 'gpt-6-luna',
             'exposure': 'Fiber', 'input_tokens': 1000, 'cached_input_tokens': 0,
             'output_tokens': 100, 'reasoning_tokens': 80,
             'cache_write_tokens': 0, 'cache_write_12h_tokens': 0,
             'gateway_reported_cost_usd': '0.02', 'token_usage_available': True,
             'requested_at': '2026-10-24T12:00:00-04:00'}
    value.update(changes)
    return value


def unknown_call(identifier='unknown-1', **changes):
    value = call(identifier, gateway_reported_cost_usd=None,
                 token_usage_available=False,
                 **{field: None for field in costs.TOKEN_FIELDS})
    value.update(changes)
    return value


def report(calls, exposures=('Fiber', 'Coffee')):
    return costs.build_report(calls, exposures, campaign='ibd_extension_2026-10-24')


class CostReportTests(unittest.TestCase):
    def test_every_requested_exposure_has_all_five_exact_model_zero_rows(self):
        result = report([])
        self.assertEqual(result['recorded_calls'], 0)
        self.assertEqual(result['exposure_count'], 2)
        self.assertEqual(len(result['rows']), 10)
        self.assertEqual({row['model'] for row in result['model_totals']}, set(costs.MODELS))
        for exposure in ('Fiber', 'Coffee'):
            self.assertEqual({row['model'] for row in result['rows'] if row['exposure'] == exposure},
                             set(costs.MODELS))
        for row in result['rows']:
            self.assertEqual(row['calls'], 0)
            self.assertEqual(row['usage_status'], 'not_called')
            self.assertEqual(Decimal(row['total_cost_usd']), Decimal('0'))

    def test_actual_zero_overrides_an_available_positive_list_price_estimate(self):
        normalized = costs.normalize(call(gateway_reported_cost_usd=0))
        self.assertEqual(normalized['cost_source'], 'gateway_reported')
        self.assertEqual(Decimal(normalized['effective_cost_usd']), Decimal('0'))
        self.assertGreater(Decimal(normalized['calculated_cost_usd']), 0)
        total = report([normalized])['overall']
        self.assertEqual(total['gateway_cost_calls'], 1)
        self.assertEqual(total['estimated_cost_calls'], 0)
        self.assertEqual(total['unavailable_cost_calls'], 0)
        self.assertEqual(Decimal(total['total_cost_usd']), 0)

    def test_missing_charge_with_usage_is_an_estimate_and_missing_usage_stays_unknown(self):
        estimated = costs.normalize(call(gateway_reported_cost_usd=None))
        unknown = costs.normalize(unknown_call())
        self.assertEqual(estimated['cost_source'], 'published_rate_estimate')
        self.assertGreater(Decimal(estimated['effective_cost_usd']), 0)
        self.assertEqual(unknown['cost_source'], 'unavailable')
        self.assertIsNone(unknown['calculated_cost_usd'])
        self.assertIsNone(unknown['effective_cost_usd'])

    def test_reasoning_is_not_charged_again_for_any_of_the_five_models(self):
        for model in costs.MODELS:
            with self.subTest(model=model):
                base = call(model=model, gateway_reported_cost_usd=None, reasoning_tokens=0)
                reasoning = {**base, 'reasoning_tokens': 80}
                self.assertEqual(costs.price_estimate(base), costs.price_estimate(reasoning))
                result = report([reasoning])['overall']
                self.assertEqual(Decimal(result['output_tokens']), 100)
                self.assertEqual(Decimal(result['reasoning_tokens']), 80)

    def test_weighted_exposure_allocation_preserves_cost_tokens_and_unique_model_calls(self):
        result = report([call(exposure_weights={'Fiber': 1, 'Coffee': 3},
                              input_tokens=400, output_tokens=80,
                              gateway_reported_cost_usd='0.4')])
        model = next(row for row in result['model_totals'] if row['model'] == 'gpt-6-luna')
        rows = {row['exposure']: row for row in result['rows'] if row['model'] == 'gpt-6-luna'}
        self.assertEqual(result['overall']['calls'], 1)
        self.assertEqual(model['calls'], 1)
        self.assertEqual(sum(row['calls'] for row in rows.values()), 2)
        self.assertEqual(Decimal(rows['Fiber']['accounted_cost_usd']), Decimal('.1'))
        self.assertEqual(Decimal(rows['Coffee']['accounted_cost_usd']), Decimal('.3'))
        self.assertEqual(Decimal(rows['Fiber']['input_tokens']), 100)
        self.assertEqual(Decimal(rows['Coffee']['input_tokens']), 300)
        self.assertEqual(sum(Decimal(row['accounted_cost_usd']) for row in rows.values()),
                         Decimal(model['accounted_cost_usd']))
        self.assertTrue(all(row['weighted_allocation_calls'] == 1 for row in rows.values()))

    def test_unknown_cost_marks_total_none_without_erasing_known_subtotal(self):
        result = report([call(), unknown_call()])
        overall = result['overall']
        self.assertEqual(overall['calls'], 2)
        self.assertEqual(overall['unavailable_cost_calls'], 1)
        self.assertEqual(overall['unknown_token_calls'], 1)
        self.assertEqual(Decimal(overall['accounted_cost_usd']), Decimal('.02'))
        self.assertIsNone(overall['total_cost_usd'])
        fiber = next(row for row in result['rows'] if row['model'] == 'gpt-6-luna' and row['exposure'] == 'Fiber')
        self.assertIsNone(fiber['total_cost_usd'])

    def test_different_call_ids_with_identical_values_are_two_charges(self):
        result = report([call('one'), call('two')])
        self.assertEqual(result['overall']['calls'], 2)
        self.assertEqual(Decimal(result['overall']['total_cost_usd']), Decimal('.04'))
        with self.assertRaisesRegex(RuntimeError, 'Duplicate financial call identities'):
            report([call('one'), call('one')])

    def test_unknown_exposure_is_retained_without_renormalizing_known_weights(self):
        result = report([call(exposure_weights={'Fiber': 1, 'Additional exposure': 1})])
        self.assertEqual(result['exposure_count'], 3)
        rows = {row['exposure']: row for row in result['rows'] if row['model'] == 'gpt-6-luna'}
        self.assertEqual(Decimal(rows['Fiber']['accounted_cost_usd']), Decimal('.01'))
        self.assertEqual(Decimal(rows['Additional exposure']['accounted_cost_usd']), Decimal('.01'))


class CostJournalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / 'calls.jsonl'

    def events(self):
        return [json.loads(line) for line in self.path.read_text().splitlines()]

    def test_resume_retains_disappeared_source_calls_without_recording_them_again(self):
        first = costs.update_journal(self.path, [call()])
        self.assertEqual(costs.update_journal(self.path, [call()]), first)
        self.assertEqual(costs.update_journal(self.path, []), first)
        self.assertEqual(len(self.events()), 1)
        resumed = costs.update_journal(self.path, [call('second')])
        self.assertEqual(len(resumed), 2)
        self.assertEqual(Decimal(report(resumed)['overall']['total_cost_usd']), Decimal('.04'))

    def test_same_identity_changed_token_or_gateway_receipt_is_rejected(self):
        costs.update_journal(self.path, [call()])
        for changed in (call(input_tokens=1001), call(output_tokens=101),
                        call(cache_write_tokens=1), call(gateway_reported_cost_usd='.03')):
            with self.subTest(changed=changed), self.assertRaisesRegex(RuntimeError, 'receipt changed|charge changed'):
                costs.update_journal(self.path, [changed])
        self.assertEqual(len(self.events()), 1)

    def test_same_identity_cannot_switch_model_stage_or_exposure_allocation(self):
        costs.update_journal(self.path, [call()])
        for changed in (call(model='gpt-6.1-sol'), call(stage='r3'),
                        call(exposure_weights={'Coffee': 1})):
            with self.subTest(changed=changed), self.assertRaisesRegex(RuntimeError, 'identity changed'):
                costs.update_journal(self.path, [changed])

    def test_later_gateway_charge_can_replace_an_estimate_without_adding_a_call(self):
        costs.update_journal(self.path, [call(gateway_reported_cost_usd=None)])
        upgraded = costs.update_journal(self.path, [call(gateway_reported_cost_usd='.025')])
        self.assertEqual(len(upgraded), 1)
        self.assertEqual(upgraded[0]['cost_source'], 'gateway_reported')
        self.assertEqual(Decimal(upgraded[0]['effective_cost_usd']), Decimal('.025'))
        self.assertEqual([event['event'] for event in self.events()], ['call_recorded', 'call_updated'])

    def test_known_tokens_cache_writes_cost_and_source_paths_survive_a_downgrade(self):
        original = call(cache_write_tokens=200, cache_write_12h_tokens=100,
                        source_paths=['shard/first_screen.json'])
        before = costs.update_journal(self.path, [original])[0]
        downgraded = unknown_call('call-1', source_paths=['canonical/first_screen_progress.json'])
        after = costs.update_journal(self.path, [downgraded])[0]
        for field in (*costs.TOKEN_FIELDS, 'gateway_reported_cost_usd', 'calculated_cost_usd', 'effective_cost_usd'):
            self.assertEqual(after.get(field), before.get(field), field)
        self.assertIs(after['token_usage_available'], True)
        self.assertEqual(set(after['source_paths']),
                         {'shard/first_screen.json', 'canonical/first_screen_progress.json'})
        self.assertEqual(report([after])['overall']['unknown_token_calls'], 0)

    def test_an_unknown_call_can_gain_usage_and_charge_without_duplicate_counting(self):
        costs.update_journal(self.path, [unknown_call('call-1')])
        improved = costs.update_journal(self.path, [call()])
        self.assertEqual(len(improved), 1)
        self.assertEqual(Decimal(report(improved)['overall']['total_cost_usd']), Decimal('.02'))

    def test_repeated_weaker_observation_does_not_append_identical_update_events(self):
        original = call(source_paths=['shard/first_screen.json'])
        costs.update_journal(self.path, [original])
        weaker = unknown_call('call-1', source_paths=['canonical/first_screen.json'])
        costs.update_journal(self.path, [weaker])
        before = self.path.read_bytes()
        costs.update_journal(self.path, [weaker])
        self.assertEqual(self.path.read_bytes(), before)

    def test_replay_rejects_a_broken_previous_call_link_even_with_valid_event_digest(self):
        costs.update_journal(self.path, [call(gateway_reported_cost_usd=None)])
        costs.update_journal(self.path, [call()])
        events = self.events()
        events[1]['previous_call_digest'] = 'different predecessor'
        events[1]['event_digest'] = costs.digest({key: value for key, value in events[1].items()
                                                if key != 'event_digest'})
        self.path.write_text(''.join(json.dumps(event) + '\n' for event in events))
        with self.assertRaisesRegex(RuntimeError, 'replay chain changed'):
            costs.journal_records(self.path)

    def test_write_report_exports_exact_model_rows_and_reuses_cumulative_journal(self):
        run = self.root / 'run'
        run.mkdir()
        manifest = run / 'campaign_manifest.json'
        manifest.write_text(json.dumps({'campaign': 'ibd_extension_2026-10-24'}))
        (run / 'run_status.json').write_text(json.dumps({'status': 'running'}))
        original_manifest = manifest.read_bytes()
        with (patch('scripts.ibd_cost_sources.collect_primary_costs', side_effect=[[call()], []]),
              patch('scripts.ibd_cost_sources.collect_comparison_costs', return_value=[]),
              patch('scripts.ibd_cost_sources.collect_native_unknown_costs', return_value=[]),
              patch('scripts.ibd_astra_costs.collect_astra_costs', return_value=[]),
              patch('scripts.monthly_evidence_update.exposure_catalog', return_value={'Fiber': {}})):
            first = costs.write_report(run)
            resumed = costs.write_report(run)
        self.assertEqual((first['recorded_calls'], resumed['recorded_calls']), (1, 1))
        self.assertEqual(len(resumed['rows']), 5)
        self.assertEqual(resumed['run_status'], 'running')
        output = run / 'cost_tracking'
        saved = json.loads((output / 'by_model_exposure.json').read_text())
        self.assertEqual(Decimal(saved['overall']['total_cost_usd']), Decimal('.02'))
        self.assertIn('gpt-6.1-sol', (output / 'cost_summary.txt').read_text())
        self.assertEqual(len((output / 'calls.jsonl').read_text().splitlines()), 1)
        self.assertEqual(manifest.read_bytes(), original_manifest)

    def test_write_report_counts_native_transport_attempts_as_unknown(self):
        run = self.root / 'run'
        run.mkdir()
        (run / 'campaign_manifest.json').write_text(json.dumps({'campaign': 'ibd_extension_2026-10-24'}))
        unknown = call(call_id='native-timeout', token_usage_available=False,
                       input_tokens=None, output_tokens=None,
                       gateway_reported_cost_usd=None, calculated_cost_usd=None)
        with (patch('scripts.ibd_cost_sources.collect_primary_costs', return_value=[]),
              patch('scripts.ibd_cost_sources.collect_comparison_costs', return_value=[]),
              patch('scripts.ibd_cost_sources.collect_native_unknown_costs', return_value=[unknown]),
              patch('scripts.ibd_astra_costs.collect_astra_costs', return_value=[]),
              patch('scripts.monthly_evidence_update.exposure_catalog', return_value={'Fiber': {}})):
            report = costs.write_report(run)
        self.assertEqual(report['overall']['unavailable_cost_calls'], 1)
        self.assertEqual(report['overall']['unknown_token_calls'], 1)
        self.assertIsNone(report['overall']['total_cost_usd'])
        self.assertEqual(Decimal(report['overall']['accounted_cost_usd']), Decimal('0'))


if __name__ == '__main__':
    unittest.main()
