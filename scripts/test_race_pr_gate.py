import hashlib
import hmac
import json
import os
import unittest
from unittest.mock import patch

from race_pr_gate import validate_grants, validate_parent, validate_ticket


def fixture():
    ticket = dict(shared=True, isolated=False, kind='race', base='main',
                  revision='a' * 40, parent=123, attempt=1, pr=456,
                  generation=1, head='b' * 40, parent_sha='c' * 40,
                  source='matrixorigin/matrixone', claim='claim-12345',
                  nonce='nonce-12345', pushed_at='2026-12-10T01:02:03Z',
                  label='cs-jed-nc-n0-v1')
    env = dict(GITHUB_REPOSITORY='matrixorigin/matrixone', GITHUB_EVENT_NAME='workflow_dispatch',
               GITHUB_ACTOR='github-actions[bot]', GITHUB_RUN_ATTEMPT='1',
               GITHUB_REF='refs/heads/main', GITHUB_SHA='a' * 40,
               CS_RACE_RUNNER='cs-jed-nc-n0-v1', RUNNER_NAME='cs-jed-nc-n0-v1-abc-runner-123',
               RACE_SOURCE='matrixorigin/matrixone', RACE_HEAD='b' * 40)
    parent = dict(id=123, event='pull_request_target', path='.github/workflows/entrypoint.yaml',
                  head_branch='feature/check', head_sha=ticket['head'],
                  head_repository={'full_name': ticket['source']}, run_attempt=1, status='in_progress',
                  repository=dict(full_name='matrixorigin/matrixone'))
    pr = dict(number=456, state='open', base=dict(ref='main'),
              head=dict(sha='b' * 40, ref='feature/check', repo=dict(full_name='matrixorigin/matrixone')))
    grants = dict(parent=123, attempt=1, pr=456, base='main', head='b' * 40,
                  source='matrixorigin/matrixone', parent_sha='c' * 40,
                  workers=[dict(id=789, nonce='nonce-12345', claim='claim-12345',
                                generation=1, kind='race', label='cs-jed-nc-n0-v1')])
    grants['signature'] = hmac.new(b'k' * 32, json.dumps(grants, sort_keys=True,
        separators=(',', ':')).encode(), hashlib.sha256).hexdigest()
    return ticket, env, parent, pr, grants


class ProductionGateTests(unittest.TestCase):
    def setUp(self):
        self.key = patch.dict(os.environ, CS_SHARED_ADMISSION_GRANT_KEY='k' * 32)
        self.key.start()

    def tearDown(self):
        self.key.stop()

    def test_exact_live_pr_and_grant(self):
        ticket, env, parent, pr, grants = fixture()
        self.assertIs(validate_ticket(ticket, env), ticket)
        validate_parent(ticket, parent, pr)
        validate_grants(ticket, grants, 789)

    def test_wrong_runner_source_and_rerun_rejected(self):
        ticket, env, _, _, _ = fixture()
        for key, value in (('RUNNER_NAME', 'cs-mty-nc-n0-v1-abc-runner-123'),
                           ('RACE_HEAD', 'd' * 40), ('GITHUB_RUN_ATTEMPT', '2')):
            changed = dict(env, **{key: value})
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_ticket(ticket, changed)

    def test_rest_parent_uses_fork_head_even_for_release_target(self):
        ticket, _, parent, pr, _ = fixture()
        ticket.update(source='developer/matrixone', base='4.2-dev')
        pr['head']['repo']['full_name'] = ticket['source']
        pr['base']['ref'] = ticket['base']
        parent['head_repository'] = dict(full_name=ticket['source'])
        validate_parent(ticket, parent, pr)
        for change in (dict(id=999), dict(head_branch=ticket['base']), dict(head_sha=ticket['parent_sha']),
                       dict(head_repository={'full_name': 'other/matrixone'}), dict(run_attempt=2),
                       dict(path='.github/workflows/another.yaml'), dict(conclusion='cancelled')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_parent(ticket, dict(parent, **change), pr)

    def test_stale_head_closed_parent_and_wrong_grant_rejected(self):
        ticket, _, parent, pr, grants = fixture()
        with self.assertRaises(ValueError):
            validate_parent(ticket, dict(parent, status='completed'), pr)
        with self.assertRaises(ValueError):
            validate_parent(ticket, parent, dict(pr, head=dict(pr['head'], sha='d' * 40)))
        with self.assertRaises(ValueError):
            validate_grants(ticket, grants, 790)
        with self.assertRaises(ValueError):
            validate_grants(ticket, dict(grants, workers=[dict(grants['workers'][0], kind='coverage')]), 789)

    def test_unsigned_or_tampered_parent_artifact_rejected(self):
        ticket, _, _, _, grants = fixture()
        with self.assertRaises(ValueError):
            validate_grants(ticket, dict(grants, signature='0' * 64), 789)
        with patch.dict(os.environ, CS_SHARED_ADMISSION_GRANT_KEY=''):
            with self.assertRaises(ValueError):
                validate_grants(ticket, grants, 789)

    def test_isolated_ticket_never_runs_real_ut(self):
        ticket, env, _, _, _ = fixture()
        with self.assertRaises(ValueError):
            validate_ticket(dict(ticket, isolated=True), env)

    def test_exact_coverage_group_uses_same_signed_grant(self):
        ticket, env, parent, pr, grants = fixture()
        ticket.update(kind='coverage', group=1, label='cs-jed-nc-n1-pr-v1')
        env.update(SHARED_RUNNER_LABEL=ticket['label'],
                   RUNNER_NAME=ticket['label'] + '-abc-runner-123')
        worker = dict(grants['workers'][0], kind='coverage', label=ticket['label'])
        grants['workers'] = [worker]
        unsigned = {k: v for k, v in grants.items() if k != 'signature'}
        grants['signature'] = hmac.new(b'k' * 32, json.dumps(unsigned, sort_keys=True,
            separators=(',', ':')).encode(), hashlib.sha256).hexdigest()
        validate_ticket(ticket, env)
        validate_parent(ticket, parent, pr)
        validate_grants(ticket, grants, 789)


if __name__ == '__main__':
    unittest.main()
