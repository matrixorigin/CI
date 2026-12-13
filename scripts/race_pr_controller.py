"""Trusted per-PR controller for Coverage(2)+Race(1) best-effort placement.

It uses a verified four-site capacity snapshot and job-local state, not a
cross-PR reservation. Concurrent PRs may choose the same pool; ARC queues
them. Workers run no PR code until an exact-run grant is published.
"""
import hashlib
import hmac
import json
import os
from pathlib import Path
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from race_admission import Admission
from race_pr_capacity import SITES, snapshot
from race_pr_gate import retry_read, validate_parent

API = 'https://api.github.com/repos/matrixorigin/matrixone'
WORKFLOW = '.github/workflows/coverage-standby-worker.yaml'
DISPATCH_REF = 'main'  # Trusted worker definition, independent of the PR base.
ASSIGNMENT_SECONDS = 900
SWITCH_SECONDS = 180
TERMINAL_SECONDS = 19200


def api(path, data=None):
    request = urllib.request.Request(API + path,
        data=None if data is None else json.dumps(data, separators=(',', ':')).encode(),
        headers={'Authorization': 'Bearer ' + os.environ['ACTIONS_TOKEN'],
                 'Accept': 'application/vnd.github+json', 'Content-Type': 'application/json'})
    def send():
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError('GitHub API response too large')
        return json.loads(raw) if raw else {}
    return retry_read(send) if data is None else send()


def require_context():
    if os.environ['GITHUB_REPOSITORY'] != 'matrixorigin/matrixone' or os.environ['GITHUB_EVENT_NAME'] != 'pull_request_target':
        raise ValueError('shared controller requires a trusted MatrixOne PR event')
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
    pr = event['pull_request']
    base = pr['base']['ref']
    if (base not in ('main', '4.2-dev') or
            os.environ.get('ADMITTED_HEAD') != pr['head']['sha'] or
            os.environ.get('ADMITTED_SOURCE') != pr['head']['repo']['full_name']):
        raise ValueError('shared UT requires the exact Coverage-admitted PR head')
    context = dict(parent=int(os.environ['GITHUB_RUN_ID']), attempt=int(os.environ['GITHUB_RUN_ATTEMPT']),
                   parent_sha=os.environ['GITHUB_SHA'], pr=int(pr['number']), base=base,
                   head=pr['head']['sha'], source=pr['head']['repo']['full_name'],
                   pushed_at=pr['head']['repo'].get('pushed_at') or pr['updated_at'])
    live = api('/pulls/' + str(pr['number']))
    parent = api('/actions/runs/' + os.environ['GITHUB_RUN_ID'])
    validate_parent(context, parent, live)
    return context


def configs():
    result = {site: os.environ.get('CS_COVERAGE_CAPACITY_KUBECONFIG_' + site.upper(), '') for site in SITES}
    if any(not value for value in result.values()):
        raise ValueError('all four read-only capacity kubeconfigs are required')
    return result


def expected_run(run, nonce, base, revision):
    expected = {key: run[key] for key in
                ('id', 'repository', 'path', 'event', 'head_branch', 'head_sha', 'run_attempt', 'display_title')}
    if (expected['repository'].get('full_name') != 'matrixorigin/matrixone' or
            expected['path'] != WORKFLOW or expected['event'] != 'workflow_dispatch' or
            expected['head_branch'] != base or expected['head_sha'] != revision or
            expected['run_attempt'] != 1 or expected['display_title'] != 'SHARED-PR-' + nonce):
        raise ValueError('dispatched worker identity mismatch')
    return expected


