import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from race_cas_state import UnsafeState
from race_fencing import Fence
from race_shared_admission import SharedAdmission
from test_race_admission import snapshot
from test_race_cas_state import MemoryCAS


class FencingTests(unittest.TestCase):
    def setUp(self):
        self.backend = MemoryCAS()
        data = snapshot(jed_cpu=14000, jed_mem=28)
        data['nodes'][3].update(cpu_m=14000, memory_gib=28, pods=2, race_pool_free=1,
                                coverage_pool_free=2, coverage_disk_slots=2, race_disk_free_gib=80)
        admission = SharedAdmission(self.backend)
        self.old = admission.acquire('reserve-old', 'race', data, now=100, coverage_reserve=0)['claim']
        self.new = admission.acquire('reserve-new', 'race', data, now=100, coverage_reserve=0)['claim']
        self.assertTrue(admission.attach_worker('attach-old', self.old, 'run-1'))
        self.fence = Fence(self.backend)
        self.assertEqual(self.fence.create('create', 'pr-42-race', self.old, 'race')['action'], 'created')

    def test_assigned_even_if_queued_blocks_handoff(self):
        for observation in ({'worker': 'run-1', 'status': 'queued', 'runner_id': 42, 'runner_name': 'runner'},
                            {'worker': 'run-1', 'status': 'queued', 'runner_id': 42, 'runner_name': ''},
                            {'worker': 'run-1', 'status': 'queued', 'runner_id': None, 'runner_name': 'runner'},
                            {'worker': 'other', 'status': 'queued', 'runner_id': None, 'runner_name': ''},
                            {'status': 'queued'}, {'worker': 'run-1', 'status': 'in_progress', 'runner_id': None, 'runner_name': ''}):
            with self.subTest(observation=observation):
                result = self.fence.handoff('handoff-' + str(observation), 'pr-42-race', 1,
                                             self.old, self.new, observation)
                self.assertEqual(result['action'], 'hold')
        self.assertEqual(self.fence.start('start', 'pr-42-race', 1, self.old, 'run-1')['action'], 'start')

    def test_handoff_fences_old_worker_without_releasing_old_capacity(self):
        queued = {'worker': 'run-1', 'status': 'queued', 'runner_id': None, 'runner_name': ''}
        result = self.fence.handoff('handoff', 'pr-42-race', 1, self.old, self.new, queued)
        self.assertEqual(result['action'], 'handoff')
        self.assertEqual(self.fence.start('late-start', 'pr-42-race', 1, self.old, 'run-1')['action'], 'stale')
        self.assertEqual(len(json.loads(self.backend.data)['claims']), 2)
        admission = SharedAdmission(self.backend)
        self.assertTrue(admission.attach_worker('attach-new', self.new, 'run-2'))
        self.assertEqual(self.fence.start('new-start', 'pr-42-race', 2, self.new, 'run-2')['action'], 'start')

    def test_handoff_requires_real_reserved_replacement(self):
        with self.assertRaises(UnsafeState):
            self.fence.handoff('handoff', 'pr-42-race', 1, self.old, 'missing',
                               {'worker': 'run-1', 'status': 'queued', 'runner_id': None, 'runner_name': ''})

    def test_start_and_handoff_are_mutually_exclusive_under_race(self):
        gate = threading.Barrier(2)
        def start():
            gate.wait()
            return self.fence.start('start', 'pr-42-race', 1, self.old, 'run-1')['action']
        def handoff():
            gate.wait()
            return self.fence.handoff('handoff', 'pr-42-race', 1, self.old, self.new,
                                      {'worker': 'run-1', 'status': 'queued', 'runner_id': None, 'runner_name': ''})['action']
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.submit(start), pool.submit(handoff)
            pair = (a.result(), b.result())
        self.assertIn(pair, [('start', 'hold'), ('stale', 'handoff')])
        self.assertEqual(len(json.loads(self.backend.data)['claims']), 2)


if __name__ == '__main__':
    unittest.main()
