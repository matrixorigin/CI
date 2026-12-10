import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from race_pr_controller import Controller, expected_run
from test_race_cas_state import MemoryCAS


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.context = dict(parent=123, attempt=1, pr=456, base='main', head='a' * 40,
                            source='matrixorigin/matrixone', parent_sha='b' * 40)
        self.controller = Controller(context=self.context, store=MemoryCAS(), capacity=lambda: {},
                                     state_path=Path(self.temporary.name) / 'state.json')
        self.controller.live_pr = lambda: None

    def test_each_wait_gets_a_new_idempotency_operation(self):
        operations = []

        class Admission:
            def acquire_bundle(self, operation_id, snapshot, **kwargs):
                operations.append(operation_id)
                if len(operations) == 1:
                    return {'action': 'wait', 'reason': 'race_capacity'}
                return {'action': 'dispatch', 'plan': [
                    dict(kind='coverage', pool='cov0', claim='c0'),
                    dict(kind='coverage', pool='cov1', claim='c1'),
                    dict(kind='race', pool='race0', claim='r0')]}

        self.controller.admission = Admission()
        with patch('race_pr_controller.time.sleep', return_value=None):
            self.controller.book()
        self.assertEqual(len(set(operations)), 2)
        self.assertEqual([p['group'] for p in self.controller.state['plans']], [0, 1, 0])
        self.assertEqual(json.loads(self.controller.path.read_text()), self.controller.state)

    def test_worker_identity_rejects_wrong_revision_or_title(self):
        run = dict(id=99, repository={'full_name': 'matrixorigin/matrixone'},
                   path='.github/workflows/coverage-standby-worker.yaml', event='workflow_dispatch',
                   head_branch='main', head_sha='c' * 40, run_attempt=1,
                   display_title='SHARED-PR-1234abcd')
        self.assertEqual(expected_run(run, '1234abcd', 'main', 'c' * 40)['id'], 99)
        with self.assertRaises(ValueError):
            expected_run(dict(run, display_title='another-run'), '1234abcd', 'main', 'c' * 40)
        with self.assertRaises(ValueError):
            expected_run(run, '1234abcd', 'main', 'd' * 40)


if __name__ == '__main__':
    unittest.main()
