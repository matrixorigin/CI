import unittest

from race_capacity_plan import select


def row(site="jed", **overrides):
    result = dict(site=site, pool=f"cs-{site}-nc-n0-v1", verified=True,
                  free_cpu_m=14000, free_memory_gib=28, work_free_gib=80,
                  pool_remaining=2, coverage_after=3)
    result.update(overrides)
    return result


class PlanTest(unittest.TestCase):
    def plan(self, candidates, **kwargs):
        return select({"captured_at": 100, "complete": True, "candidates": candidates},
                      now=kwargs.pop("now", 100), lease_held=kwargs.pop("lease_held", True), **kwargs)

    def test_selects_most_coverage_headroom(self):
        self.assertEqual(self.plan([row(), row("mty", coverage_after=4)])["site"], "mty")

    def test_no_unleased_admission(self):
        self.assertEqual(self.plan([row()], lease_held=False)["reason"], "admission_lease_required")

    def test_stale_and_future_snapshots_wait(self):
        for now in (99, 161):
            self.assertEqual(self.plan([row()], now=now)["reason"], "stale_snapshot")

    def test_fails_closed_for_insufficient_or_invalid_resources(self):
        for changes in ({"free_cpu_m": 6999}, {"free_memory_gib": 13.99},
                        {"work_free_gib": 59.99}, {"pool_remaining": 0},
                        {"coverage_after": 1}, {"verified": False},
                        {"coverage_after": float("nan")}, {"pool": "shared"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.plan([row(**changes)])["action"], "wait")

    def test_incomplete_snapshot_waits(self):
        self.assertEqual(select({"captured_at": 100, "complete": False, "candidates": [row()]},
                                now=100, lease_held=True)["action"], "wait")


if __name__ == "__main__":
    unittest.main()
