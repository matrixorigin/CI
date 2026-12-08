import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from race_shared_admission import SharedAdmission
from test_race_admission import snapshot
from test_race_cas_state import MemoryCAS


class SharedAdmissionTests(unittest.TestCase):
    def test_mixed_claims_share_one_cas_budget(self):
        backend = MemoryCAS()
        barrier = threading.Barrier(8)
        def book(i):
            barrier.wait()
            kind = 'race' if i % 2 else 'coverage'
            return SharedAdmission(backend).acquire(f'op-{i}', kind, snapshot(), now=100, coverage_reserve=0)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(book, range(8)))
        self.assertEqual(sum(r['action'] == 'dispatch' for r in results), 1)
        self.assertEqual(len(json.loads(backend.data)['claims']), 1)

    def test_retry_and_expiry_do_not_release_running_worker(self):
        backend = MemoryCAS()
        backend.lose_next_response = True
        admission = SharedAdmission(backend)
        first = admission.acquire('acquire', 'race', snapshot(), now=100, coverage_reserve=0)
        self.assertEqual(first, admission.acquire('acquire', 'race', snapshot(), now=100, coverage_reserve=0))
        claim = first['claim']
        self.assertTrue(admission.attach_worker('attach', claim, 'worker-1'))
        self.assertEqual(admission.expire('expire', now=400), [[claim, 'worker-1']])
        self.assertFalse(admission.release('unsafe-release', claim, proof='definitely_not_dispatched'))
        self.assertEqual(admission.acquire('other', 'race', snapshot(), now=100, coverage_reserve=0)['action'], 'wait')
        self.assertTrue(admission.release('confirmed-release', claim, proof='verified_terminal', worker='worker-1'))


if __name__ == '__main__':
    unittest.main()
