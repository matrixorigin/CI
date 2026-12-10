import json
import unittest

from race_cas_state import UnsafeState
from race_fencing import Fence
from race_pr_journal import DispatchJournal
from race_reaper import release_terminal
from race_shared_admission import SharedAdmission
from test_race_admission import snapshot
from test_race_cas_state import MemoryCAS


class DispatchJournalTests(unittest.TestCase):
    def setUp(self):
        self.backend = MemoryCAS()
        chosen = SharedAdmission(self.backend).acquire('reserve', 'race', snapshot(), now=100,
                                                        coverage_reserve=0)
        self.claim = chosen['claim']
        self.pool = chosen['pool']
        Fence(self.backend).create('create', 'pr-4-race', self.claim, 'race')
        self.journal = DispatchJournal(self.backend)
        self.record = dict(ticket='pr-4-race', generation=1, claim=self.claim, kind='race',
                           pool=self.pool, nonce='deadbeef01234567', parent=12, attempt=1,
                           pr=4, base='main', head='a' * 40, source='matrixorigin/matrixone',
                           created_at=101, dispatch_ref='main', revision='b' * 40)

    def test_intent_is_durable_before_dispatch_and_never_reposted(self):
        self.backend.lose_next_response = True
        self.assertEqual(self.journal.record('intent', self.record)['action'], 'recorded')
        self.assertEqual(self.journal.record('intent', self.record)['action'], 'recorded')
        self.assertEqual(self.journal.list(), [self.record])
        with self.assertRaises(UnsafeState):
            self.journal.record('other', dict(self.record, nonce='different123'),)

    def test_attach_and_verified_terminal_release(self):
        self.journal.record('intent', self.record)
        expected = dict(id=99, repository=dict(full_name='matrixorigin/matrixone'),
                        path='.github/workflows/coverage-standby-worker.yaml', event='workflow_dispatch',
                        head_branch='main', head_sha='b' * 40, run_attempt=1,
                        display_title='SHARED-PR-deadbeef01234567')
        self.assertEqual(self.journal.attach('attach', 'pr-4-race', 1, self.claim, expected)['action'], 'attached')
        self.assertEqual(self.journal.list()[0]['expected'], expected)
        with self.assertRaises(UnsafeState):
            self.journal.attach('wrong', 'pr-4-race', 1, self.claim, dict(expected, id=100))
        self.assertEqual(release_terminal(self.backend, operation_id='terminal', claim=self.claim,
                                          expected=expected, observed=dict(expected, status='completed'))['action'],
                         'released')
        self.assertEqual(self.journal.forget_terminal('forget', 'pr-4-race', 1, self.claim)['action'], 'forgotten')
        self.assertEqual(self.journal.list(), [])

    def test_live_claim_cannot_be_forgotten(self):
        self.journal.record('intent', self.record)
        with self.assertRaises(UnsafeState):
            self.journal.forget_terminal('forget', 'pr-4-race', 1, self.claim)
        self.assertEqual(len(json.loads(self.backend.data)['claims']), 1)


if __name__ == '__main__':
    unittest.main()
