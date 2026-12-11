import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from race_cas_state import Conflict
from race_local_state import LocalState
from race_pr_controller import backend


class LocalStateTests(unittest.TestCase):
    def test_job_local_state_survives_sequential_controller_steps(self):
        with tempfile.TemporaryDirectory() as directory:
            first = LocalState(Path(directory) / 'state.json')
            self.assertEqual(first.read(), (None, None))
            first.write(b'{"version":1}', None)
            second = LocalState(Path(directory) / 'state.json')
            data, etag = second.read()
            self.assertEqual(data, b'{"version":1}')
            with self.assertRaises(Conflict):
                first.write(b'changed', None)
            second.write(b'changed', etag)
            self.assertEqual(first.read()[0], b'changed')

    def test_backend_needs_no_s3_ledger_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            environment = {'RUNNER_TEMP': directory,
                           'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1',
                           'CS_SHARED_ADMISSION_GRANT_KEY': 'g' * 32}
            with patch.dict(os.environ, environment, clear=True):
                self.assertIsInstance(backend(), LocalState)
            with patch.dict(os.environ, {'RUNNER_TEMP': directory,
                                         'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1'}, clear=True):
                with self.assertRaisesRegex(ValueError, 'signing key'):
                    backend()

    def test_separate_pr_jobs_do_not_share_capacity_claims(self):
        with tempfile.TemporaryDirectory() as directory:
            first = LocalState(Path(directory) / 'pr-one' / 'state.json')
            second = LocalState(Path(directory) / 'pr-two' / 'state.json')
            first.write(b'claimed', None)
            self.assertEqual(second.read(), (None, None))


if __name__ == '__main__':
    unittest.main()
