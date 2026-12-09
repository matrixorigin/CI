import json
import unittest

from race_reaper import release_terminal
from race_fencing import Fence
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

    def test_terminal_transition_allows_a_new_worker_without_orphaning_ticket(self):
        fence = Fence(self.backend)
        fence.create('ticket', 'pr-1-race', self.claim, 'race')
        self.assertEqual(fence.start('start', 'pr-1-race', 1, self.claim, '42')['action'], 'start')
        self.assertEqual(self.check(dict(self.expected, status='completed'))['action'], 'released')
        state = json.loads(self.backend.data)
        self.assertEqual(state['tickets']['pr-1-race']['phase'], 'terminal')
        self.assertEqual(state['claims'], [])
        admission = SharedAdmission(self.backend)
        new = admission.acquire('reserve-new', 'race', snapshot(), now=100, coverage_reserve=0)['claim']
        self.assertEqual(fence.replace_terminal('retry', 'pr-1-race', 1, new)['action'], 'replaced')
        self.assertTrue(admission.attach_worker('attach-new', new, '43'))
        self.assertEqual(fence.start('start-new', 'pr-1-race', 2, new, '43')['action'], 'start')

    def test_cannot_replace_a_nonterminal_worker(self):
        fence = Fence(self.backend)
        fence.create('ticket', 'pr-1-race', self.claim, 'race')
        self.assertEqual(fence.replace_terminal('retry', 'pr-1-race', 1, self.claim)['action'], 'hold')
        self.assertEqual(len(json.loads(self.backend.data)['claims']), 1)


if __name__ == '__main__':
    unittest.main()
