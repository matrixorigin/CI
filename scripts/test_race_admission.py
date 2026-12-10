import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from race_admission import Admission


def snapshot(*, jed_cpu=7000, jed_mem=14):
    nodes = []
    for site in ("jed", "mty", "mnl2", "ruh"):
        enabled = site == "jed"
        nodes.append(dict(site=site, node="mo-standard-0", verified=True,
                          cpu_m=jed_cpu if enabled else 0, memory_gib=jed_mem if enabled else 0,
                          pods=2 if enabled else 0, race_pool_free=1 if enabled else 0,
                          coverage_pool_free=2 if enabled else 0, coverage_disk_slots=2 if enabled else 0,
                          race_disk_free_gib=80 if enabled else 0,
                          coverage_cpu_m=7000, coverage_memory_gib=12))
    return {"complete": True, "captured_at": 100, "nodes": nodes}


def reserve_in_process(args):
    path, kind, data = args
    return Admission(path).acquire(kind, data, now=100, coverage_reserve=2)


class AdmissionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.admission = Admission(str(Path(self.tmp.name) / "admission.db"))

    def test_simultaneous_prs_do_not_double_book(self):
        gate = threading.Barrier(12)
        def dispatch(_):
            gate.wait()
            return self.admission.acquire("race", snapshot(), now=100, coverage_reserve=0)
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(dispatch, range(12)))
        self.assertEqual(sum(r["action"] == "dispatch" for r in results), 1)

    def test_coverage_and_race_use_same_capacity(self):
        first = self.admission.acquire("coverage", snapshot(), now=100)
        self.assertEqual(first["action"], "dispatch")
        self.assertEqual(self.admission.acquire("race", snapshot(), now=100, coverage_reserve=0)["action"], "wait")

    def test_coverage_reservation_prevents_race(self):
        self.assertEqual(self.admission.acquire("race", snapshot(), now=100, coverage_reserve=1)["action"], "wait")

    def test_timeout_is_not_release_until_terminal_confirmed(self):
        first = self.admission.acquire("race", snapshot(), now=100, coverage_reserve=0)
        claim = first["claim"]
        self.assertTrue(self.admission.attach_worker(claim, "run-42"))
        self.assertEqual(self.admission.expire(now=400), [(claim, "run-42")])
        self.assertFalse(self.admission.release(claim, proof="verified_terminal", worker="other"))
        self.assertFalse(self.admission.release(claim, proof="definitely_not_dispatched"))
        self.assertEqual(self.admission.acquire("race", snapshot(), now=100, coverage_reserve=0)["action"], "wait")
        self.assertTrue(self.admission.release(claim, proof="verified_terminal", worker="run-42"))
        self.assertEqual(self.admission.acquire("race", snapshot(), now=100, coverage_reserve=0)["action"], "dispatch")

    def test_late_dispatch_response_after_timeout_is_retained(self):
        claim = self.admission.acquire("race", snapshot(), now=100, coverage_reserve=0)["claim"]
        self.admission.expire(now=400)
        self.assertTrue(self.admission.attach_worker(claim, "late-worker"))
        self.assertFalse(self.admission.release(claim, proof="definitely_not_dispatched"))
        self.assertTrue(self.admission.release(claim, proof="verified_terminal", worker="late-worker"))

    def test_invalid_snapshot_fails_closed(self):
        for data, now in ((snapshot(), 161), ({"complete": False, "captured_at": 100, "nodes": []}, 100)):
            self.assertEqual(self.admission.acquire("race", data, now=now)["action"], "wait")

    def test_unavailable_site_cannot_receive_claim_but_healthy_site_can(self):
        data = snapshot()
        data['nodes'] = [row for row in data['nodes'] if row['site'] == 'jed']
        data['site_status'] = {site: ('verified' if site == 'jed' else 'unavailable')
                               for site in ('jed', 'mty', 'mnl2', 'ruh')}
        result = self.admission.acquire('race', data, now=100, coverage_reserve=0)
        self.assertEqual(result['action'], 'dispatch')
        self.assertEqual(result['pool'], 'cs-jed-nc-n0-v1')
        data['site_status']['mty'] = 'verified'
        self.assertEqual(self.admission.acquire('coverage', data, now=100)['action'], 'wait')

    def test_three_pr_mixed_requests_in_separate_processes(self):
        data = snapshot()
        for node in data["nodes"]:
            node.update(cpu_m=42000, memory_gib=84, pods=8, race_pool_free=2,
                        coverage_pool_free=6, coverage_disk_slots=6, race_disk_free_gib=180)
        inputs = [(self.admission.path, kind, data) for kind in ["coverage"] * 6 + ["race"] * 3]
        with ProcessPoolExecutor(max_workers=9) as pool:
            results = list(pool.map(reserve_in_process, inputs))
        self.assertEqual(sum(r["action"] == "dispatch" for r in results), 9)
        self.assertEqual(len({r["claim"] for r in results}), 9)


if __name__ == "__main__":
    unittest.main()
