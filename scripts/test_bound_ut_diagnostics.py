import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


WORKFLOW = (
    Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yaml"
)


def collector_source():
    workflow = WORKFLOW.read_text()
    step = workflow.index("      - name: Bound UT diagnostic artifact")
    start_marker = "          python3 - <<'PY'\n"
    start = workflow.index(start_marker, step) + len(start_marker)
    end = workflow.index("\n          PY", start)
    return textwrap.dedent(workflow[start:end])


def test_event(action, test, output=None):
    event = {"Action": action, "Package": "example/pkg", "Test": test}
    if output is not None:
        event["Output"] = output
    return (json.dumps(event) + "\n").encode()


class UTDiagnosticBudgetTest(unittest.TestCase):
    def collect(self, files):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        root = base / "workspace"
        runner = base / "runner"
        root.mkdir()
        runner.mkdir()
        for relative, payload in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(payload, str):
                payload = payload.encode()
            path.write_bytes(payload)

        environment = os.environ.copy()
        environment.update(
            GITHUB_WORKSPACE=str(root),
            RUNNER_TEMP=str(runner),
            UT_DIAGNOSTIC_MAX_BYTES="80000",
        )
        result = subprocess.run(
            [sys.executable, "-c", collector_source()],
            env=environment,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return runner / "ut-diagnostics", root

    def test_failed_batches_survive_an_oversized_aggregate_report(self):
        report = b"r" * 50000
        files = {
            "ut-report/top.txt": b"top",
            "ut-report/ut-checkpoint.log": b"checkpoint",
            "ut-report/ut-stderr.log": b"stderr",
            "ut-report/failed-prebuilt-run/origin.txt": b"origin",
            "scratch/run-UT.log": b"scratch",
            "ut-report/ut-report.json": report,
        }
        batches = {}
        for index in range(4):
            assertion = f"failure assertion {index}: SQL error {index}\n".encode()
            payload = assertion + b"x" * (1000 - len(assertion))
            relative = f"ut-report/failed-prebuilt-run/batch-{index:02d}.jsonl"
            batches[relative] = payload
            files[relative] = payload

        stage, root = self.collect(files)
        for relative, expected in batches.items():
            retained = stage / relative
            self.assertTrue(retained.is_file(), relative)
            self.assertGreater(retained.stat().st_size, 0, relative)
            self.assertEqual(retained.read_bytes(), expected, relative)

        self.assertEqual((stage / "ut-report/ut-stderr.log").read_text(), "stderr")
        self.assertEqual(
            (stage / "ut-report/failed-prebuilt-run/origin.txt").read_text(),
            "origin",
        )
        self.assertEqual((stage / "scratch/run-UT.log").read_text(), "scratch")
        self.assertEqual((root / "ut-report/ut-report.json").read_bytes(), report)

        aggregate = stage / "ut-report/ut-report.json"
        self.assertLess(aggregate.stat().st_size, len(report))
        self.assertIn(b"UT diagnostic file truncated", aggregate.read_bytes())

        manifest = (stage / "manifest.txt").read_text()
        for relative in batches:
            self.assertIn(
                f"{relative}\toriginal_bytes=1000\tstored_bytes=1000\ttruncated=false",
                manifest,
            )
            self.assertLess(
                manifest.index(relative), manifest.index("ut-report/ut-report.json")
            )
        self.assertIn("ut-report/ut-report.json\toriginal_bytes=50000", manifest)
        self.assertIn("truncated=true", manifest)

    def test_non_batch_failure_is_retained_when_aggregate_is_truncated(self):
        failure = test_event(
            "output", "TestNonBatch", "NON_BATCH_FAILURE_SQL_ERROR\n"
        )
        failed = test_event("fail", "TestNonBatch")
        before = test_event("output", "TestOther", "before " + "a" * 100 + "\n")
        after = test_event("output", "TestOther", "after " + "b" * 100 + "\n")
        report = before * 200 + failure + failed + after * 200
        files = {
            "ut-report/top.txt": b"top",
            "ut-report/ut-checkpoint.log": b"checkpoint",
            "ut-report/ut-report.json": report,
        }
        for index in range(4):
            files[f"ut-report/failed-prebuilt-run/batch-{index:02d}.jsonl"] = (
                b"unrelated\n" * 100
            )

        stage, _ = self.collect(files)
        digest = stage / "ut-report/failed-tests.jsonl"
        self.assertTrue(digest.is_file())
        content = digest.read_bytes()
        self.assertIn(b"NON_BATCH_FAILURE_SQL_ERROR", content)
        self.assertIn(failure, content)
        self.assertIn(failed, content)
        self.assertNotIn(b"TestOther", content)
        events = [json.loads(line) for line in content.splitlines()]
        self.assertTrue(
            any(
                event.get("Action") == "fail"
                and event.get("Test") == "TestNonBatch"
                for event in events
            )
        )
        self.assertLess(
            (stage / "ut-report/ut-report.json").stat().st_size, len(report)
        )

    def test_small_report_is_stored_whole(self):
        report = b'{"Action":"pass","Package":"p","Test":"TestPass"}\n'
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        self.assertEqual((stage / "ut-report/ut-report.json").read_bytes(), report)
        self.assertFalse((stage / "ut-report/failed-tests.jsonl").exists())
        self.assertNotIn("truncated=true", (stage / "manifest.txt").read_text())


if __name__ == "__main__":
    unittest.main()
