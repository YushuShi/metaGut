import importlib.util
import tempfile
import unittest
from pathlib import Path

from scripts import run_incomplete_continuation as runner


class ContinueIndependentStages(unittest.TestCase):
    def test_failed_validation_still_allows_primary_full_text(self):
        calls = []
        def fail():
            calls.append('validation-r2')
            raise RuntimeError('retained operational error')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            callbacks = {stage: lambda stage=stage: calls.append(stage) for stage in runner.STAGES}
            callbacks['validation-r2'] = fail
            state = runner.continue_stages(path, callbacks, lambda stage: None,
                                          lambda stage: None, lambda stage: False, str)
            self.assertEqual(calls, ['validation-r2', 'r3'])
            self.assertEqual(state['stages']['r3']['status'], 'complete')
            self.assertEqual(state['stages']['validation-r3']['status'], 'dependency_deferred')
            self.assertFalse(state['publication_allowed'])
            self.assertFalse(state['campaign_complete'])
            self.assertEqual(state['stages']['validation-r2']['scientific_decisions_invented'], 0)
            calls.clear()
            runner.continue_stages(path, callbacks, lambda stage: None,
                                   lambda stage: None, lambda stage: stage == 'r3', str)
            self.assertEqual(calls, [])

    def test_full_text_failure_does_not_cancel_independent_validation_full_text(self):
        calls = []
        def fail():
            calls.append('r3')
            raise RuntimeError('retained source failure')
        with tempfile.TemporaryDirectory() as directory:
            callbacks = {stage: lambda stage=stage: calls.append(stage) for stage in runner.STAGES}
            callbacks['r3'] = fail
            state = runner.continue_stages(Path(directory), callbacks, lambda stage: None,
                                          lambda stage: None, lambda stage: False, str)
            self.assertEqual(calls, ['validation-r2', 'r3', 'validation-r3'])
            self.assertEqual(state['stages']['reconcile']['status'], 'dependency_deferred')

    def test_interrupted_paid_stage_requires_checkpoint_audit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            runner.campaign.write(path / 'continuation_status.json', {
                'stages': {'validation-r2': {'status': 'running'}}})
            with self.assertRaisesRegex(RuntimeError, 'checkpoint/billing audit'):
                runner.continue_stages(path, {}, lambda stage: None, lambda stage: None,
                                       lambda stage: False, str)


if __name__ == '__main__':
    unittest.main()
