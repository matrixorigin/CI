import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from race_cas_state import Conflict, OutcomeUnknown, UnsafeState, transact


class MemoryCAS:
    def __init__(self):
        self.data, self.version = None, 0
        self.lock = threading.Lock()
        self.lose_next_response = False

    def read(self):
        with self.lock:
            return self.data, str(self.version) if self.data is not None else None

    def write(self, data, etag):
        with self.lock:
            current = str(self.version) if self.data is not None else None
            if etag != current:
                raise Conflict()
            self.version += 1
            self.data = data
            if self.lose_next_response:
                self.lose_next_response = False
                raise OutcomeUnknown()


class CasTests(unittest.TestCase):
    def test_twelve_simultaneous_claims_cannot_exceed_one_slot(self):
        backend = MemoryCAS()
        barrier = threading.Barrier(12)
        def worker(i):
            barrier.wait()
            def book(state):
                if state['claims']:
                    return 'wait'
                state['claims'].append({'owner': i})
                return 'booked'
            return transact(backend, f'claim-{i}', book, attempts=50)
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(worker, range(12)))
        self.assertEqual(results.count('booked'), 1)
        self.assertEqual(len(json.loads(backend.data)['claims']), 1)

    def test_lost_write_response_does_not_duplicate_claim(self):
        backend = MemoryCAS()
        backend.lose_next_response = True
        def book(state):
            state['claims'].append({'owner': 'a'})
            return 'booked'
        self.assertEqual(transact(backend, 'operation-a', book), 'booked')
        self.assertEqual(transact(backend, 'operation-a', book), 'booked')
        self.assertEqual(len(json.loads(backend.data)['claims']), 1)

    def test_corrupt_object_fails_closed(self):
        backend = MemoryCAS()
        backend.data = b'not-json'
        with self.assertRaises(UnsafeState):
            transact(backend, 'a', lambda state: 'never')

    def test_old_receipts_prune_without_expiring_live_claims(self):
        backend = MemoryCAS()
        transact(backend, 'old', lambda state: state['claims'].append(['live']) or 'booked')
        data = json.loads(backend.data)
        data['operations']['old']['recorded_at'] = time.time() - 49 * 3600
        backend.data = json.dumps(data).encode()
        transact(backend, 'new', lambda state: 'still-safe')
        current = json.loads(backend.data)
        self.assertNotIn('old', current['operations'])
        self.assertEqual(current['claims'], [['live']])


if __name__ == '__main__':
    unittest.main()
