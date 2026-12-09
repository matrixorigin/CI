import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from race_failover import prepare_handoff
from race_fencing import Fence
from race_shared_admission import SharedAdmission
from test_race_admission import snapshot
from test_race_cas_state import MemoryCAS


class FailoverTests(unittest.TestCase):
    def setUp(self):
        self.backend = MemoryCAS()
        self.data = snapshot(jed_cpu=14000, jed_mem=28)
        other = self.data['nodes'][3]
        other.update(cpu_m=14000, memory_gib=28, pods=2, race_pool_free=1,
                     coverage_pool_free=2, coverage_disk_slots=2, race_disk_free_gib=80)
        self.admission = SharedAdmission(self.backend)
        self.old = self.admission.acquire('old-reserve', 'race', self.data, now=100, coverage_reserve=0)['claim']
        state = json.loads(self.backend.data)
        self.old_site = next(row[3] for row in state['claims'] if row[0] == self.old)
        self.assertTrue(self.admission.attach_worker('old-attach', self.old, 'run-1'))
        self.fence = Fence(self.backend)
        self.fence.create('create', 'pr-42-race', self.old, 'race')

    def handoff(self, observation):
        return prepare_handoff(self.backend, operation_id='timeout-1', ticket='pr-42-race', kind='race',
                               generation=1, old_claim=self.old, old_site=self.old_site, old_worker='run-1',
                               observation=observation, snapshot=self.data, now=100, coverage_reserve=0)

    def test_assigned_runner_is_not_replaced(self):
        result = self.handoff({'worker': 'run-1', 'status': 'queued', 'runner_id': 123, 'runner_name': 'runner', 'observed_at': 100})
        self.assertEqual(result['action'], 'hold')
        self.assertEqual(len(json.loads(self.backend.data)['claims']), 1)

    def test_stale_or_incomplete_observation_does_not_allocate(self):
        for observed in ({'worker': 'run-1', 'status': 'queued', 'runner_id': None, 'runner_name': '', 'observed_at': 89},
                         {'worker': 'run-1', 'status': 'queued', 'runner_id': None, 'runner_name': ''}):
            with self.subTest(observed=observed):
                self.assertEqual(self.handoff(observed)['action'], 'hold')
        self.assertEqual(len(json.loads(self.backend.data)['claims']), 1)

    def test_unassigned_worker_can_handoff_without_releasing_old_claim(self):
        result = self.handoff({'worker': 'run-1', 'status': 'queued', 'runner_id': None, 'runner_name': '', 'observed_at': 100})
        self.assertEqual(result['action'], 'dispatch')
        self.assertNotEqual(result['pool'].split('-')[1], self.old_site)
        self.assertEqual(len(json.loads(self.backend.data)['claims']), 2)
        self.assertEqual(self.fence.start('old-start', 'pr-42-race', 1, self.old, 'run-1')['action'], 'stale')
        self.assertTrue(self.admission.attach_worker('new-attach', result['claim'], 'run-2'))
        self.assertEqual(self.fence.start('new-start', 'pr-42-race', 2, result['claim'], 'run-2')['action'], 'start')

    def test_start_and_timeout_race_never_grant_both(self):
        gate = threading.Barrier(2)
        def start():
            gate.wait()
            return self.fence.start('old-start', 'pr-42-race', 1, self.old, 'run-1')['action']
        def timeout():
            gate.wait()
            return self.handoff({'worker': 'run-1', 'status': 'queued', 'runner_id': None, 'runner_name': '', 'observed_at': 100})
        with ThreadPoolExecutor(max_workers=2) as pool:
            start_task, handoff_task = pool.submit(start), pool.submit(timeout)
            started, result = start_task.result(), handoff_task.result()
        self.assertIn((started, result['action']), [('start', 'hold'), ('stale', 'dispatch')])
        expected_claims = 1 if result['action'] == 'hold' else 2
        self.assertEqual(len(json.loads(self.backend.data)['claims']), expected_claims)


if __name__ == '__main__':
    unittest.main()
