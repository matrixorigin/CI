import contextlib
import importlib.util
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml


SCRIPT = Path(__file__).with_name("race_site_s3.py")
SPEC = importlib.util.spec_from_file_location("race_site_s3", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

FIXTURE = (
    'name=cs,endpoint=https://s3.example.invalid,region=example-1,'
    'bucket=ci-ut,key-id=site-key,"key-secret=site,secret",is-minio=true'
)


class RaceSiteS3Test(unittest.TestCase):
    def test_parses_existing_csv_fixture_without_enabling_live_s3_cases(self):
        self.assertEqual(
            MODULE.parse_fixture(FIXTURE),
            {
                "endpoint": "https://s3.example.invalid",
                "region": "example-1",
                "bucket": "ci-ut",
                "apikey": "site-key",
                "apisecret": "site,secret",
            },
        )

    def test_rejects_missing_duplicate_and_multiline_fields(self):
        for invalid in (
            "",
            "endpoint=x\napisecret=y",
            "endpoint=x,endpoint=y,is-minio=true",
            FIXTURE.replace("is-minio=true", "is-minio=false"),
            FIXTURE.replace('"key-secret=site,secret",', ""),
        ):
            with self.subTest(invalid=invalid[:30]), self.assertRaises(ValueError):
                MODULE.parse_fixture(invalid)

    def test_only_matching_verified_site_writes_environment(self):
        for site in ("jed", "mty", "mnl2", "ruh"):
            with self.subTest(site=site), tempfile.TemporaryDirectory() as folder:
                env_file = Path(folder) / "github_env"
                env = {
                    "CS_S3_SITE": site,
                    "CS_RACE_RUNNER": f"cs-{site}-nc-n0-v1",
                    "RUNNER_NAME": f"cs-{site}-nc-n0-v1-abc-runner-xyz",
                    "CS_S3_CONFIG": FIXTURE,
                    "GITHUB_ENV": str(env_file),
                }
                output = io.StringIO()
                with patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(output):
                    self.assertEqual(MODULE.main(), 0)
                written = env_file.read_text()
                self.assertIn("endpoint=https://s3.example.invalid\n", written)
                self.assertIn("apisecret=site,secret\n", written)
                self.assertNotIn("TEST_S3FS_CS", written)
                self.assertNotIn("MO_CI_S3_PREFIX", written)
                self.assertIn("::add-mask::site,secret", output.getvalue())

    def test_other_site_or_missing_secret_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            env_file = Path(folder) / "github_env"
            env = {
                "CS_S3_SITE": "jed",
                "CS_RACE_RUNNER": "cs-jed-nc-n0-v1",
                "RUNNER_NAME": "cs-mty-nc-n0-v1-abc-runner-xyz",
                "CS_S3_CONFIG": FIXTURE,
                "GITHUB_ENV": str(env_file),
            }
            with patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(MODULE.main(), 1)
            self.assertFalse(env_file.exists())
            env["RUNNER_NAME"] = "cs-jed-nc-n0-v1-abc-runner-xyz"
            env["CS_S3_CONFIG"] = ""
            with patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(MODULE.main(), 1)
            self.assertFalse(env_file.exists())

    def test_workflow_selects_one_secret_after_grant_gate(self):
        workflow = yaml.safe_load((SCRIPT.parents[1] / ".github/workflows/ci.yaml").read_text())
        steps = workflow["jobs"]["ut-linux-x86-shard"]["steps"]
        names = [step.get("name") for step in steps]
        gate = names.index("Verify exact PR, runner and shared Race grant before UT")
        legacy = next(step for step in steps if step.get("name") == "Set legacy S3 env")
        self.assertIn("shared_race_ticket == ''", legacy["if"])
        for site in ("jed", "mty", "mnl2", "ruh"):
            step = next(step for step in steps if step.get("name") == f"Set {site.upper()} CS Race S3 env")
            self.assertGreater(names.index(step["name"]), gate)
            self.assertEqual(step["env"]["CS_S3_SITE"], site)
            self.assertEqual(step["env"]["CS_S3_CONFIG"], "${{ secrets.CS_S3_" + site.upper() + "_CONFIG }}")
            self.assertIn(f"cs-{site}-nc-n0-v1", step["if"])
        self.assertNotIn("TEST_S3FS_CS", "\n".join(str(step) for step in steps))

    def test_site_commands_survive_replacing_the_workspace(self):
        steps = yaml.safe_load((SCRIPT.parents[1] / ".github/workflows/ci.yaml").read_text())[
            "jobs"]["ut-linux-x86-shard"]["steps"]
        gate = next(i for i, step in enumerate(steps) if "race_pr_gate.py" in step.get("run", ""))
        checkout = next(i for i, step in enumerate(steps) if "race_source" in
                        step.get("with", {}).get("repository", ""))
        self.assertLess(gate, checkout)
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root) / "workspace"
            helpers = workspace / "trusted-race-gate/scripts"
            helpers.mkdir(parents=True)
            (helpers / "race_pr_gate.py").write_text("# Gate has accepted this worker.\n")
            shutil.copy(SCRIPT, helpers)
            env = dict(PATH=os.environ["PATH"], RUNNER_TEMP=root)
            subprocess.run(["bash", "-ec", steps[gate]["run"]], env=env, cwd=workspace, check=True)
            shutil.rmtree(workspace)
            workspace.mkdir()
            for site in ("jed", "mty", "mnl2", "ruh"):
                index = next(i for i, step in enumerate(steps)
                             if step.get("env", {}).get("CS_S3_SITE") == site)
                self.assertGreater(index, checkout)
                output = Path(root) / (site + ".env")
                pool = f"cs-{site}-nc-n0-v1"
                env.update(CS_S3_SITE=site, CS_S3_CONFIG=FIXTURE, CS_RACE_RUNNER=pool,
                           RUNNER_NAME=pool + "-abc-runner-def", GITHUB_ENV=str(output))
                subprocess.run(["bash", "-ec", steps[index]["run"]], env=env, cwd=workspace,
                               check=True, stdout=subprocess.DEVNULL)
                self.assertIn("bucket=ci-ut\n", output.read_text())


if __name__ == "__main__":
    unittest.main()
