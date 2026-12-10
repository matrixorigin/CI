import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from race_shared_admission import SharedAdmission
from race_cas_state import UnsafeState
from race_pr_journal import DispatchJournal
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
        self.assertEqual(admission.expire('expire', now=401), [[claim, 'worker-1']])
        self.assertFalse(admission.release('unsafe-release', claim, proof='definitely_not_dispatched'))
        self.assertEqual(admission.acquire('other', 'race', snapshot(), now=100, coverage_reserve=0)['action'], 'wait')
        self.assertTrue(admission.release('confirmed-release', claim, proof='verified_terminal', worker='worker-1'))

    def test_rejected_request_can_retry_after_capacity_is_released(self):
        backend = MemoryCAS()
        admission = SharedAdmission(backend)
        first = admission.acquire('pr-1', 'race', snapshot(), now=100, coverage_reserve=0)
        self.assertEqual(admission.acquire('pr-2', 'race', snapshot(), now=100, coverage_reserve=0)['action'], 'wait')
        self.assertTrue(admission.release('release-pr-1', first['claim'], proof='definitely_not_dispatched'))
        self.assertEqual(admission.acquire('pr-2', 'race', snapshot(), now=100, coverage_reserve=0)['action'], 'dispatch')

    def test_same_operation_id_cannot_be_reused_for_another_kind(self):
        admission = SharedAdmission(MemoryCAS())
        admission.acquire('pr-1', 'race', snapshot(), now=100, coverage_reserve=0)
        with self.assertRaises(UnsafeState):
            admission.acquire('pr-1', 'coverage', snapshot(), now=100, coverage_reserve=0)

    def test_bundle_is_all_or_nothing(self):
        backend = MemoryCAS()
        result = SharedAdmission(backend).acquire_bundle('pr-1', snapshot(), now=100, coverage_reserve=0)
        self.assertEqual(result['action'], 'wait')
        self.assertIsNone(backend.data)

    def test_three_prs_book_nine_distinct_claims_concurrently(self):
        backend = MemoryCAS()
        data = snapshot()
        for node in data['nodes']:
            node.update(cpu_m=42000, memory_gib=84, pods=8, race_pool_free=2,
                        coverage_pool_free=6, coverage_disk_slots=6, race_disk_free_gib=180)
        gate = threading.Barrier(3)
        def reserve(pr):
            gate.wait()
            return SharedAdmission(backend).acquire_bundle('pr-' + str(pr), data, now=100, coverage_reserve=2)
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(reserve, range(3)))
        self.assertTrue(all(r['action'] == 'dispatch' for r in results))
        claims = [item['claim'] for result in results for item in result['plan']]
        self.assertEqual(len(set(claims)), 9)
        self.assertEqual(len(json.loads(backend.data)['claims']), 9)

    def test_two_races_share_one_site_while_coverage_uses_another(self):
        backend = MemoryCAS()
        data = snapshot()
        for node in data['nodes']:
            if node['site'] == 'jed':
                node.update(cpu_m=14000, memory_gib=28, pods=2, race_pool_free=2,
                            coverage_pool_free=0, coverage_disk_slots=0, race_disk_free_gib=120)
            elif node['site'] == 'mty':
                node.update(cpu_m=28000, memory_gib=48, pods=4, race_pool_free=0,
                            coverage_pool_free=4, coverage_disk_slots=4, race_disk_free_gib=0)
            else:
                node.update(cpu_m=0, memory_gib=0, pods=0, race_pool_free=0,
                            coverage_pool_free=0, coverage_disk_slots=0, race_disk_free_gib=0)
        admission = SharedAdmission(backend)
        for pr in range(2):
            result = admission.acquire_bundle('pr-' + str(pr), data, now=100, coverage_reserve=0)
            self.assertEqual(result['action'], 'dispatch')
            self.assertEqual([item['pool'].split('-')[1] for item in result['plan']],
                             ['mty', 'mty', 'jed'])
        self.assertEqual(admission.acquire_bundle('pr-2', data, now=100, coverage_reserve=0)['action'], 'wait')

    def test_bundle_owner_is_atomic_and_orphan_claims_are_recoverable(self):
        backend = MemoryCAS()
        data = snapshot()
        for node in data['nodes']:
            node.update(cpu_m=42000, memory_gib=84, pods=8, race_pool_free=2,
                        coverage_pool_free=6, coverage_disk_slots=6, race_disk_free_gib=180)
        owner = dict(parent=1234, attempt=1, created_at=100)
        admission = SharedAdmission(backend)
        result = admission.acquire_bundle('parent-1234', data, now=100,
                                          coverage_reserve=2, owner=owner)
        self.assertEqual(result['action'], 'dispatch')
        ledger = DispatchJournal(backend).ledger()
        claims = [item['claim'] for item in result['plan']]
        self.assertEqual(ledger['reservations']['parent-1234']['claims'], claims)
        for claim in claims:
            self.assertTrue(admission.release('unused-' + claim, claim, proof='definitely_not_dispatched'))
        journal = DispatchJournal(backend)
        self.assertEqual(journal.forget_reservation('forget', 'parent-1234')['action'], 'forgotten')
        self.assertEqual(journal.ledger().get('reservations'), {})


if __name__ == '__main__':
    unittest.main()
