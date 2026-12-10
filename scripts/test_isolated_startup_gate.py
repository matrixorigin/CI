import io
import json
import os
import unittest
import urllib.error
import zipfile
from unittest.mock import Mock, call, patch

import isolated_startup_gate as gate


class IsolatedStartupGateTests(unittest.TestCase):
    def setUp(self):
        self.ticket = dict(id='ticket', isolated=True, kind='race', label='cs-jed-nc-n0-v1',
                           parent=42, revision='revision', batch='controller-a',
                           claim='claim', generation=1)
        self.env = dict(GH_TOKEN='test-token', STARTUP_TICKET=json.dumps(self.ticket),
                        GITHUB_REPOSITORY='matrixorigin/matrixone',
                        GITHUB_REF='refs/heads/weilu-runner-test',
                        RUNNER_NAME='cs-jed-nc-n0-v1-abc-runner-def',
                        GITHUB_SHA='revision', GITHUB_RUN_ID='99')
        self.parent = dict(head_sha='revision', head_branch='weilu-runner-test',
                           path='.github/workflows/shared-dispatch-startup-once.yml',
                           event='push', run_attempt=1, status='in_progress')
        self.artifact = dict(artifacts=[dict(id=7, name='shared-grants-controller-a', expired=False)])

    def metadata(self, path):
        if path == '/actions/runs/42':
            return self.parent
        if path == '/actions/runs/42/artifacts?per_page=100':
            return self.artifact
        self.fail('unexpected API request: ' + path)

    def grant_zip(self):
        data = io.BytesIO()
        grants = dict(parent=42, revision='revision',
                      workers=[dict(id=99, nonce='ticket', claim='claim', generation=1)])
        with zipfile.ZipFile(data, 'w') as archive:
            archive.writestr('grants.json', json.dumps(grants))
        return data.getvalue()

    def test_artifact_zip_404_then_available_rechecks_parent_before_authorizing(self):
        opener = Mock()
        opener.open.side_effect = [
            urllib.error.HTTPError('/actions/artifacts/7/zip', 404, 'not ready', {}, None),
            urllib.error.HTTPError('/actions/artifacts/7/zip', 302, 'redirect',
                                   {'Location': 'https://artifact.example/grant.zip'}, None),
        ]
        with patch.dict(os.environ, self.env), patch.object(gate, 'api', side_effect=self.metadata) as api, \
             patch.object(gate.urllib.request, 'build_opener', return_value=opener), \
             patch.object(gate.urllib.request, 'urlopen', return_value=io.BytesIO(self.grant_zip())) as signed, \
             patch.object(gate.time, 'sleep') as sleep, patch('builtins.print') as output:
            gate.main()
        self.assertEqual(api.call_args_list, [call('/actions/runs/42'),
                                             call('/actions/runs/42/artifacts?per_page=100')] * 2)
        self.assertEqual(opener.open.call_count, 2)
        signed.assert_called_once_with('https://artifact.example/grant.zip', timeout=15)
        self.assertEqual(sleep.call_args_list, [call(5), call(90)])
        self.assertTrue(any(c.args[0].startswith('SHARED_GATE authorized=true')
                            for c in output.call_args_list))

    def test_persistent_artifact_zip_404_expires_without_authorizing(self):
        opener = Mock()
        opener.open.side_effect = urllib.error.HTTPError('/actions/artifacts/7/zip', 404,
                                                          'not ready', {}, None)
        with patch.dict(os.environ, self.env), patch.object(gate, 'api', side_effect=self.metadata) as api, \
             patch.object(gate.urllib.request, 'build_opener', return_value=opener), \
             patch.object(gate.urllib.request, 'urlopen') as signed, \
             patch.object(gate.time, 'monotonic', side_effect=[0, 0, 0, 419, 420]), \
             patch.object(gate.time, 'sleep') as sleep, patch('builtins.print') as output:
            with self.assertRaisesRegex(TimeoutError, 'no UT executed'):
                gate.main()
        self.assertEqual(api.call_count, 4)
        self.assertEqual(opener.open.call_count, 2)
        sleep.assert_called_once_with(5)
        signed.assert_not_called()
        self.assertFalse(any('authorized=true' in str(c) for c in output.call_args_list))

    def test_artifact_zip_403_is_not_retried(self):
        opener = Mock()
        opener.open.side_effect = urllib.error.HTTPError('/actions/artifacts/7/zip', 403,
                                                          'forbidden', {}, None)
        with patch.dict(os.environ, self.env), patch.object(gate, 'api', side_effect=self.metadata) as api, \
             patch.object(gate.urllib.request, 'build_opener', return_value=opener), \
             patch.object(gate.time, 'sleep') as sleep:
            with self.assertRaises(urllib.error.HTTPError):
                gate.main()
        self.assertEqual(api.call_count, 2)
        self.assertEqual(opener.open.call_count, 1)
        sleep.assert_not_called()


if __name__ == '__main__':
    unittest.main()
