"""A streamed R1 release retains and verifies its original paid evidence."""
import tempfile
import unittest
from pathlib import Path

from scripts import run_ibd_extension as ibd
from scripts import run_nonmalignant_extension as runner


class StreamingStageReceiptTests(unittest.TestCase):
    def test_original_evidence_is_sealed_but_live_progress_does_not_break_resume(self):
        with tempfile.TemporaryDirectory() as temporary, runner.campaign_profile(ibd.PROFILE):
            run = Path(temporary)
            for name in ('campaign_manifest.json', 'candidates.json', 'first_screen.json',
                         'r1_shard_adoption.json', 'r1_shard_adoption_receipts/receipt.json',
                         'streaming_r1/shards/one/candidates.json',
                         'streaming_r1/shards/one/first_screen.json',
                         'streaming_r1/shards/one/stream_source.json',
                         'streaming_r1/metadata/requests/example/request_manifest.json',
                         'streaming_r1/snapshots/source.json', 'streaming_r1/status.json',
                         'streaming_r1/shards/one/first_screen_progress.json'):
                runner.write(run / name, {'saved': True})
            runner.seal_stage_receipt(run, 'r1')
            self.assertTrue(runner.verify_stage_receipt(run, 'r1'))
            runner.write(run / 'streaming_r1/status.json', {'status': 'resumed'})
            self.assertTrue(runner.verify_stage_receipt(run, 'r1'))
            runner.write(run / 'streaming_r1/shards/one/first_screen.json', {'saved': False})
            with self.assertRaisesRegex(RuntimeError, 'artifact changed'):
                runner.verify_stage_receipt(run, 'r1')


if __name__ == '__main__':
    unittest.main()