class Controller:
    def __init__(self, *, context=None, admission=None, capacity=None, api_call=api, state_path=None):
        self.context = context if context is not None else require_context()
        self.capacity = capacity if capacity is not None else lambda: snapshot(configs())
        self.api = api_call
        self.path = (Path(state_path) if state_path is not None else Path(os.environ['RUNNER_TEMP']) /
                     f"shared-pr-{self.context['parent']}-{self.context['attempt']}.json")
        self.admission = admission if admission is not None else Admission()
        self.state = (json.loads(self.path.read_text()) if self.path.exists() else
                      {'children': [], 'selected': []})

    def save(self):
        self.path.write_text(json.dumps(self.state, sort_keys=True))

    def live_pr(self):
        pr = self.api('/pulls/' + str(self.context['pr']))
        if (pr.get('state') != 'open' or pr.get('base', {}).get('ref') != self.context['base'] or
                pr.get('head', {}).get('sha') != self.context['head'] or
                pr.get('head', {}).get('repo', {}).get('full_name') != self.context['source']):
            raise ValueError('PR changed during admission')

    def revision(self):
        return self.api('/git/ref/heads/' + DISPATCH_REF)['object']['sha']

    def book(self):
        identifier = f"pr-{self.context['pr']}-parent-{self.context['parent']}-{self.context['attempt']}"
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            self.live_pr()
            current = self.capacity()
            now = time.time()
            chosen = []
            reason = 'no_capacity'
            # Race has fewer eligible pools. Maximize the remaining Coverage
            # slots and require two for this PR plus the two spare slots.
            for kind in ('race', 'coverage', 'coverage'):
                result = self.admission.acquire(kind, current, now=now, coverage_reserve=4)
                if result['action'] != 'dispatch':
                    reason = result['reason']
                    break
                chosen.append(dict(kind=kind, pool=result['pool'], claim=result['claim']))
            if len(chosen) == 3:
                chosen.append(chosen.pop(0))  # Stable dispatch order: groups 0, 1, then Race.
                for number, item in enumerate(chosen):
                    item.update(ticket=identifier + '-' + ('coverage-' + str(number) if number < 2 else 'race'),
                                generation=1, group=number if number < 2 else 0)
                return chosen
            for item in chosen:
                if not self.admission.release_unused(item['claim']):
                    raise RuntimeError('failed to release unused local selection')
            print('SHARED_PR_WAIT reason=' + reason, flush=True)
            time.sleep(15)
        raise TimeoutError('four sites had no complete PR capacity for 10 minutes')

    def _runs(self, branch):
        for page in range(1, 11):
            path = '/actions/workflows/coverage-standby-worker.yaml/runs?' + urllib.parse.urlencode(
                {'branch': branch, 'event': 'workflow_dispatch', 'per_page': 100, 'page': page})
            runs = self.api(path)['workflow_runs']
            yield from runs
            if len(runs) < 100:
                break

    def find_run(self, nonce, revision, branch=DISPATCH_REF):
        matches = [r for r in self._runs(branch) if
                   r.get('display_title') == 'SHARED-PR-' + nonce and r.get('head_sha') == revision]
        if len(matches) > 1:
            raise RuntimeError('ambiguous worker dispatch; no grant will be published')
        return matches[0] if matches else None

    def dispatch(self, plan):
        self.live_pr()
        revision = self.revision()
        nonce = uuid.uuid4().hex
        ticket = dict(self.context, revision=revision, nonce=nonce, claim=plan['claim'],
                      generation=plan['generation'], kind=plan['kind'], label=plan['pool'],
                      group=plan['group'], shared=True, isolated=False)
        # A failed/ambiguous POST is never retried. If this controller dies
        # before publishing the exact-run grant, the worker cannot run PR code.
        response = {}
        try:
            response = self.api('/actions/workflows/coverage-standby-worker.yaml/dispatches',
                                {'ref': DISPATCH_REF, 'return_run_details': True,
                                 'inputs': {'ticket': json.dumps(ticket), 'pool': 'cs'}})
        except Exception as error:
            print('SHARED_PR_DISPATCH outcome=unknown nonce=' + nonce + ' error=' + type(error).__name__, flush=True)
        run_id = response.get('workflow_run_id')
        if run_id is not None and (type(run_id) is not int or run_id <= 0):
            raise ValueError('invalid dispatch run ID')
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if run_id is None:
                run = self.find_run(nonce, revision)
            else:
                try:
                    run = self.api('/actions/runs/' + str(run_id))
                except urllib.error.HTTPError as error:
                    if error.code != 404:
                        raise
                    error.close()
                    run = None  # A newly returned run can still be indexing.
                if run and run.get('id') != run_id:
                    raise ValueError('dispatch returned a different worker')
            if run:
                expected = expected_run(run, nonce, DISPATCH_REF, revision)
                child = dict(plan, id=run['id'], nonce=nonce, revision=revision,
                             expected=expected, dispatched_at=time.time())
                self.state['children'].append(child)
                self.save()
                print('SHARED_PR_DISPATCH kind=' + plan['kind'] + ' run=' + str(run['id']) +
                      ' pool=' + plan['pool'], flush=True)
                return child
            time.sleep(3)
        raise RuntimeError('worker dispatch unresolved; no worker was granted PR checkout')

    def observation(self, child):
        run = self.api('/actions/runs/' + str(child['id']))
        expected_run(run, child['nonce'], DISPATCH_REF, child['revision'])
        jobs = self.api('/actions/runs/' + str(child['id']) + '/jobs?per_page=100')['jobs']
        leaf = ('Coverage reservation CS group ' + str(child['group']) if child['kind'] == 'coverage'
                else 'UT Test on Ubuntu/x86')
        found = [job for job in jobs if job['name'].endswith(leaf) and job['status'] != 'completed']
        if len(found) != 1:
            return run, None
        job = found[0]
        return run, dict(worker=str(child['id']), status=job['status'], runner_id=job.get('runner_id'),
                         runner_name=job.get('runner_name'), observed_at=time.time())

    def assign(self):
        chosen = {}
        deadline = time.monotonic() + ASSIGNMENT_SECONDS
        while time.monotonic() < deadline and len(chosen) < 3:
            self.live_pr()
            for child in list(self.state['children']):
                logical = child['ticket']
                if logical in chosen or child.get('superseded'):
                    continue
                run, seen = self.observation(child)
                if run['status'] == 'completed':
                    raise RuntimeError('worker ended before grant; no PR checkout authorized')
                if seen and (seen['runner_id'] or seen['runner_name']):
                    if not seen['runner_name'] or not seen['runner_name'].startswith(child['pool'] + '-'):
                        raise RuntimeError('assigned runner does not match selected pool')
                    chosen[logical] = child
                    continue
                if (seen and seen['status'] == 'queued' and
                        time.time() - child['dispatched_at'] >= SWITCH_SECONDS and
                        time.time() >= child.get('next_handoff_at', 0)):
                    fresh = self.capacity()
                    refreshed_run, seen = self.observation(child)
                    if (refreshed_run['status'] == 'completed' or seen is None or
                            seen['status'] != 'queued' or seen['runner_id'] or seen['runner_name']):
                        continue
                    now = time.time()
                    result = self.admission.acquire(child['kind'], fresh, now=now, coverage_reserve=2,
                                                    exclude_sites=(child['pool'].split('-')[1],))
                    child['next_handoff_at'] = time.time() + 30
                    self.save()
                    if result['action'] == 'dispatch':
                        replacement = dict(kind=child['kind'], pool=result['pool'],
                            claim=result['claim'], generation=child['generation'] + 1,
                            ticket=logical, group=child['group'])
                        child['superseded'] = True
                        self.save()
                        self.dispatch(replacement)
                        print('SHARED_PR_HANDOFF old=' + str(child['id']) + ' no_cancel=true', flush=True)
            if len(chosen) < 3:
                time.sleep(5)
        if len(chosen) != 3:
            raise TimeoutError('not all three workers acquired a verified runner')
        self.state['selected'] = [c['nonce'] for c in chosen.values()]
        self.save()
        return list(chosen.values())

    def grants(self, selected):
        signing_key = os.environ.get('CS_SHARED_ADMISSION_GRANT_KEY', '')
        if len(signing_key) < 32:
            raise ValueError('shared worker signing key is not provisioned')
        body = {key: self.context[key] for key in ('parent', 'attempt', 'pr', 'base', 'head',
                                                   'source', 'parent_sha')}
        body['workers'] = [dict(id=c['id'], nonce=c['nonce'], claim=c['claim'],
                                generation=c['generation'], kind=c['kind'], label=c['pool'])
                           for c in selected]
        payload = json.dumps(body, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        body['signature'] = hmac.new(signing_key.encode(), payload, hashlib.sha256).hexdigest()
        Path('grants.json').write_text(json.dumps(body, sort_keys=True))
        output = os.environ.get('GITHUB_OUTPUT')
        if output:
            with open(output, 'a') as stream:
                for group in (0, 1):
                    run, = [c for c in selected if c['kind'] == 'coverage' and c['group'] == group]
                    stream.write(f'group{group}_child={run["id"]}\n')
        print('SHARED_PR_GRANTED coverage=2 race=1', flush=True)

    def select(self):
        plans = self.book()
        for plan in plans:
            self.dispatch(plan)
        self.grants(self.assign())

    def wait_terminal(self):
        selected = [c for c in self.state['children'] if c['nonce'] in self.state['selected']]
        if len(selected) != 3:
            raise RuntimeError('exactly three granted workers required')
        pending = {child['id']: child for child in selected}
        if len(pending) != 3:
            raise RuntimeError('three distinct worker IDs required')
        deadline = time.monotonic() + TERMINAL_SECONDS
        delay = 15
        failed = []
        while time.monotonic() < deadline:
            for run_id, child in list(pending.items()):
                run = self.api(f'/actions/runs/{run_id}/attempts/1')
                expected_run(run, child['nonce'], DISPATCH_REF, child['revision'])
                if run['id'] != run_id:
                    raise ValueError('unexpected worker result')
                if run['status'] == 'completed':
                    del pending[run_id]
                    if run['conclusion'] != 'success':
                        failed.append(str(run_id))
            if not pending:
                if failed:
                    raise RuntimeError('shared UT workers failed: ' + ', '.join(failed))
                print('SHARED_PR_RESULT all_three_success=true', flush=True)
                return
            time.sleep(min(delay, max(0, deadline - time.monotonic())))
            delay = min(90, delay * 2)
        raise TimeoutError('shared UT workers exceeded controller wait budget')


def main():
    import sys
    controller = Controller()
    if sys.argv[1] == 'select':
        controller.select()
    elif sys.argv[1] == 'wait':
        controller.wait_terminal()
    else:
        raise ValueError('unknown controller command')


if __name__ == '__main__':
    main()
