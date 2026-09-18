import unittest
from scripts import resume_with_primary_capture as capture

class BoundaryTests(unittest.TestCase):
    def test_pending_gateway_call_is_not_a_drained_checkpoint(self):
        closed = 'Gateway full_text start: one\nGateway full_text complete: one\n'
        self.assertTrue(capture.terminal_gateway_log(closed))
        self.assertFalse(capture.terminal_gateway_log(closed + 'Gateway full_text start: two\n'))
        self.assertTrue(capture.terminal_gateway_log(closed + 'Gateway full_text start: two\nGateway full_text error: two\n'))
        self.assertFalse(capture.terminal_gateway_log(''))

    def test_advanced_or_incomplete_stage_is_not_restartable(self):
        state = {'stages': {'validation-r2': {'status': 'complete'}, 'r3': {'status': 'running'}}}
        self.assertTrue(capture.checkpoint_state(state))
        state['stages']['validation-r3'] = {'status': 'running'}
        self.assertFalse(capture.checkpoint_state(state))

if __name__ == '__main__':
    unittest.main()
