"""Contract checks for the isolated opt-in Race runner route."""
import os
from pathlib import Path
import subprocess
import textwrap
import unittest


WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/ci.yaml'


def cleanup_script():
    text = WORKFLOW.read_text()
    step = text.split('      - name: Pre Clean Some Unneeded Images\n', 1)[1]
    step = step.split('      - name: Parse Time for moc\n', 1)[0]
    return textwrap.dedent(step.split('        run: |\n', 1)[1])


class CsRaceEntryTests(unittest.TestCase):
    def run_cleanup(self, runner, selected):
        env = dict(os.environ, RUNNER_NAME=runner, CS_RACE_RUNNER=selected)
        return subprocess.run(['bash', '-c', cleanup_script()], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)

    def test_cs_runner_never_reaches_host_cleanup(self):
        pool = 'cs-mnl2-nc-n0-v1'
        result = self.run_cleanup(pool + '-abc-runner-def', pool)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('skipping host Docker', result.stdout)
        self.assertNotIn('disk before clean', result.stdout)

    def test_mismatched_runner_fails_before_cleanup(self):
        result = self.run_cleanup('cs-jed-nc-n0-v1-abc-runner-def', 'cs-mnl2-nc-n0-v1')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('disk before clean', result.stdout)

    def test_unapproved_pool_fails_before_cleanup(self):
        result = self.run_cleanup('ubuntu-hosted', 'ubuntu-latest')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('disk before clean', result.stdout)

    def test_non_cs_legacy_cleanup_remains_after_guard(self):
        script = cleanup_script()
        self.assertGreater(script.index('docker system prune'), script.index('skipping host Docker'))
        self.assertGreater(script.index('ln -sfn'), script.index('skipping host Docker'))


if __name__ == '__main__':
    unittest.main()
