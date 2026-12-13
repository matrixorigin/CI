"""Fail-closed admission gate for one real PR Race UT on a CS runner.

The controller retains all capacity credentials. A worker accepts only a
grant artifact produced by the trusted PR entrypoint, before PR checkout.
"""
import io
import hashlib
import hmac
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
import zipfile

API = 'https://api.github.com/repos/matrixorigin/matrixone'
SITES = ('jed', 'mty', 'mnl2', 'ruh')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_read(read):
    """Bound transient GET retries. Never replay a dispatch or retry a permission error."""
    for backoff in (2, 4, 8, None):
        try:
            return read()
        except urllib.error.HTTPError as error:
            headers = error.headers or {}
            error.close()
            throttled = error.code == 429 or (error.code == 403 and
                ('Retry-After' in headers or headers.get('X-RateLimit-Remaining') == '0'))
            if backoff is None or not (throttled or error.code in (500, 502, 503, 504)):
                raise
            delay = backoff
            if throttled:
                hint = headers.get('Retry-After')
                reset = headers.get('X-RateLimit-Reset')
                if hint and hint.isdigit():
                    delay = max(delay, int(hint))
                elif headers.get('X-RateLimit-Remaining') == '0' and reset and reset.isdigit():
                    delay = max(delay, int(reset) - int(time.time()) + 1)
                else:
                    delay = 60
                if delay > 120:
                    raise  # Do not retry earlier than the server allows.
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.IncompleteRead):
            if backoff is None:
                raise
            delay = backoff
        time.sleep(delay)


def api(path):
    request = urllib.request.Request(API + path, headers={
        'Authorization': 'Bearer ' + os.environ['GH_TOKEN'],
        'Accept': 'application/vnd.github+json'})
    def read():
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.load(response)
    return retry_read(read)


def artifact_payload(artifact_id):
    request = urllib.request.Request(API + '/actions/artifacts/' + str(artifact_id) + '/zip',
                                     headers={'Authorization': 'Bearer ' + os.environ['GH_TOKEN']})
    try:
        response = urllib.request.build_opener(NoRedirect()).open(request, timeout=15)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None  # GitHub can list an artifact before its zip is readable.
        if error.code != 302:
            raise
        url = error.headers['Location']
        if not url.startswith('https://'):
            raise ValueError('artifact redirect must be HTTPS')
        response = urllib.request.urlopen(url, timeout=15)  # no GitHub token forwarded
    with response:
        payload = response.read(1024 * 1024 + 1)
    if len(payload) > 1024 * 1024:
        raise ValueError('grant archive too large')
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        names = archive.namelist()
        if names != ['grants.json'] or archive.getinfo('grants.json').file_size > 65536:
            raise ValueError('invalid grant archive')
        return json.loads(archive.read('grants.json'))


def validate_ticket(ticket, env):
    if env['GITHUB_REPOSITORY'] != 'matrixorigin/matrixone' or env['GITHUB_EVENT_NAME'] != 'workflow_dispatch':
        raise ValueError('not a MatrixOne worker dispatch')
    if env['GITHUB_ACTOR'] != 'github-actions[bot]':
        raise ValueError('worker was not dispatched by the trusted controller')
    if env['GITHUB_RUN_ATTEMPT'] != '1':
        raise ValueError('rerun requires a new reservation')
    if (ticket.get('shared') is not True or ticket.get('isolated') is not False or
            ticket.get('kind') not in ('coverage', 'race')):
        raise ValueError('not a production shared reservation')
    if ticket.get('base') not in ('main', '4.2-dev') or env['GITHUB_REF'] != 'refs/heads/main':
        raise ValueError('unexpected target branch')
    if ticket.get('revision') != env['GITHUB_SHA'] or not re.fullmatch(r'[0-9a-f]{40}', ticket['revision']):
        raise ValueError('child workflow revision changed')
    if not isinstance(ticket.get('parent'), int) or ticket['parent'] <= 0:
        raise ValueError('invalid parent')
    if not isinstance(ticket.get('attempt'), int) or ticket['attempt'] <= 0:
        raise ValueError('invalid parent attempt')
    if not isinstance(ticket.get('pr'), int) or not 0 < ticket['pr'] < 10000000:
        raise ValueError('invalid PR')
    if not isinstance(ticket.get('generation'), int) or ticket['generation'] <= 0:
        raise ValueError('invalid generation')
    if not re.fullmatch(r'[0-9a-f]{40}', ticket.get('head', '')):
        raise ValueError('invalid PR head')
    if not re.fullmatch(r'[0-9a-f]{40}', ticket.get('parent_sha', '')):
        raise ValueError('invalid parent revision')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', ticket.get('source', '')):
        raise ValueError('invalid PR source')
    for key in ('claim', 'nonce'):
        if not isinstance(ticket.get(key), str) or not re.fullmatch(r'[a-zA-Z0-9-]{8,120}', ticket[key]):
            raise ValueError('invalid ' + key)
    if not isinstance(ticket.get('pushed_at'), str) or not re.fullmatch(r'[0-9TZ:.-]{10,40}', ticket['pushed_at']):
        raise ValueError('invalid push timestamp')
    race_labels = {f'cs-{s}-nc-n0-v1' for s in SITES}
    coverage_labels = {f'cs-{s}-nc-n{n}-pr-v1' for s in SITES for n in range(3)
                       if (s, n) != ('mty', 2)}
    if ticket.get('kind') == 'race' and ticket.get('label') not in race_labels:
        raise ValueError('unknown Race pool')
    if ticket.get('kind') == 'coverage' and (ticket.get('label') not in coverage_labels or
                                              ticket.get('group') not in (0, 1)):
        raise ValueError('unknown Coverage pool or group')
    if (env.get('SHARED_RUNNER_LABEL', env.get('CS_RACE_RUNNER')) != ticket['label'] or
            not re.fullmatch(re.escape(ticket['label']) + r'-[a-z0-9]+-runner-[a-z0-9]+', env['RUNNER_NAME'])):
        raise ValueError('wrong runner')
    if env['RACE_SOURCE'] != ticket['source'] or env['RACE_HEAD'] != ticket['head']:
        raise ValueError('checkout source differs from reservation')
    return ticket


