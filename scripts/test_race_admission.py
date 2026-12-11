import unittest

from race_admission import Admission


def snapshot(*, jed_cpu=7000, jed_mem=14):
    nodes = []
    for site in ('jed', 'mty', 'mnl2', 'ruh'):
        enabled = site == 'jed'
        nodes.append(dict(site=site, node='mo-standard-0', verified=True,
                          cpu_m=jed_cpu if enabled else 0, memory_gib=jed_mem if enabled else 0,
                          pods=2 if enabled else 0, race_pool_free=1 if enabled else 0,
                          coverage_pool_free=2 if enabled else 0, coverage_disk_slots=2 if enabled else 0,
                          race_disk_free_gib=80 if enabled else 0,
                          coverage_cpu_m=7000, coverage_memory_gib=12))
    return {'complete': True, 'captured_at': 100, 'nodes': nodes}


class AdmissionTest(unittest.TestCase):
    def setUp(self):
        self.admission = Admission()

    def test_coverage_and_race_account_for_the_same_local_resources(self):
        first = self.admission.acquire('coverage', snapshot(), now=100)
        self.assertEqual(first['action'], 'dispatch')
        self.assertEqual(self.admission.acquire('race', snapshot(), now=100, coverage_reserve=0)['action'], 'wait')
        self.assertTrue(self.admission.release_unused(first['claim']))
        self.assertEqual(self.admission.acquire('race', snapshot(), now=100, coverage_reserve=0)['action'], 'dispatch')

    def test_leave_coverage_headroom_before_race(self):
        self.assertEqual(self.admission.acquire('race', snapshot(), now=100, coverage_reserve=1)['action'], 'wait')

    def test_stale_or_incomplete_snapshot_fails_closed(self):
        for data, now in ((snapshot(), 161), ({'complete': False, 'captured_at': 100, 'nodes': []}, 100)):
            self.assertEqual(self.admission.acquire('race', data, now=now)['action'], 'wait')

    def test_unavailable_site_is_excluded(self):
        data = snapshot()
        data['nodes'] = [row for row in data['nodes'] if row['site'] == 'jed']
        data['site_status'] = {site: ('verified' if site == 'jed' else 'unavailable')
                               for site in ('jed', 'mty', 'mnl2', 'ruh')}
        result = self.admission.acquire('race', data, now=100, coverage_reserve=0)
        self.assertEqual(result['pool'], 'cs-jed-nc-n0-v1')
        data['site_status']['mty'] = 'verified'
        self.assertEqual(self.admission.acquire('coverage', data, now=100)['action'], 'wait')

    def test_handoff_cannot_choose_excluded_site(self):
        data = snapshot()
        self.assertEqual(self.admission.acquire('race', data, now=100, coverage_reserve=0,
                                                exclude_sites=('jed',))['action'], 'wait')

    def test_pool_limit_is_respected_within_one_pr(self):
        data = snapshot(jed_cpu=28000, jed_mem=56)
        data['nodes'][0].update(race_pool_free=1, race_disk_free_gib=180, pods=4)
        self.assertEqual(self.admission.acquire('race', data, now=100, coverage_reserve=0)['action'], 'dispatch')
        self.assertEqual(self.admission.acquire('race', data, now=100, coverage_reserve=0)['action'], 'wait')


if __name__ == '__main__':
    unittest.main()
