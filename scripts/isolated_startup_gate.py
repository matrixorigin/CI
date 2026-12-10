"""Read-only artifact gate for test-branch startup probes. No PR code or S3 credentials."""
import io
import json
import os
import time
import urllib.error
import urllib.request
import zipfile

API = 'https://api.github.com/repos/matrixorigin/matrixone'

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def api(path):
    request = urllib.request.Request(API + path, headers={
        'Authorization': 'Bearer ' + os.environ['GH_TOKEN'],
        'Accept': 'application/vnd.github+json'})
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)

def main():
    ticket = json.loads(os.environ['STARTUP_TICKET'])
    assert os.environ['GITHUB_REPOSITORY'] == 'matrixorigin/matrixone'
    assert os.environ['GITHUB_REF'] == 'refs/heads/weilu-runner-test'
    assert ticket['isolated'] is True and ticket['kind'] in ('coverage', 'race')
    assert os.environ['RUNNER_NAME'].startswith(ticket['label'] + '-')
    assert os.environ['GITHUB_SHA'] == ticket['revision']
    child = int(os.environ['GITHUB_RUN_ID'])
    deadline = time.monotonic() + 420
    while time.monotonic() < deadline:
        parent = api('/actions/runs/' + str(int(ticket['parent'])))
        assert parent['head_sha'] == ticket['revision'] and parent['head_branch'] == 'weilu-runner-test'
        assert parent['path'] == '.github/workflows/shared-dispatch-startup-once.yml'
        assert parent['event'] == 'push' and parent['run_attempt'] == 1
        if parent['status'] == 'completed':
            raise RuntimeError('parent ended before admission')
        artifacts = api('/actions/runs/' + str(ticket['parent']) + '/artifacts?per_page=100')['artifacts']
        matches = [a for a in artifacts if a['name'] == 'shared-grants-' + str(ticket['batch']) and not a['expired']]
        if len(matches) > 1:
            raise RuntimeError('ambiguous grant artifact')
        if matches:
            request = urllib.request.Request(API + '/actions/artifacts/' + str(matches[0]['id']) + '/zip',
                headers={'Authorization': 'Bearer ' + os.environ['GH_TOKEN']})
            opener = urllib.request.build_opener(NoRedirect())
            try:
                response = opener.open(request, timeout=15)
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    # The artifact listing can become visible before its zip
                    # endpoint is ready. Recheck the parent and grant on the
                    # next poll; never authorize from an unreadable artifact.
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('grant artifact unavailable before deadline; no UT executed') from error
                    print('SHARED_GATE grant_zip_pending=true', flush=True)
                    time.sleep(min(5, remaining))
                    continue
                if error.code != 302:
                    raise
                url = error.headers['Location']
                assert url.startswith('https://')
                # No GitHub credential forwarded to artifact storage.
                response = urllib.request.urlopen(url, timeout=15)
            with response:
                payload = response.read(1024 * 1024 + 1)
            assert len(payload) <= 1024 * 1024
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                info = archive.getinfo('grants.json')
                assert info.file_size < 65536
                grants = json.loads(archive.read(info))
            assert grants['parent'] == ticket['parent'] and grants['revision'] == ticket['revision']
            selected = [g for g in grants['workers'] if g['id'] == child and g['nonce'] == ticket['id']
                        and g['claim'] == ticket['claim'] and g['generation'] == ticket['generation']]
            if len(selected) != 1:
                print('SHARED_GATE stale_no_execution=true', flush=True)
                return
            print('SHARED_GATE authorized=true child=' + str(child) + ' kind=' + ticket['kind'], flush=True)
            # Allow every gated worker to overlap without building or running UT.
            print('SHARED_GATE hold_start=' + str(time.time()), flush=True)
            time.sleep(90)
            print('SHARED_GATE hold_end=' + str(time.time()) + ' no_ut=true', flush=True)
            return
        time.sleep(5)
    raise TimeoutError('bounded admission wait exceeded; no UT executed')

if __name__ == '__main__':
    main()