def validate_parent(ticket, parent, pr):
    if parent.get('event') != 'pull_request_target' or parent.get('path') != '.github/workflows/entrypoint.yaml':
        raise ValueError('wrong parent workflow')
    # The REST run describes the PR head, while GITHUB_SHA on pull_request_target
    # identifies the trusted workflow context. The PR object supplies the target.
    if (parent.get('id') != ticket['parent'] or parent.get('head_sha') != ticket['head'] or
            parent.get('head_repository', {}).get('full_name') != ticket['source'] or
            not parent.get('head_branch') or parent['head_branch'] != pr['head']['ref']):
        raise ValueError('parent PR head changed')
    if parent.get('repository', {}).get('full_name') != 'matrixorigin/matrixone':
        raise ValueError('wrong parent repository')
    if (parent.get('run_attempt') != ticket['attempt'] or parent.get('status') == 'completed'
            or parent.get('conclusion') is not None):
        raise ValueError('parent attempt no longer active')
    if pr.get('number') != ticket['pr'] or pr.get('state') != 'open':
        raise ValueError('PR no longer open')
    if pr.get('base', {}).get('ref') != ticket['base'] or pr.get('head', {}).get('sha') != ticket['head']:
        raise ValueError('PR branch or head changed')
    if pr.get('head', {}).get('repo', {}).get('full_name') != ticket['source']:
        raise ValueError('PR source changed')


def validate_grants(ticket, grants, child):
    if not isinstance(grants, dict):
        raise ValueError('invalid grant document')
    key = os.environ.get('CS_SHARED_ADMISSION_GRANT_KEY', '')
    signature = grants.get('signature')
    if not isinstance(key, str) or len(key) < 32 or not isinstance(signature, str):
        raise ValueError('missing signed-grant verifier')
    body = {k: v for k, v in grants.items() if k != 'signature'}
    payload = json.dumps(body, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    expected = hmac.new(key.encode(), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise ValueError('invalid grant signature')
    if any(grants.get(k) != ticket[k] for k in
        ('parent', 'attempt', 'pr', 'base', 'head', 'source', 'parent_sha')):
        raise ValueError('grant batch does not match live parent')
    workers = grants.get('workers')
    if not isinstance(workers, list) or len(workers) > 100:
        raise ValueError('invalid grant batch')
    selected = [w for w in workers if isinstance(w, dict) and w.get('id') == child and
                w.get('nonce') == ticket['nonce'] and w.get('claim') == ticket['claim'] and
                w.get('generation') == ticket['generation'] and w.get('kind') == ticket['kind'] and
                w.get('label') == ticket['label']]
    if len(selected) != 1:
        raise ValueError('this worker has no exact shared grant')


def main():
    ticket = validate_ticket(json.loads(os.environ['SHARED_RACE_TICKET']), os.environ)
    child = int(os.environ['GITHUB_RUN_ID'])
    # The controller can spend 15 minutes acquiring the last of three runners
    # after the first worker has started waiting at this gate.
    deadline = time.monotonic() + 1200
    artifact_name = f"shared-pr-grants-{ticket['parent']}-{ticket['attempt']}"
    while time.monotonic() < deadline:
        parent = api('/actions/runs/' + str(ticket['parent']))
        pr = api('/pulls/' + str(ticket['pr']))
        validate_parent(ticket, parent, pr)
        artifacts = api('/actions/runs/' + str(ticket['parent']) + '/artifacts?per_page=100')['artifacts']
        matches = [a for a in artifacts if a['name'] == artifact_name and not a['expired']]
        if len(matches) > 1:
            raise ValueError('ambiguous grant artifact')
        if matches:
            grants = retry_read(lambda: artifact_payload(matches[0]['id']))
            if grants is not None:
                validate_grants(ticket, grants, child)
                print('SHARED_PR_GRANT authorized=true kind=' + ticket['kind'] +
                      ' child=' + str(child), flush=True)
                return
        time.sleep(10)
    raise TimeoutError('shared Race grant unavailable; PR code not checked out')


if __name__ == '__main__':
    main()
