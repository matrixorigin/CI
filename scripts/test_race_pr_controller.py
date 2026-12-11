import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from race_pr_controller import Controller, expected_run
from test_race_admission import snapshot


class ControllerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.context = dict(parent=123, attempt=1, pr=456, base='main', head='a' * 40,
                            source='matrixorigin/matrixone', parent_sha='b' * 40)
        self.controller = Controller(context=self.context, capacity=lambda: {},
                                     state_path=Path(temporary.name) / 'state.json')
        self.controller.live_pr = lambda: None

    def test_partial_local_selection_is_released_before_retry(self):
        class Admission:
            def __init__(self):
                self.calls = 0
                self.released = []

            def acquire(self, kind, snapshot, **kwargs):
                self.calls += 1
                if self.calls == 3:
                    return {'action': 'wait', 'reason': 'race_capacity'}
                return {'action': 'dispatch', 'claim': 'c' + str(self.calls), 'pool': 'pool-' + kind}

            def release_unused(self, claim):
                self.released.append(claim)
                return True

        admission = Admission()
        self.controller.admission = admission
        with patch('race_pr_controller.time.sleep', return_value=None):
            plans = self.controller.book()
        self.assertEqual(admission.released, ['c1', 'c2'])
        self.assertEqual([p['group'] for p in plans], [0, 1, 0])

    def test_one_pr_selects_three_pools_without_s3_credentials(self):
        data = snapshot()
        data['captured_at'] = time.time()
        for node in data['nodes']:
            node.update(cpu_m=42000, memory_gib=84, pods=8, race_pool_free=2,
                        coverage_pool_free=6, coverage_disk_slots=6, race_disk_free_gib=180)
        self.controller.capacity = lambda: data
        with patch.dict(os.environ, {}, clear=True):
            plans = self.controller.book()
        self.assertEqual([p['kind'] for p in plans],
                         ['coverage', 'coverage', 'race'])

    def test_worker_identity_rejects_wrong_revision_or_title(self):
        run = dict(id=99, repository={'full_name': 'matrixorigin/matrixone'},
                   path='.github/workflows/coverage-standby-worker.yaml', event='workflow_dispatch',
                   head_branch='main', head_sha='c' * 40, run_attempt=1,
                   display_title='SHARED-PR-1234abcd')
        self.assertEqual(expected_run(run, '1234abcd', 'main', 'c' * 40)['id'], 99)
        with self.assertRaises(ValueError):
            expected_run(dict(run, display_title='another-run'), '1234abcd', 'main', 'c' * 40)
        with self.assertRaises(ValueError):
            expected_run(run, '1234abcd', 'main', 'd' * 40)

    def test_ambiguous_dispatch_is_not_posted_twice(self):
        posts = []
        revision = 'c' * 40
        self.controller.revision = lambda: revision

        def api_call(path, data=None):
            posts.append(path)
            raise TimeoutError('lost dispatch response')

        self.controller.api = api_call
        self.controller.find_run = lambda nonce, sha: dict(
            id=99, repository={'full_name': 'matrixorigin/matrixone'},
            path='.github/workflows/coverage-standby-worker.yaml', event='workflow_dispatch',
            head_branch='main', head_sha=sha, run_attempt=1,
            display_title='SHARED-PR-' + nonce)
        plan = dict(kind='race', pool='cs-jed-nc-n0-v1', claim='claim-99',
                    generation=1, group=0, ticket='race')
        child = self.controller.dispatch(plan)
        self.assertEqual(posts, ['/actions/workflows/coverage-standby-worker.yaml/dispatches'])
        self.assertEqual(child['id'], 99)
        self.assertEqual(self.controller.state['children'][0]['id'], 99)

    @staticmethod
    def child(identifier, ticket, pool, *, kind='coverage', group=0):
        return dict(id=identifier, nonce='nonce-' + str(identifier), ticket=ticket, pool=pool,
                    kind=kind, group=group, claim='claim-' + str(identifier), generation=1,
                    dispatched_at=time.time() - 200)

    def test_queued_job_with_runner_identity_is_not_switched(self):
        children = [self.child(1, 'cov-0', 'cs-jed-nc-n0-pr-v1'),
                    self.child(2, 'cov-1', 'cs-mty-nc-n1-pr-v1', group=1),
                    self.child(3, 'race', 'cs-ruh-nc-n0-v1', kind='race')]
        self.controller.state['children'] = children
        self.controller.capacity = lambda: self.fail('assigned worker must not trigger a fresh capacity read')

        def observe(child):
            return ({'status': 'in_progress'},
                    dict(status='queued', runner_id=child['id'],
                         runner_name=child['pool'] + '-abc-runner-def'))

        self.controller.observation = observe
        selected = self.controller.assign()
        self.assertEqual({c['id'] for c in selected}, {1, 2, 3})
        self.assertFalse(any(c.get('superseded') for c in children))

    def test_runner_identity_appearing_on_second_read_prevents_handoff(self):
        children = [self.child(1, 'cov-0', 'cs-jed-nc-n0-pr-v1'),
                    self.child(2, 'cov-1', 'cs-mty-nc-n1-pr-v1', group=1),
                    self.child(3, 'race', 'cs-ruh-nc-n0-v1', kind='race')]
        self.controller.state['children'] = children
        reads = 0

        def observe(child):
            nonlocal reads
            if child['id'] == 3:
                reads += 1
                if reads == 1:
                    return {'status': 'in_progress'}, dict(status='queued', runner_id=None, runner_name=None)
            return ({'status': 'in_progress'},
                    dict(status='queued', runner_id=child['id'],
                         runner_name=child['pool'] + '-abc-runner-def'))

        self.controller.observation = observe
        self.controller.capacity = lambda: {'captured_at': time.time()}
        self.controller.admission.acquire = lambda *args, **kwargs: self.fail('must not switch an assigned worker')
        with patch('race_pr_controller.time.sleep', return_value=None):
            selected = self.controller.assign()
        self.assertEqual({c['id'] for c in selected}, {1, 2, 3})
        self.assertFalse(children[2].get('superseded'))

    def test_unassigned_timeout_switches_site_without_cancelling_old_worker(self):
        children = [self.child(1, 'cov-0', 'cs-jed-nc-n0-pr-v1'),
                    self.child(2, 'cov-1', 'cs-mty-nc-n1-pr-v1', group=1),
                    self.child(3, 'race', 'cs-ruh-nc-n0-v1', kind='race')]
        self.controller.state['children'] = children

        class Admission:
            def acquire(self, kind, snapshot, *, exclude_sites, **kwargs):
                assert kind == 'race' and exclude_sites == ('ruh',)
                return {'action': 'dispatch', 'pool': 'cs-mnl2-nc-n0-v1', 'claim': 'replacement'}

        self.controller.admission = Admission()
        self.controller.capacity = lambda: {'captured_at': time.time()}

        def observe(child):
            if child['id'] == 3:
                return {'status': 'in_progress'}, dict(status='queued', runner_id=None, runner_name=None)
            return ({'status': 'in_progress'},
                    dict(status='queued', runner_id=child['id'],
                         runner_name=child['pool'] + '-abc-runner-def'))

        def dispatch(plan):
            self.controller.state['children'].append(dict(plan, id=4, nonce='nonce-4',
                                                          dispatched_at=time.time()))

        self.controller.observation = observe
        self.controller.dispatch = dispatch
        with patch('race_pr_controller.time.sleep', return_value=None):
            selected = self.controller.assign()
        self.assertEqual({c['id'] for c in selected}, {1, 2, 4})
        self.assertTrue(children[2]['superseded'])
        self.assertEqual(children[2]['id'], 3)  # Retained ungranted; never cancelled.


if __name__ == '__main__':
    unittest.main()
