"""Trusted PR controller for one shared Coverage(2)+Race(1) admission.

Only this process holds Kubernetes and CAS credentials. Every dispatch is
journaled before POST; ambiguous POST outcomes retain their capacity claim.
Workers run no PR code until a signed exact-run grant is published.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
import os
from pathlib import Path
import time
import urllib.parse
import urllib.request
import uuid

from race_failover import prepare_handoff
from race_fencing import Fence
from race_pr_capacity import SITES, snapshot
from race_pr_journal import DispatchJournal
from race_reaper import release_terminal
from race_s3_cas import PRODUCTION_LEDGER_KEY, S3CAS
from race_shared_admission import SharedAdmission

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
    with urllib.request.urlopen(request, timeout=20) as response:
        raw = response.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError('GitHub API response too large')
    return json.loads(raw) if raw else {}


def require_context():
    if os.environ['GITHUB_REPOSITORY'] != 'matrixorigin/matrixone' or os.environ['GITHUB_EVENT_NAME'] != 'pull_request_target':
        raise ValueError('shared controller requires a trusted MatrixOne PR event')
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
    pr = event['pull_request']
    base = pr['base']['ref']
    if base not in ('main', '4.2-dev') or pr.get('draft') is True:
        raise ValueError('PR base or draft state not eligible')
    live = api('/pulls/' + str(pr['number']))
    if (live.get('state') != 'open' or live.get('base', {}).get('ref') != base or
            live.get('head', {}).get('sha') != pr['head']['sha'] or
            live.get('head', {}).get('repo', {}).get('full_name') != pr['head']['repo']['full_name']):
        raise ValueError('PR changed before shared reservation')
    parent = api('/actions/runs/' + os.environ['GITHUB_RUN_ID'])
    if (parent.get('event') != 'pull_request_target' or parent.get('path') != '.github/workflows/entrypoint.yaml' or
            parent.get('head_sha') != os.environ['GITHUB_SHA'] or
            parent.get('run_attempt') != int(os.environ['GITHUB_RUN_ATTEMPT']) or
            parent.get('status') == 'completed'):
        raise ValueError('parent run identity changed')
    return dict(parent=int(os.environ['GITHUB_RUN_ID']), attempt=int(os.environ['GITHUB_RUN_ATTEMPT']),
                parent_sha=os.environ['GITHUB_SHA'], pr=int(pr['number']), base=base,
                head=pr['head']['sha'], source=pr['head']['repo']['full_name'],
                pushed_at=pr['head']['repo'].get('pushed_at') or pr['updated_at'])


def backend():
    names = ('ENDPOINT', 'BUCKET', 'REGION', 'ACCESS_KEY', 'SECRET_KEY')
    values = {name: os.environ.get('CS_SHARED_ADMISSION_' + name, '') for name in names}
    if any(not value for value in values.values()):
        raise ValueError('dedicated shared-admission S3 credentials are not provisioned')
    if len(os.environ.get('CS_SHARED_ADMISSION_GRANT_KEY', '')) < 32:
        raise ValueError('shared-admission signing key is not provisioned')
    return S3CAS(values['ENDPOINT'], values['BUCKET'], PRODUCTION_LEDGER_KEY, values['REGION'],
                 values['ACCESS_KEY'], values['SECRET_KEY'], scope='production')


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
    def __init__(self, *, context=None, store=None, capacity=None, api_call=api, state_path=None):
        self.context = context if context is not None else require_context()
        self.store = store if store is not None else backend()
        self.capacity = capacity if capacity is not None else lambda: snapshot(configs())
        self.api = api_call
        self.admission = SharedAdmission(self.store)
        self.fence = Fence(self.store)
        self.journal = DispatchJournal(self.store)
        self.path = Path(state_path) if state_path is not None else Path(os.environ['RUNNER_TEMP']) / 'shared-pr-controller.json'
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {'plans': [], 'children': [], 'selected': []}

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
        probe = 0
        while time.monotonic() < deadline:
            self.live_pr()
            current = self.capacity()
            now = time.time()
            probe += 1
            owner = dict(parent=self.context['parent'], attempt=self.context['attempt'], created_at=now)
            result = self.admission.acquire_bundle(identifier + '-bundle-' + str(probe), current, now=now,
                                                   coverage_reserve=2, owner=owner)
            if result['action'] == 'dispatch':
                for number, item in enumerate(result['plan']):
                    item.update(ticket=identifier + '-' + ('coverage-' + str(number) if number < 2 else 'race'),
                                generation=1, group=number if number < 2 else 0)
                    self.state['plans'].append(item)
                self.save()
                return
            print('SHARED_PR_WAIT reason=' + result['reason'], flush=True)
            time.sleep(15)
        raise TimeoutError('shared admission had no complete PR capacity for 10 minutes')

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
            raise RuntimeError('ambiguous worker dispatch; claim retained')
        return matches[0] if matches else None

    def dispatch(self, plan):
        self.live_pr()
        revision = self.revision()
        nonce = uuid.uuid4().hex
        ticket = dict(self.context, revision=revision, nonce=nonce, claim=plan['claim'],
                      generation=plan['generation'], kind=plan['kind'], label=plan['pool'],
                      group=plan['group'], shared=True, isolated=False)
        record = {key: ticket[key] for key in ('parent', 'attempt', 'pr', 'base', 'head', 'source',
                                                'claim', 'generation', 'kind', 'nonce')}
        record.update(ticket=plan['ticket'], pool=plan['pool'], created_at=time.time(),
                      revision=revision, dispatch_ref=DISPATCH_REF)
        self.fence.create('create-' + plan['ticket'], plan['ticket'], plan['claim'], plan['kind'])
        self.journal.record('intent-' + nonce, record)
        self.save()
        # A failed/ambiguous POST is never retried. The durable intent remains
        # visible to the reconciler, which searches for this exact nonce.
        try:
            self.api('/actions/workflows/coverage-standby-worker.yaml/dispatches',
                     {'ref': DISPATCH_REF, 'inputs': {'ticket': json.dumps(ticket), 'pool': 'cs'}})
        except Exception as error:
            print('SHARED_PR_DISPATCH outcome=unknown nonce=' + nonce + ' error=' + type(error).__name__, flush=True)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            run = self.find_run(nonce, revision)
            if run:
                expected = expected_run(run, nonce, DISPATCH_REF, revision)
                self.journal.attach('attach-' + nonce, plan['ticket'], plan['generation'], plan['claim'], expected)
                child = dict(plan, id=run['id'], nonce=nonce, revision=revision,
                             expected=expected, dispatched_at=time.time())
                self.state['children'].append(child)
                self.save()
                print('SHARED_PR_DISPATCH kind=' + plan['kind'] + ' run=' + str(run['id']) +
                      ' pool=' + plan['pool'], flush=True)
                return child
            time.sleep(3)
        raise RuntimeError('worker dispatch unresolved; claim retained for reconciliation')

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
                    raise RuntimeError('worker ended before grant; claim will be reconciled')
                if seen and (seen['runner_id'] or seen['runner_name']):
                    if not seen['runner_name'] or not seen['runner_name'].startswith(child['pool'] + '-'):
                        raise RuntimeError('assigned runner does not match reserved pool')
                    start = self.fence.start('start-' + child['nonce'], logical,
                                             child['generation'], child['claim'], str(child['id']))
                    if start['action'] == 'start':
                        chosen[logical] = child
                        self.state['selected'].append(child['nonce'])
                        self.save()
                    continue
                if (seen and seen['status'] == 'queued' and
                        time.time() - child['dispatched_at'] >= SWITCH_SECONDS and
                        time.time() >= child.get('next_handoff_at', 0)):
                    fresh = self.capacity()
                    _, seen = self.observation(child)
                    if seen is None:
                        continue
                    child['handoff_attempt'] = child.get('handoff_attempt', 0) + 1
                    self.save()
                    now = time.time()
                    result = prepare_handoff(self.store,
                        operation_id='handoff-' + child['nonce'] + '-' + str(child['handoff_attempt']),
                        ticket=logical, kind=child['kind'], generation=child['generation'],
                        old_claim=child['claim'], old_site=child['pool'].split('-')[1],
                        old_worker=str(child['id']), observation=seen,
                        snapshot=fresh, now=now, coverage_reserve=2,
                        owner=dict(parent=self.context['parent'], attempt=self.context['attempt'],
                                   created_at=now))
                    child['next_handoff_at'] = time.time() + 30
                    self.save()
                    if result['action'] == 'dispatch':
                        replacement = dict(kind=child['kind'], pool=result['pool'],
                            claim=result['claim'], generation=result['generation'],
                            ticket=logical, group=child['group'])
                        child['superseded'] = True
                        self.state['plans'].append(replacement)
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
        body = {key: self.context[key] for key in ('parent', 'attempt', 'pr', 'base', 'head',
                                                   'source', 'parent_sha')}
        body['workers'] = [dict(id=c['id'], nonce=c['nonce'], claim=c['claim'],
                                generation=c['generation'], kind=c['kind'], label=c['pool'])
                           for c in selected]
        payload = json.dumps(body, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        body['signature'] = hmac.new(os.environ['CS_SHARED_ADMISSION_GRANT_KEY'].encode(),
                                     payload, hashlib.sha256).hexdigest()
        Path('grants.json').write_text(json.dumps(body, sort_keys=True))
        output = os.environ.get('GITHUB_OUTPUT')
        if output:
            with open(output, 'a') as stream:
                for group in (0, 1):
                    run, = [c for c in selected if c['kind'] == 'coverage' and c['group'] == group]
                    stream.write(f'group{group}_child={run["id"]}\n')
        print('SHARED_PR_GRANTED coverage=2 race=1', flush=True)

    def select(self):
        self.book()
        for plan in self.state['plans']:
            self.dispatch(plan)
        self.grants(self.assign())

    def reconcile_once(self, *, all_parents=False):
        for intent in self.journal.list():
            if not all_parents and (intent.get('parent') != self.context['parent'] or
                                    intent.get('attempt') != self.context['attempt']):
                continue
            expected = intent.get('expected')
            if expected is None:
                run = self.find_run(intent['nonce'], intent['revision'], intent['dispatch_ref'])
                if run:
                    expected = expected_run(run, intent['nonce'], intent['dispatch_ref'], intent['revision'])
                    self.journal.attach('attach-' + intent['nonce'], intent['ticket'],
                                        intent['generation'], intent['claim'], expected)
                else:
                    continue  # Ambiguous POST; never release from elapsed time alone.
            observed = self.api('/actions/runs/' + str(expected['id']))
            outcome = release_terminal(self.store, operation_id='terminal-' + intent['nonce'],
                                       claim=intent['claim'], expected=expected, observed=observed)
            if outcome['action'] == 'released' or (outcome.get('reason') == 'claim_mismatch' and
                                                   observed.get('status') == 'completed'):
                self.journal.forget_terminal('forget-' + intent['nonce'], intent['ticket'],
                                             intent['generation'], intent['claim'])
                print('SHARED_PR_RELEASE run=' + str(expected['id']), flush=True)
        # A controller can stop after the atomic three-claim booking but
        # before recording every dispatch intent. No POST is permitted before
        # an intent, so these otherwise orphaned claims can be returned once
        # the exact parent attempt is terminal. Ambiguous POST intents remain.
        ledger = self.journal.ledger()
        reservations = ledger.get('reservations', {})
        if not isinstance(reservations, dict):
            raise ValueError('invalid reservation journal')
        intent_claims = {entry.get('claim') for entry in ledger.get('intents', {}).values()}
        for reservation_id, item in reservations.items():
            if not isinstance(item, dict):
                raise ValueError('invalid reservation owner')
            if not all_parents and (item.get('parent') != self.context['parent'] or
                                    item.get('attempt') != self.context['attempt']):
                continue
            parent = self.api('/actions/runs/' + str(int(item['parent'])))
            if (parent.get('repository', {}).get('full_name') != 'matrixorigin/matrixone' or
                    parent.get('event') != 'pull_request_target' or
                    parent.get('path') != '.github/workflows/entrypoint.yaml' or
                    not isinstance(parent.get('run_attempt'), int) or
                    parent['run_attempt'] < item['attempt']):
                raise ValueError('reservation parent identity mismatch')
            if parent.get('status') != 'completed':
                continue
            for claim in item['claims']:
                if claim in intent_claims:
                    continue
                current = self.journal.ledger()
                rows = [row for row in current['claims'] if row[0] == claim]
                if len(rows) > 1:
                    raise ValueError('duplicate reservation claim')
                if rows and rows[0][5] is None:
                    self.admission.release('unused-' + claim, claim, proof='definitely_not_dispatched')
                    print('SHARED_PR_RELEASE unused_claim=' + claim, flush=True)
                elif rows:
                    raise RuntimeError('attached worker without durable dispatch intent')
            current = self.journal.ledger()
            if not any(row[0] in item['claims'] for row in current['claims']):
                self.journal.forget_reservation('forget-reservation-' + reservation_id, reservation_id)

    def wait_terminal(self):
        selected = [c for c in self.state['children'] if c['nonce'] in self.state['selected']]
        if len(selected) != 3:
            raise RuntimeError('exactly three granted workers required')
        deadline = time.monotonic() + TERMINAL_SECONDS
        while time.monotonic() < deadline:
            self.reconcile_once()
            results = [self.api('/actions/runs/' + str(child['id'])) for child in selected]
            if all(run['status'] == 'completed' for run in results):
                self.reconcile_once()
                if any(run['conclusion'] != 'success' for run in results):
                    raise RuntimeError('one or more shared UT workers failed')
                print('SHARED_PR_RESULT all_three_success=true', flush=True)
                return
            time.sleep(15)
        raise TimeoutError('shared UT workers exceeded controller wait budget; reaper retains claims')


def main():
    import sys
    if sys.argv[1] == 'reconcile-all':
        controller = Controller(context={'parent': 0, 'attempt': 0, 'base': 'main'})
        controller.reconcile_once(all_parents=True)
        return
    controller = Controller()
    if sys.argv[1] == 'select':
        controller.select()
    elif sys.argv[1] == 'wait':
        controller.wait_terminal()
    elif sys.argv[1] == 'reconcile':
        controller.reconcile_once()
    else:
        raise ValueError('unknown controller command')


if __name__ == '__main__':
    main()
