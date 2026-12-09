import json
import unittest

from race_reaper import release_terminal
from race_shared_admission import SharedAdmission
from test_race_admission import snapshot
from test_race_cas_state import MemoryCAS


class ReaperTests(unittest.TestCase):
    def setUp(self):
        self.backend = MemoryCAS()
        admission = SharedAdmission(self.backend)
        self.claim = admission.acquire('reserve', 'race', snapshot(), now=100, coverage_reserve=0)['claim']
        self.assertTrue(admission.attach_worker('attach', self.claim, '42'))
        self.expected = dict(id=42, repository={'full_name': 'matrixorigin/matrixone'},
                             path='.github/workflows/test.yaml', event='workflow_dispatch',
                             head_branch='weilu-runner-test', head_sha='a' * 40,
                             run_attempt=1, display_title='isolated-ticket')

    def check(self, observed):
        return release_terminal(self.backend, operation_id='reap', claim=self.claim,
                                expected=self.expected, observed=observed)

    def test_pending_or_unavailable_metadata_retains_capacity(self):
        for observed in (None, {}, dict(self.expected, status='queued'),
                         dict(self.expected, status='in_progress'), dict(self.expected, status='completed', id=43)):
            with self.subTest(observed=observed):
                self.assertEqual(self.check(observed)['action'], 'hold')
                self.assertEqual(len(json.loads(self.backend.data)['claims']), 1)

    def test_exact_terminal_worker_releases_capacity(self):
        observed = dict(self.expected, status='completed', conclusion='cancelled',
                        repository={'full_name': 'matrixorigin/matrixone', 'id': 123})
        self.assertEqual(self.check(observed)['action'], 'released')
        self.assertEqual(json.loads(self.backend.data)['claims'], [])

    def test_repository_identity_must_match_and_be_present(self):
        for repository in ({}, {'full_name': 'another/repository'}, None):
            with self.subTest(repository=repository):
                result = self.check(dict(self.expected, status='completed', repository=repository))
                self.assertEqual(result['action'], 'hold')
                self.assertEqual(len(json.loads(self.backend.data)['claims']), 1)


if __name__ == '__main__':
    unittest.main()
