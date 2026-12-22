import json
import os
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, call, patch

from race_pr_controller import Controller, api, expected_run, require_context
from race_pr_gate import retry_read
from test_race_admission import snapshot
from test_race_pr_gate import fixture


class ControllerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.context = dict(parent=123, attempt=1, pr=456, base='main', head='a' * 40,
                            source='matrixorigin/matrixone', parent_sha='b' * 40)
        self.controller = Controller(context=self.context, capacity=lambda: {},
                                     state_path=Path(temporary.name) / 'state.json')
        self.controller.live_pr = lambda: None

    def test_controller_uses_coverage_admission_and_the_fork_head_on_drafts(self):
        ticket, _, parent, pr, _ = fixture()
        pr.update(draft=True, updated_at=ticket['pushed_at'])
        source = 'developer/matrixone'
        pr['head']['repo']['full_name'] = source
        parent['head_repository'] = dict(full_name=source)
        event = self.controller.path.parent / 'event.json'
        event.write_text(json.dumps(dict(pull_request=pr)))
        env = dict(GITHUB_EVENT_PATH=str(event), GITHUB_REPOSITORY='matrixorigin/matrixone',
                   GITHUB_RUN_ID='123', GITHUB_RUN_ATTEMPT='1', GITHUB_EVENT_NAME='pull_request_target',
                   GITHUB_SHA=ticket['parent_sha'], ADMITTED_HEAD=ticket['head'], ADMITTED_SOURCE=source)
        with patch.dict(os.environ, env, clear=True), patch('race_pr_controller.api',
                side_effect={'/pulls/456': pr, '/actions/runs/123': parent}.__getitem__):
            context = require_context()
            self.assertEqual((context['head'], context['parent_sha']), (ticket['head'], ticket['parent_sha']))
            for key in ['ADMITTED_HEAD', 'ADMITTED_SOURCE']:
                with patch.dict(os.environ, {key: 'stale'}), self.assertRaises(ValueError):
                    require_context()
            parent['head_sha'] = ticket['parent_sha']
            with self.assertRaises(ValueError):
                require_context()

    def test_only_race_node_is_not_consumed_by_coverage(self):
        data = snapshot(jed_cpu=8000, jed_mem=14)
        data['captured_at'] = time.time()
        data['nodes'][0].update(pods=1, coverage_pool_free=1, coverage_disk_slots=1)
        for row in data['nodes'][1:]:
            row.update(cpu_m=7000, memory_gib=14, pods=1, coverage_pool_free=1, coverage_disk_slots=1)
        data['nodes'].append(dict(data['nodes'][1], site='jed', node='mo-standard-1'))
        self.controller.capacity = lambda: data
        with patch('race_pr_controller.time.sleep', side_effect=AssertionError('feasible snapshot')):
            plans = self.controller.book()
        self.assertEqual(plans[2]['pool'], 'cs-jed-nc-n0-v1')
        self.assertEqual([p['group'] for p in plans], [0, 1, 0])
        self.assertEqual([self.controller.admission.acquire('coverage', data)['action'] for _ in range(3)],
                         ['dispatch', 'dispatch', 'wait'])
        data['nodes'].pop()
        self.controller.admission.claims.clear()
        with patch('race_pr_controller.time.sleep', side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.controller.book()
        self.assertFalse(self.controller.admission.claims)

    def test_partial_local_selection_is_released_before_retry(self):
        class Admission:
            def __init__(self):
                self.calls = 0
                self.released = []

            def acquire(self, kind, snapshot, **kwargs):
                self.calls += 1
                if self.calls == 3:
                    return {'action': 'wait', 'reason': 'coverage_capacity'}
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
    def run_metadata(run_id, nonce, status='in_progress', conclusion=None):
        return dict(id=run_id, repository={'full_name': 'matrixorigin/matrixone'},
                    path='.github/workflows/coverage-standby-worker.yaml', event='workflow_dispatch',
                    head_branch='main', head_sha='c' * 40, run_attempt=1, status=status,
                    conclusion=conclusion, display_title='SHARED-PR-' + nonce)

    def test_dispatch_uses_the_returned_run_id_without_scanning_history(self):
        self.controller.revision = lambda: 'c' * 40
        self.controller.api = Mock(side_effect=[
            {'workflow_run_id': 99}, urllib.error.HTTPError('url', 404, 'indexing', {}, None),
            self.run_metadata(99, 'abc')])
        plan = dict(kind='race', pool='cs-jed-nc-n0-v1', claim='claim-99',
                    generation=1, group=0, ticket='race')
        with patch('race_pr_controller.uuid.uuid4', return_value=Mock(hex='abc')), \
                patch('race_pr_controller.time.sleep'):
            self.assertEqual(self.controller.dispatch(plan)['id'], 99)
        calls = self.controller.api.call_args_list
        self.assertTrue(calls[0].args[1]['return_run_details'])
        self.assertEqual(calls[1:], [call('/actions/runs/99')] * 2)

    def test_bounded_read_retry_does_not_repeat_posts_or_permission_failures(self):
        def error(code, **headers):
            return urllib.error.HTTPError('url', code, 'failed', headers, None)
        with patch('race_pr_gate.time.sleep') as sleep:
            read = Mock(side_effect=[error(429, **{'Retry-After': '13'}), error(503), {'ok': True}])
            self.assertEqual(retry_read(read), {'ok': True})
            self.assertEqual(sleep.call_args_list, [call(13), call(4)])
            for exc in (error(403), error(429, **{'Retry-After': '300'})):
                read = Mock(side_effect=exc)
                with self.assertRaises(urllib.error.HTTPError):
                    retry_read(read)
                read.assert_called_once()
            read = Mock(side_effect=TimeoutError)
            with self.assertRaises(TimeoutError):
                retry_read(read)
            self.assertEqual(read.call_count, 4)
            with patch.dict(os.environ, ACTIONS_TOKEN='fixture'), \
                    patch('urllib.request.urlopen', side_effect=TimeoutError) as post:
                with self.assertRaises(TimeoutError):
                    api('/dispatches', {'ref': 'main'})
                post.assert_called_once()

    def test_wait_keeps_exact_attempt_results_and_remembers_early_failure(self):
        children = [dict(id=i, nonce=str(i), revision='c' * 40) for i in (1, 2, 3)]
        self.controller.state = dict(children=children, selected=['1', '2', '3'])
        for conclusion in ('success', 'failure', 'cancelled'):
            self.controller.api = Mock(side_effect=[
                self.run_metadata(1, '1', 'completed', conclusion),
                self.run_metadata(2, '2', 'completed', 'success'),
                self.run_metadata(3, '3'), self.run_metadata(3, '3'),
                self.run_metadata(3, '3', 'completed', 'success')])
            with patch('race_pr_controller.time.sleep') as sleep:
                if conclusion == 'success':
                    self.controller.wait_terminal()
                else:
                    with self.assertRaisesRegex(RuntimeError, 'failed: 1'):
                        self.controller.wait_terminal()
                self.assertEqual(sleep.call_args_list, [call(15), call(30)])
            self.assertEqual(self.controller.api.call_args_list,
                             [call(f'/actions/runs/{i}/attempts/1') for i in (1, 2, 3, 3, 3)])
        self.controller.api = Mock(return_value=dict(self.run_metadata(1, '1'), run_attempt=2))
        with self.assertRaises(ValueError):
            self.controller.wait_terminal()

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
