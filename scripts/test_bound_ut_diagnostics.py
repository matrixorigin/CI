import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yaml"


def collector_source():
    workflow = WORKFLOW.read_text()
    step = workflow.index("      - name: Bound UT diagnostic artifact")
    start_marker = "          python3 - <<'PY'\n"
    start = workflow.index(start_marker, step) + len(start_marker)
    end = workflow.index("\n          PY", start)
    return textwrap.dedent(workflow[start:end])


def event(action, test=None, output=None, package="example/pkg"):
    value = {"Action": action, "Package": package}
    if test is not None:
        value["Test"] = test
    if output is not None:
        value["Output"] = output
    return (json.dumps(value) + "\n").encode()


class UTDiagnosticBudgetTest(unittest.TestCase):
    def collect(self, files, limit=80000, prelude=""):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        root, runner = base / "workspace", base / "runner"
        root.mkdir()
        runner.mkdir()
        for relative, payload in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload.encode() if isinstance(payload, str) else payload)

        environment = os.environ.copy()
        environment.update(
            GITHUB_WORKSPACE=str(root),
            RUNNER_TEMP=str(runner),
            UT_DIAGNOSTIC_MAX_BYTES=str(limit),
        )
        result = subprocess.run(
            [sys.executable, "-c", prelude + collector_source()],
            env=environment,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        stage = runner / "ut-diagnostics"
        self.assertLessEqual(
            sum(p.stat().st_size for p in stage.rglob("*") if p.is_file()), limit
        )
        return stage, root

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
            self.assertEqual((stage / relative).read_bytes(), expected, relative)
        self.assertEqual((stage / "ut-report/ut-stderr.log").read_text(), "stderr")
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
        self.assertIn("ut-report/ut-report.json\toriginal_bytes=50000", manifest)
        self.assertIn("truncated=true", manifest)

    def test_failure_digest_keeps_the_end_of_multiple_verbose_failures(self):
        unrelated = event("output", "TestOther", "ordinary output " + "x" * 80)
        noisy_a = event("output", "TestFirst", "verbose " + "a" * 80)
        noisy_b = event("output", "TestSecond", "verbose " + "b" * 80)
        report = (
            unrelated * 100
            + noisy_a * 100
            + event("output", "TestFirst", "FIRST_ASSERTION_SQL_ERROR")
            + event("fail", "TestFirst")
            + noisy_b * 100
            + event("output", "TestSecond", "SECOND_ASSERTION_SQL_ERROR")
            + event("fail", "TestSecond")
            + unrelated * 100
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(b"FIRST_ASSERTION_SQL_ERROR", digest)
        self.assertIn(b"SECOND_ASSERTION_SQL_ERROR", digest)
        self.assertNotIn(b"TestOther", digest)
        events = [json.loads(line) for line in digest.splitlines()]
        self.assertEqual(
            {e.get("Test") for e in events if e.get("Action") == "fail"},
            {"TestFirst", "TestSecond"},
        )
        self.assertLess(
            (stage / "ut-report/ut-report.json").stat().st_size, len(report)
        )

    def test_package_failure_and_build_failure_are_preserved(self):
        report = (
            event("output", output="TEST_MAIN_SETUP_FAILED")
            + event("fail")
            + b'{"Action":"build-output","ImportPath":"example/build","Output":"BUILD_ERROR"}\n'
            + b'{"Action":"build-fail","ImportPath":"example/build"}\n'
        )
        stage, _ = self.collect(
            {
                "ut-report/ut-report.json": report,
                "scratch/run-UT.log": b"x" * 50000,
            }
        )
        self.assertEqual((stage / "ut-report/ut-report.json").read_bytes(), report)
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(b"TEST_MAIN_SETUP_FAILED", digest)
        self.assertIn(b"BUILD_ERROR", digest)
        self.assertIn(b"build-fail", digest)

    def test_separate_batch_evidence_and_incomplete_report_are_not_starved(self):
        batch = event("output", "TestBatch", "BATCH_ASSERTION_SQL_ERROR") + event(
            "fail", "TestBatch"
        )
        stage, _ = self.collect(
            {
                "ut-report/ut-report.json": event(
                    "output", "TestIncomplete", "still running"
                )
                * 250,
                "ut-report/failed-prebuilt-run/batch-00.jsonl": b"large output\n"
                * 5000,
                "ut-report/failed-prebuilt-run/batch-01.jsonl": batch,
            }
        )
        self.assertEqual(
            (stage / "ut-report/failed-prebuilt-run/batch-01.jsonl").read_bytes(), batch
        )
        self.assertIn(
            b"BATCH_ASSERTION_SQL_ERROR", (stage / "failed-tests.jsonl").read_bytes()
        )
        self.assertGreater((stage / "ut-report/ut-report.json").stat().st_size, 0)
        self.assertGreater(
            (stage / "ut-report/failed-prebuilt-run/batch-00.jsonl").stat().st_size, 0
        )

    def test_malformed_json_records_do_not_prevent_diagnostics(self):
        report = (
            b'{"Action":"fail","Package":"p","Test":{"malformed":true}}\n'
            + b'{"Action":"fail","Package":["invalid"],"Test":"Test"}\n'
            + b'{"Action":"fail","Package":"p","Test":'
            + b"9" * 5000
            + b"}\n"
            + b"not-json\n"
            + event("output", "TestBroken", "REAL_FAILURE")
            + event("fail", "TestBroken")
            + b'{"partial":'
        )
        stage, _ = self.collect(
            {
                "ut-report/top.txt": b"top",
                "ut-report/ut-report.json": report,
                "scratch/run-UT.log": b"x" * 50000,
            }
        )
        self.assertEqual((stage / "ut-report/top.txt").read_bytes(), b"top")
        self.assertEqual((stage / "ut-report/ut-report.json").read_bytes(), report)
        self.assertIn(b"REAL_FAILURE", (stage / "failed-tests.jsonl").read_bytes())
        self.assertTrue((stage / "manifest.txt").is_file())

    def test_oversized_json_line_does_not_hide_following_events(self):
        report = (
            b'{"Action":"output","Output":"'
            + b"x" * (1024 * 1024)
            + b'"}\n'
            + event("output", "TestBroken", "AFTER_OVERSIZED_LINE")
            + event("fail", "TestBroken")
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(b"AFTER_OVERSIZED_LINE", digest)
        self.assertIn(b"Failure digest truncated", digest)
        self.assertIn("truncated=true", (stage / "manifest.txt").read_text())

    def test_digest_read_failure_keeps_other_diagnostics(self):
        prelude = textwrap.dedent(
            """\
            from pathlib import Path
            real_open = Path.open
            def failing_open(path, *args, **kwargs):
                if path.name == "ut-report.json":
                    raise PermissionError("simulated read failure")
                return real_open(path, *args, **kwargs)
            Path.open = failing_open
        """
        )
        batch = event("output", "TestBatch", "BATCH_EVIDENCE") + event(
            "fail", "TestBatch"
        )
        stage, _ = self.collect(
            {
                "ut-report/top.txt": b"top",
                "ut-report/ut-report.json": b"x" * 50000,
                "ut-report/failed-prebuilt-run/batch-01.jsonl": batch,
            },
            prelude=prelude,
        )
        self.assertEqual((stage / "ut-report/top.txt").read_bytes(), b"top")
        self.assertEqual(
            (stage / "ut-report/failed-prebuilt-run/batch-01.jsonl").read_bytes(), batch
        )
        self.assertIn("simulated read failure", (stage / "manifest.txt").read_text())

    def test_timeout_during_scan_leaves_summaries_ready_to_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, runner = base / "workspace", base / "runner"
            (root / "ut-report").mkdir(parents=True)
            runner.mkdir()
            (root / "ut-report/top.txt").write_text("early summary")
            (root / "ut-report/ut-report.json").write_bytes(b"x" * 50000)
            prelude = textwrap.dedent(
                """\
                import os, time
                from pathlib import Path
                real_open = Path.open
                def slow_open(path, *args, **kwargs):
                    if path.name == "ut-report.json":
                        (Path(os.environ["RUNNER_TEMP"]) / "scan-started").touch()
                        time.sleep(30)
                    return real_open(path, *args, **kwargs)
                Path.open = slow_open
            """
            )
            environment = os.environ.copy()
            environment.update(
                GITHUB_WORKSPACE=str(root),
                RUNNER_TEMP=str(runner),
                UT_DIAGNOSTIC_MAX_BYTES="80000",
            )
            process = subprocess.Popen(
                [sys.executable, "-c", prelude + collector_source()], env=environment
            )
            try:
                deadline = time.monotonic() + 5
                while (
                    not (runner / "scan-started").exists()
                    and time.monotonic() < deadline
                ):
                    self.assertIsNone(process.poll())
                    time.sleep(0.01)
                self.assertTrue((runner / "scan-started").exists())
            finally:
                process.terminate()
                process.wait(timeout=5)
            stage = runner / "ut-diagnostics"
            self.assertEqual((stage / "ut-report/top.txt").read_text(), "early summary")
            self.assertFalse(list(stage.rglob("*.partial")))

    def test_original_partial_named_and_empty_files_are_preserved(self):
        stage, _ = self.collect(
            {
                "ut-report/log": b"larger log",
                "ut-report/log.partial": b"x",
                "ut-report/empty": b"",
            }
        )
        self.assertEqual((stage / "ut-report/log").read_bytes(), b"larger log")
        self.assertEqual((stage / "ut-report/log.partial").read_bytes(), b"x")
        self.assertEqual((stage / "ut-report/empty").read_bytes(), b"")

    def test_fitting_inputs_stay_complete_and_sources_are_unchanged(self):
        report = event("output", "TestFailure", "assertion") + event(
            "fail", "TestFailure"
        )
        report += event("output", "TestOther", "context") * 20
        existing = b"user-supplied file, not generated output\n"
        stage, root = self.collect(
            {
                "ut-report/ut-report.json": report,
                "ut-report/failed-tests.jsonl": existing,
                "scratch/run-UT.log": b"scratch",
            }
        )
        self.assertEqual((stage / "ut-report/ut-report.json").read_bytes(), report)
        self.assertEqual(
            (stage / "ut-report/failed-tests.jsonl").read_bytes(), existing
        )
        self.assertEqual((root / "ut-report/failed-tests.jsonl").read_bytes(), existing)
        self.assertFalse((stage / "failed-tests.jsonl").exists())
        self.assertNotIn("truncated=true", (stage / "manifest.txt").read_text())


if __name__ == "__main__":
    unittest.main()
