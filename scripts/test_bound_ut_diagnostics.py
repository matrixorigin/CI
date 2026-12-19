import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yaml"

UNREADABLE_REPORT = textwrap.dedent(
    """
    from pathlib import Path
    real_open = Path.open
    def failing_open(path, *args, **kwargs):
        if path.name == "ut-report.json":
            raise PermissionError("simulated read failure")
        return real_open(path, *args, **kwargs)
    Path.open = failing_open
    """
)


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
    def prepare(self, files, limit):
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
        return root, runner, environment

    def collect(self, files, limit=80000, prelude=""):
        root, runner, environment = self.prepare(files, limit)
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

    def collect_interrupted(
        self, files, prelude, marker, limit=80000, interrupt=signal.SIGTERM
    ):
        root, runner, environment = self.prepare(files, limit)
        process = subprocess.Popen(
            [sys.executable, "-c", prelude + collector_source()],
            env=environment,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 5
            while not (runner / marker).exists() and time.monotonic() < deadline:
                self.assertIsNone(process.poll())
                time.sleep(0.01)
            self.assertTrue((runner / marker).exists())
        finally:
            if process.poll() is None:
                process.send_signal(interrupt)
            process.wait(timeout=5)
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

    def test_late_short_head_events_cannot_overflow_the_digest_budget(self):
        other = event("output", "Other", "x" * 140, package="other/pkg")
        report = (
            other * 100 + event("run", "TestFailure")
            + event("output", "TestFailure", "B" * 3100)
            + event("output", "TestFailure", "x") * 7
            + event("fail", "TestFailure") + other * 100
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        manifest = (stage / "manifest.txt").read_text()
        used = int(next(line.split("=", 1)[1] for line in manifest.splitlines()
                        if line.startswith("stored_bytes=")))
        unused = int(next(line.split("=", 1)[1] for line in manifest.splitlines()
                          if line.startswith("unused_bytes=")))
        self.assertLessEqual(used, 80000 - 65536)
        self.assertGreaterEqual(unused, 0)
        self.assertIn(event("fail", "TestFailure"), (stage / "failed-tests.jsonl").read_bytes())

    def test_failed_digest_publication_keeps_raw_evidence_and_budget(self):
        filler = event("output", "Other", "x" * 140, package="other/pkg")
        report = filler * 100 + event("output", "TestFailure", "FAILURE_CONTEXT")
        report += event("fail", "TestFailure") + filler * 100
        prelude = textwrap.dedent(
            """\
            from pathlib import Path
            real_replace = Path.replace
            def failing_replace(path, destination):
                if Path(destination).name == "failed-tests.jsonl":
                    raise OSError("simulated digest publication failure")
                return real_replace(path, destination)
            Path.replace = failing_replace
        """
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report}, prelude=prelude)
        self.assertFalse((stage / "failed-tests.jsonl").exists())
        self.assertTrue((stage / "ut-report/ut-report.json").is_file())
        manifest = (stage / "manifest.txt").read_text()
        self.assertIn("simulated digest publication failure", manifest)
        self.assertIn("unused_bytes=0", manifest)
        self.assertFalse(list(stage.parent.glob("ut-failures-*")))

    def test_package_failure_and_build_failure_are_preserved(self):
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        report = (
            filler * 60
            + (
                event("output", output="TEST_MAIN_SETUP_FAILED")
                + event("fail")
                + b'{"Action":"build-output","ImportPath":"example/build","Output":"BUILD_ERROR"}\n'
                + b'{"Action":"build-fail","ImportPath":"example/build"}\n'
            )
            + filler * 60
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        self.assertLess(
            (stage / "ut-report/ut-report.json").stat().st_size, len(report)
        )
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(b"TEST_MAIN_SETUP_FAILED", digest)
        self.assertIn(b"BUILD_ERROR", digest)
        self.assertIn(b"build-fail", digest)

    def test_scratch_log_does_not_truncate_a_report_that_fits(self):
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        timeout = event("output", "TestTimeout", "panic: test timed out")
        report = filler * 25 + timeout + filler * 25 + event("fail")
        stage, _ = self.collect(
            {
                "ut-report/ut-report.json": report,
                "scratch/run-UT.log": b"x" * 50000,
            }
        )
        self.assertEqual((stage / "ut-report/ut-report.json").read_bytes(), report)
        self.assertFalse((stage / "failed-tests.jsonl").exists())

    def test_complete_reports_do_not_need_a_digest_for_other_large_logs(self):
        report = event("output", "TestFailed", "ASSERTION") + event(
            "fail", "TestFailed"
        )
        stage, _ = self.collect(
            {
                "ut-report/ut-report.json": report,
                "ut-report/other.log": b"x" * 50000,
            }
        )
        self.assertEqual((stage / "ut-report/ut-report.json").read_bytes(), report)
        self.assertFalse((stage / "failed-tests.jsonl").exists())

    def test_unused_digest_space_preserves_other_context_with_bounded_copy(self):
        prelude = textwrap.dedent(
            """\
            import atexit, os
            from pathlib import Path
            real_open = Path.open
            copied = [0]
            class CountingReader:
                def __init__(self, stream): self.stream = stream
                def __enter__(self): return self
                def __exit__(self, *args): self.stream.close()
                def __getattr__(self, name): return getattr(self.stream, name)
                def read(self, size=-1):
                    chunk = self.stream.read(size)
                    copied[0] += len(chunk)
                    return chunk
            def counting_open(path, *args, **kwargs):
                stream = real_open(path, *args, **kwargs)
                if path.name == "ut-report.json" and args and args[0] == "rb":
                    return CountingReader(stream)
                return stream
            Path.open = counting_open
            atexit.register(lambda: (Path(os.environ["RUNNER_TEMP"]) / "copy-bytes").write_text(str(copied[0])))
        """
        )
        payload_budget = 80000 - 65536
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        context = event("output", "TestRunning", "OTHER_TEST_CONTEXT")
        prefix = filler * ((payload_budget * 7 // 16) // len(filler))
        report = prefix + context + filler * 100 + event("output", "TestFailure", "ASSERTION")
        report += event("fail", "TestFailure") + filler * 100
        stage, _ = self.collect({"ut-report/ut-report.json": report}, prelude=prelude)
        self.assertIn(b"ASSERTION", (stage / "failed-tests.jsonl").read_bytes())
        self.assertIn(context, (stage / "ut-report/ut-report.json").read_bytes())
        copied = int((stage.parent / "copy-bytes").read_text())
        self.assertGreater(copied, payload_budget)
        self.assertLessEqual(copied, 2 * payload_budget)
        manifest = (stage / "manifest.txt").read_text()
        unused = next(
            line for line in manifest.splitlines() if line.startswith("unused_bytes=")
        )
        self.assertEqual(int(unused.split("=", 1)[1]), 0)

    def test_missing_digest_reclaims_reserved_space_for_the_raw_report(self):
        payload_budget = 80000 - 65536
        filler = event("output", output="x" * 140)
        marker = event("output", output="BEFORE_CANCELLATION")
        prefix = filler * ((payload_budget * 7 // 16) // len(filler))
        report = prefix + marker + filler * 200
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        self.assertFalse((stage / "failed-tests.jsonl").exists())
        self.assertIn(marker, (stage / "ut-report/ut-report.json").read_bytes())
        self.assertIn("unused_bytes=0", (stage / "manifest.txt").read_text())

    def test_cancelled_run_without_failure_keeps_unfinished_test_context(self):
        filler = event("output", output="x" * 140, package="other/pkg")
        context = event("output", "TestRunning", "CONTEXT_BEFORE_CANCELLATION")
        for observed_run in (True, False):
            with self.subTest(observed_run=observed_run):
                run = event("run", "TestRunning") if observed_run else b""
                report = filler * 100 + run + context + filler * 100
                stage, _ = self.collect({"ut-report/ut-report.json": report})

                self.assertNotIn(context, (stage / "ut-report/ut-report.json").read_bytes())
                digest = (stage / "failed-tests.jsonl").read_bytes()
                self.assertIn(context, digest)
                self.assertIn(b"ut-report/ut-report.json", digest)
                self.assertIn(b"terminal outcome unconfirmed", digest)
                self.assertIn(b"source incomplete", digest)
                self.assertFalse(any(json.loads(line).get("Action") == "fail" for line in digest.splitlines()))

    def test_cancelled_package_setup_keeps_unfinished_output(self):
        filler = event("output", output="x" * 140, package="other/pkg")
        context = event("output", output="PACKAGE_INIT_DIAGNOSTIC")
        build = (json.dumps({"Action": "build-output", "ImportPath": "example/pkg [example/pkg.test]",
                             "Output": "BUILD_DIAGNOSTIC"}) + "\n").encode()
        for prefix, evidence in ((event("start"), context), (b"", build)):
            with self.subTest(action=json.loads(evidence).get("Action")):
                report = filler * 100 + prefix + evidence + filler * 100
                stage, _ = self.collect({"ut-report/ut-report.json": report})
                self.assertNotIn(evidence, (stage / "ut-report/ut-report.json").read_bytes())
                digest = (stage / "failed-tests.jsonl").read_bytes()
                self.assertIn(evidence, digest)
                self.assertIn(b"ut-report/ut-report.json", digest)
                self.assertIn(b"terminal outcome unconfirmed", digest)
                self.assertFalse(any(json.loads(line).get("Action") == "fail" for line in digest.splitlines()))

        complete = filler * 100 + event("start") + context + event("pass") + filler * 100
        stage, _ = self.collect({"ut-report/ut-report.json": complete})
        self.assertFalse((stage / "failed-tests.jsonl").exists())

    def test_completed_test_does_not_produce_unfinished_context(self):
        filler = event("output", output="x" * 140, package="other/pkg")
        report = (filler * 100 + event("run", "TestCompleted")
                  + event("output", "TestCompleted", "SUCCESS_CONTEXT")
                  + event("pass", "TestCompleted") + filler * 100)
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        self.assertFalse((stage / "failed-tests.jsonl").exists())

    def test_active_test_is_not_starved_by_unframed_output(self):
        filler = event("output", output="x" * 140, package="other/pkg")
        unframed = b"".join(event("output", f"TestUnknown{n}", "output") for n in range(1000))
        active = event("output", "TestActive", "ACTIVE_CONTEXT_AFTER_UNFRAMED")
        report = filler * 100 + unframed + event("run", "TestActive") + active + filler * 100
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        self.assertNotIn(active, (stage / "ut-report/ut-report.json").read_bytes())
        self.assertIn(active, (stage / "failed-tests.jsonl").read_bytes())

    def test_timeout_after_prior_output_survives_a_large_stack(self):
        other = event("output", "TestOther", "x" * 700, package="other/pkg")
        progress = event("output", "TestTimeout", "progress " + "p" * 180)
        panic = event("output", "TestTimeout", "panic: test timed out")
        stack = event("output", "TestTimeout", "goroutine stack " + "s" * 180)
        report = other * 750 + progress * 64 + panic + stack * 1400
        report += event("fail") + other * 750
        stage, _ = self.collect(
            {"ut-report/ut-report.json": report}, limit=1024 * 1024 + 65536
        )
        self.assertNotIn(
            b"panic: test timed out", (stage / "ut-report/ut-report.json").read_bytes()
        )
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertTrue(panic in digest, "timeout output missing from digest")
        self.assertTrue(event("fail") in digest, "package failure missing from digest")

    def test_runtime_failure_header_survives_verbose_output_and_stack(self):
        other = event("output", "Other", "x" * 140, package="other/pkg")
        progress = event("output", "TestRuntime", "progress " + "p" * 80)
        stack = event("output", "TestRuntime", "stack " + "s" * 140)
        run = event("run", "TestRuntime")
        for message in ("panic: test timed out", "fatal error: concurrent map writes", "WARNING: DATA RACE"):
            with self.subTest(message=message):
                header = event("output", "TestRuntime", message)
                report = (
                    other * 100 + run + progress * 100
                    + header + stack * 300 + event("fail") + other * 100
                )
                stage, _ = self.collect({"ut-report/ut-report.json": report})
                self.assertNotIn(header, (stage / "ut-report/ut-report.json").read_bytes())
                self.assertIn(header, (stage / "failed-tests.jsonl").read_bytes())

    def test_repeated_failures_keep_each_runtime_header_when_they_fit(self):
        filler = event("output", "Other", "x" * 140, package="other/pkg")
        run = event("run", "TestRepeated")
        progress = event("output", "TestRepeated", "progress " + "p" * 140)
        stack = event("output", "TestRepeated", "stack s")
        first = event("output", "TestRepeated", "panic: first invocation")
        second = event("output", "TestRepeated", "panic: test timed out")
        report = (filler * 100 + run + progress * 100 + first
                  + event("fail") + run + progress * 100 + second + stack * 1000
                  + event("fail") + filler * 100)
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        raw = (stage / "ut-report/ut-report.json").read_bytes()
        self.assertNotIn(first, raw)
        self.assertNotIn(second, raw)
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(first, digest)
        self.assertIn(second, digest)
        self.assertEqual(sum(json.loads(line).get("Action") == "fail" for line in digest.splitlines()), 2)

    def test_many_runtime_headers_are_bounded_and_keep_recent_evidence(self):
        filler = event("output", "Other", "x" * 140, package="other/pkg")
        report = filler * 100 + b"".join(
            event("run", "TestRepeated")
            + event("output", "TestRepeated", f"panic: invocation {n}")
            + event("fail", "TestRepeated")
            for n in range(100)
        ) + filler * 100
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(event("output", "TestRepeated", "panic: invocation 99"), digest)
        self.assertIn(b"Failure digest truncated", digest)

    def test_passed_tests_do_not_displace_package_timeout_evidence(self):
        other = event("output", "TestOther", "x" * 140, package="other/pkg")
        noise = event("output", "TestTimeout", "COMPLETED_RUN " + "p" * 140)
        panic = event("output", "TestTimeout", "panic: test timed out")
        stack = event("output", "TestTimeout", "goroutine stack " + "s" * 140)
        report = (
            other * 100
            + event("run", "TestTimeout") + noise * 100 + event("pass", "TestTimeout")
            + event("run", "TestTimeout") + panic + stack * 300 + event("fail")
            + other * 100
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        self.assertNotIn(panic, (stage / "ut-report/ut-report.json").read_bytes())
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(panic, digest)
        self.assertIn(event("fail"), digest)
        self.assertNotIn(b"COMPLETED_RUN", digest)

    def test_long_success_history_does_not_disable_timeout_context(self):
        other = event("output", "TestOther", "x" * 140, package="other/pkg")
        history = b"".join(
            event("run", f"TestPassed{n}") + event("pass", f"TestPassed{n}")
            for n in range(100)
        )
        panic = event("output", "TestTimeout", "panic: test timed out")
        stack = event("output", "TestTimeout", "stack " + "s" * 140)
        report = (
            other * 100 + history + event("run", "TestTimeout") + panic
            + stack * 300 + event("fail") + other * 100
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        self.assertNotIn(panic, (stage / "ut-report/ut-report.json").read_bytes())
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(panic, digest)
        self.assertIn(event("fail"), digest)
        self.assertNotIn(b"TestPassed", digest)

    def test_overlapping_test_runs_are_not_mistaken_for_a_completed_test(self):
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        pending = event("output", "TestConcurrent", "STILL_RUNNING")
        report = (
            filler * 100 + event("run", "TestConcurrent") * 2
            + event("pass", "TestConcurrent") + pending + event("fail") + filler * 100
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        self.assertIn(pending, (stage / "failed-tests.jsonl").read_bytes())

    def test_failed_attempts_survive_a_successful_attempt_of_the_same_test(self):
        filler = event("output", "Other", "x" * 140, package="other/pkg")
        first = event("output", "TestRepeated", "FIRST_FAILURE")
        second = event("output", "TestRepeated", "SECOND_FAILURE")
        passed = event("output", "TestRepeated", "PASSED_ATTEMPT")
        report = (
            filler * 100 + event("run", "TestRepeated") + first + event("fail", "TestRepeated")
            + event("run", "TestRepeated") + passed * 100 + event("pass", "TestRepeated")
            + event("run", "TestRepeated") + second + event("fail", "TestRepeated") + filler * 100
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(first, digest)
        self.assertIn(second, digest)
        self.assertNotIn(passed, digest)

    def test_overlapping_packages_keep_unfinished_test_evidence(self):
        filler = event("output", "Other", "x" * 140, package="other/pkg")
        evidence = event("output", "TestActive", "ACTIVE_CONTEXT")
        report = (
            filler * 100 + event("start") * 2 + event("run", "TestActive")
            + evidence + event("pass") + event("fail") + filler * 100
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        self.assertIn(evidence, (stage / "failed-tests.jsonl").read_bytes())

    def test_unfinished_tests_do_not_displace_each_others_timeout_evidence(self):
        other = event("output", "TestOther", "x" * 140, package="other/pkg")
        noise = event("output", "TestNoisy", "progress " + "p" * 140)
        panic = event("output", "TestTimeout", "panic: test timed out")
        stack = event("output", "TestTimeout", "goroutine stack " + "s" * 140)
        report = (
            other * 100 + event("run", "TestNoisy") + noise * 100
            + event("run", "TestTimeout") + panic + stack * 300 + event("fail")
            + other * 100
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(panic, digest)
        self.assertIn(event("fail"), digest)
        self.assertNotIn(panic, (stage / "ut-report/ut-report.json").read_bytes())

    def test_unfinished_contexts_do_not_displace_explicit_failures(self):
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        active = b"".join(event("run", f"Test{n}", package="p") for n in range(40))
        failure = event("output", "X", "F", package="p") + event("fail", "X", package="p")
        report = filler * 100 + active + event("fail", package="p") + failure + filler * 100
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(failure, digest)

    def test_unmerged_race_reports_keep_failure_evidence(self):
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        failure = event("output", "TestRace", "RACE_ASSERTION")
        report = filler * 100 + failure + event("fail", "TestRace") + filler * 100
        for family in ("light", "engine", "plan", "issues", "embedded", "embedded-batched"):
            for suffix in ("", ".00"):
                with self.subTest(family=family, suffix=suffix):
                    relative = f"scratch/run-{family}-race-report.out{suffix}"
                    stage, _ = self.collect(
                        {
                            "ut-report/ut-report.json": event("pass", "TestPrevious"),
                            relative: report,
                        }
                    )
                    self.assertNotIn(b"RACE_ASSERTION", (stage / relative).read_bytes())
                    self.assertIn(failure, (stage / "failed-tests.jsonl").read_bytes())

    def test_ready_race_report_does_not_duplicate_its_shards_in_digest(self):
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        failure = event("output", "TestRace", "RACE_ASSERTION") + event(
            "fail", "TestRace"
        )
        base = "scratch/run-engine-race-report.out"
        stage, _ = self.collect(
            {
                "ut-report/ut-report.json": event("pass", "TestPrevious"),
                base: filler * 100 + failure + filler * 100,
                base + ".ready": b"",
                base + ".0": failure,
            }
        )
        events = [
            json.loads(line)
            for line in (stage / "failed-tests.jsonl").read_bytes().splitlines()
        ]
        self.assertEqual(
            sum(
                e.get("Action") == "fail" and e.get("Test") == "TestRace"
                for e in events
            ),
            1,
        )

    def test_prebuilt_scratch_fallback_does_not_follow_symlinks(self):
        prelude = textwrap.dedent("""\
            import os
            from pathlib import Path
            workspace = Path(os.environ["GITHUB_WORKSPACE"])
            os.symlink(workspace / "scratch/private.txt", workspace / "scratch/run-issues-race-report.out.00")
        """)
        stage, _ = self.collect({"scratch/private.txt": "PRIVATE_VALUE"}, prelude=prelude)
        self.assertFalse((stage / "scratch/run-issues-race-report.out.00").exists())
        self.assertNotIn(b"PRIVATE_VALUE", b"".join(p.read_bytes() for p in stage.rglob("*") if p.is_file()))

    def test_unready_race_report_uses_shards_without_stale_base(self):
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        base = "scratch/run-plan-race-report.out"
        stage, _ = self.collect(
            {
                base: event("output", "TestOld", "STALE_BASE")
                + event("fail", "TestOld"),
                base
                + ".0": filler * 100
                + event("output", "TestRace", "SHARD_ASSERTION")
                + event("fail", "TestRace")
                + filler * 100,
                base + ".tmp.123": event("fail", "TestTemporary"),
            }
        )
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(b"SHARD_ASSERTION", digest)
        self.assertNotIn(b"STALE_BASE", digest)
        self.assertNotIn(b"TestTemporary", digest)

    def test_ready_without_base_marks_shards_as_non_authoritative(self):
        base = "scratch/run-engine-race-report.out"
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        failure = event("output", "TestRace", "SHARD_EVIDENCE") + event("fail", "TestRace")
        for report in (failure, filler * 100 + failure + filler * 100):
            with self.subTest(oversized=len(report) > 80000 - 65536):
                stage, _ = self.collect({base + ".ready": b"", base + ".0": report})
                manifest = (stage / "manifest.txt").read_text()
                self.assertIn("inconsistent_race_sources=1", manifest)
                self.assertIn("ready marker without base; shards are non-authoritative", manifest)
                if len(report) > 80000 - 65536:
                    digest = (stage / "failed-tests.jsonl").read_bytes()
                    self.assertIn(b"SHARD_EVIDENCE", digest)
                    self.assertIn(b"source incomplete", digest)
                    self.assertIn("generated=true", manifest)
                    self.assertIn("truncated=true", manifest)
                else:
                    self.assertEqual((stage / (base + ".0")).read_bytes(), report)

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
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        report = (
            filler * 50
            + b'{"Action":"fail","Package":"p","Test":{"malformed":true}}\n'
            + b'{"Action":"fail","Package":["invalid"],"Test":"Test"}\n'
            + b'{"Action":"fail","Package":"p","Test":'
            + b"9" * 5000
            + b"}\n"
            + b"not-json\n"
            + event("output", "TestBroken", "REAL_FAILURE")
            + event("fail", "TestBroken")
            + b'{"partial":'
            + b"\n"
            + filler * 50
        )
        stage, _ = self.collect(
            {
                "ut-report/top.txt": b"top",
                "ut-report/ut-report.json": report,
            }
        )
        self.assertEqual((stage / "ut-report/top.txt").read_bytes(), b"top")
        self.assertLess(
            (stage / "ut-report/ut-report.json").stat().st_size, len(report)
        )
        self.assertIn(b"REAL_FAILURE", (stage / "failed-tests.jsonl").read_bytes())
        self.assertTrue((stage / "manifest.txt").is_file())

    def test_malformed_record_disables_unproven_completed_windows(self):
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        evidence = event("output", "TestUncertain", "UNCERTAIN_EVIDENCE")
        report = (
            filler * 100 + event("run", "TestUncertain") + evidence
            + b"not-json\n" + event("pass", "TestUncertain") + event("fail") + filler * 100
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(evidence, digest)
        self.assertIn(b"source incomplete", digest)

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

    def test_valid_unterminated_event_is_retained_but_marked_incomplete(self):
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        failure = event("output", "TestPartial", "UNFRAMED_ASSERTION")
        report = filler * 100 + failure + filler * 100
        report += event("fail", "TestPartial").rstrip(b"\n")
        stage, _ = self.collect({"ut-report/ut-report.json": report})
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(failure, digest)
        self.assertIn(event("fail", "TestPartial"), digest)
        self.assertIn(b"Failure digest truncated", digest)

    def test_report_shrinking_between_digest_passes_is_marked_incomplete(self):
        prefix = event("output", "TestFailure", "early output")
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        report = prefix + filler * 100 + event("fail", "TestFailure") + filler * 100
        prelude = textwrap.dedent(
            """\
            import inspect, os
            from pathlib import Path
            real_open, scans = Path.open, [0]
            def shrinking_open(path, *args, **kwargs):
                if path.name == "ut-report.json" and any(
                    frame.function == "report_events" for frame in inspect.stack()
                ):
                    scans[0] += 1
                    if scans[0] == 2:
                        os.truncate(path, PREFIX_BYTES)
                return real_open(path, *args, **kwargs)
            Path.open = shrinking_open
        """
        ).replace("PREFIX_BYTES", str(len(prefix)))
        stage, _ = self.collect({"ut-report/ut-report.json": report}, prelude=prelude)
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(b"early output", digest)
        self.assertIn(b"Failure digest truncated", digest)

    def test_replaced_report_does_not_apply_stale_success_windows(self):
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        report = (
            filler * 100 + event("run", "TestChanged")
            + event("output", "TestChanged", "PAST_SUCCESS")
            + event("pass", "TestChanged") + event("fail") + filler * 100
        )
        prelude = textwrap.dedent(
            """\
            import inspect
            from pathlib import Path
            real_open, scans = Path.open, [0]
            def replacing_open(path, *args, **kwargs):
                if path.name == "ut-report.json" and any(
                    frame.function == "report_events" for frame in inspect.stack()
                ):
                    scans[0] += 1
                    if scans[0] == 2:
                        replacement = path.with_suffix(".new")
                        data = path.read_bytes().replace(b"PAST_SUCCESS", b"ACTIVE_ERROR")
                        data = data.replace(b'"Action": "pass"', b'"Action": "noop"')
                        replacement.write_bytes(data)
                        replacement.replace(path)
                return real_open(path, *args, **kwargs)
            Path.open = replacing_open
        """
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report}, prelude=prelude)
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(b"ACTIVE_ERROR", digest)
        self.assertIn(b"source incomplete", digest)

    def test_growth_before_copy_or_scan_keeps_new_failure_and_marks_incomplete(self):
        filler = event("output", "Other", "x" * 140, package="other/pkg")
        old = event("output", "TestOld", "OLD_FAILURE") + event("fail", "TestOld")
        late = event("output", "TestLate", "LATE_FAILURE") + event("fail", "TestLate")
        payload = repr(late + filler * 100)
        for count, trigger in ((10, "copy_file"), (33, "copy_file"), (100, "copy_file"), (100, "report_events")):
            with self.subTest(initial_count=count, trigger=trigger):
                prelude = textwrap.dedent(
                    """\
                    import inspect, os
                    from pathlib import Path
                    real_open, added = Path.open, [False]
                    def growing_open(path, *args, **kwargs):
                        if path.name == "ut-report.json" and not added[0] and any(
                            frame.function == TRIGGER for frame in inspect.stack()
                        ):
                            added[0] = True
                            fd = os.open(path, os.O_WRONLY | os.O_APPEND)
                            try: os.write(fd, APPENDED)
                            finally: os.close(fd)
                        return real_open(path, *args, **kwargs)
                    Path.open = growing_open
                """
                ).replace("TRIGGER", repr(trigger)).replace("APPENDED", payload)
                report = filler * count + old + filler * count
                stage, _ = self.collect({"ut-report/ut-report.json": report}, prelude=prelude)
                digest = (stage / "failed-tests.jsonl").read_bytes()
                self.assertIn(late, digest)
                self.assertIn(b"source incomplete", digest)

    def test_growth_near_budget_reserves_only_the_actual_digest_size(self):
        filler = event("output", "Other", "x" * 140, package="other/pkg")
        old = event("output", "TestOld", "OLD_FAILURE") + event("fail", "TestOld")
        late = event("output", "TestLate", "LATE_FAILURE") + event("fail", "TestLate")
        report = filler * 33 + old + filler * 33
        prelude = textwrap.dedent(
            """\
            import atexit, inspect, os
            from pathlib import Path
            real_open, added, copied = Path.open, [False], [0]
            class CountingReader:
                def __init__(self, stream): self.stream = stream
                def __enter__(self): return self
                def __exit__(self, *args): self.stream.close()
                def __getattr__(self, name): return getattr(self.stream, name)
                def read(self, size=-1):
                    chunk = self.stream.read(size)
                    copied[0] += len(chunk)
                    return chunk
            def growing_open(path, *args, **kwargs):
                copying = path.name == "ut-report.json" and any(
                    frame.function == "copy_file" for frame in inspect.stack()
                )
                if copying and not added[0]:
                    added[0] = True
                    fd = os.open(path, os.O_WRONLY | os.O_APPEND)
                    try: os.write(fd, APPENDED)
                    finally: os.close(fd)
                stream = real_open(path, *args, **kwargs)
                return CountingReader(stream) if copying else stream
            Path.open = growing_open
            atexit.register(lambda: (Path(os.environ["RUNNER_TEMP"]) / "copy-bytes").write_text(str(copied[0])))
        """
        ).replace("APPENDED", repr(late + filler * 100))
        stage, _ = self.collect({"ut-report/ut-report.json": report}, prelude=prelude)
        self.assertIn(late, (stage / "failed-tests.jsonl").read_bytes())
        copied = int((stage.parent / "copy-bytes").read_text())
        self.assertLessEqual(copied, 2 * (80000 - 65536))

    def test_live_prebuilt_digest_is_marked_non_authoritative(self):
        filler = event("output", "Other", "x" * 140, package="other/pkg")
        failure = event("output", "TestFailure", "LIVE_FAILURE") + event("fail", "TestFailure")
        directory = "ut-report/live-prebuilt-20261208120000"
        stage, _ = self.collect({
            f"{directory}/origin.txt": "state=live, non-authoritative; writers may still change these files\n",
            f"{directory}/live.00.jsonl": filler * 100 + failure + filler * 100,
        })
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(failure, digest)
        self.assertIn(b"source incomplete", digest)
        self.assertIn("source_live=true", (stage / "manifest.txt").read_text())

    def test_failed_prebuilt_partial_origin_marks_the_digest_incomplete(self):
        filler = event("output", output="x" * 140, package="other/pkg")
        failure = (event("run", "TestFailure") + event("output", "TestFailure", "ASSERTION")
                   + event("fail", "TestFailure"))
        directory = "ut-report/failed-prebuilt-20261208120000"
        report = f"{directory}/batch-00.jsonl"
        for states, incomplete in (("complete", False), ("", True), ("live-potentially-partial", True),
                                   ("live-potentially-partial complete", True)):
            with self.subTest(states=states):
                origin = "".join(f"package=p batch=0 source=scratch/report state={state}\n"
                                 for state in states.split())
                stage, _ = self.collect({
                    report: filler * 100 + failure + filler * 100,
                    f"{directory}/origin.txt": origin,
                })
                digest = (stage / "failed-tests.jsonl").read_bytes()
                self.assertIn(b"ASSERTION", digest)
                self.assertEqual(b"source incomplete" in digest, incomplete)
                self.assertEqual("source_incomplete=true" in (stage / "manifest.txt").read_text(), incomplete)

    def test_changed_failed_prebuilt_provenance_marks_the_digest_incomplete(self):
        filler = event("output", output="x" * 140, package="other/pkg")
        failure = event("run", "TestFailure") + event("output", "TestFailure", "ASSERTION")
        failure += event("fail", "TestFailure")
        directory = "ut-report/failed-prebuilt-20261208120000"
        report, origin = f"{directory}/batch-00.jsonl", f"{directory}/origin.txt"
        for during_expansion in (False, True):
            with self.subTest(during_expansion=during_expansion):
                prelude = textwrap.dedent(f"""\
                    import inspect, os
                    from pathlib import Path
                    workspace = Path(os.environ["GITHUB_WORKSPACE"])
                    report_path, origin_path = workspace / {report!r}, workspace / {origin!r}
                    real_open, changed = Path.open, [False]
                    def changing_open(path, *args, **kwargs):
                        expanding = any(frame.function == "copy_file" and frame.frame.f_locals.get("minimum", 0)
                                        for frame in inspect.stack())
                        if (path == report_path and args and args[0] == "rb" and not changed[0]
                                and expanding == {during_expansion!r}):
                            changed[0] = True
                            with real_open(origin_path, "ab") as stream:
                                stream.write(b"state=live-potentially-partial\\n")
                        return real_open(path, *args, **kwargs)
                    Path.open = changing_open
                """)
                stage, _ = self.collect({report: filler * 100 + failure + filler * 100,
                                         origin: "state=complete\n"}, prelude=prelude)
                if not during_expansion:
                    self.assertIn(b"source incomplete", (stage / "failed-tests.jsonl").read_bytes())
                manifest = (stage / "manifest.txt").read_text()
                self.assertIn("source_incomplete=true", manifest)
                self.assertIn("failed-tests.jsonl\tgenerated=true", manifest)
                self.assertIn("truncated=true", next(line for line in manifest.splitlines()
                                                     if line.startswith("failed-tests.jsonl\t")))

    def test_hardlinked_reports_share_budget_and_fall_back_to_a_readable_alias(self):
        filler = event("output", output="x" * 120, package="pkg")
        a = event("start", package="pkg") + filler * 40
        b = event("start", package="pkg") + filler * 20
        b += event("output", output="UNIQUE_BATCH_CONTEXT", package="pkg") + filler * 20
        directory = "ut-report/failed-prebuilt-20261208120000"
        first = f"{directory}/batch-00.jsonl"
        second = f"{directory}/batch-01.jsonl"
        alias = "ut-report/live-prebuilt-20261208120000/live.00.jsonl"
        scratch_alias = "scratch/run-issues-race-report.out.00"
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable):
                prelude = textwrap.dedent(f"""\
                    import os
                    from pathlib import Path
                    root = Path(os.environ["GITHUB_WORKSPACE"])
                    alias = root / {alias!r}
                    alias.parent.mkdir(parents=True, exist_ok=True)
                    os.link(root / {first!r}, alias)
                    scratch_alias = root / {scratch_alias!r}
                    scratch_alias.parent.mkdir(parents=True, exist_ok=True)
                    os.link(root / {first!r}, scratch_alias)
                    real_open = Path.open
                    def selected_open(path, *args, **kwargs):
                        if {unreadable!r} and path == root / {first!r} and args and args[0] == "rb":
                            raise PermissionError("simulated inaccessible alias")
                        return real_open(path, *args, **kwargs)
                    Path.open = selected_open
                """)
                stage, root = self.collect({first: a, second: b}, prelude=prelude)
                self.assertTrue(os.path.samefile(root / first, root / alias))
                self.assertEqual((stage / first).read_bytes(), a)
                self.assertEqual((stage / second).read_bytes(), b)
                self.assertFalse((stage / alias).exists())
                manifest = (stage / "manifest.txt").read_text()
                self.assertIn(f"{alias}\talias_of={first}", manifest)
                self.assertIn(f"{scratch_alias}\talias_of={first}", manifest)
                self.assertIn("source_incomplete=true", manifest)
                self.assertFalse((stage / "failed-tests.jsonl").exists())

    def test_hardlink_replacement_marks_the_frozen_snapshot_incomplete(self):
        filler = event("output", output="x" * 140, package="other/pkg")
        report = filler * 100 + event("run", "TestFailure")
        report += event("output", "TestFailure", "OLD_ASSERTION") + event("fail", "TestFailure") + filler * 100
        directory = "ut-report/failed-prebuilt-20261208120000"
        source = f"{directory}/batch-00.jsonl"
        alias = "ut-report/alias.jsonl"
        prelude = textwrap.dedent(f"""\
            import os
            from pathlib import Path
            root = Path(os.environ["GITHUB_WORKSPACE"])
            original_path, alias_path = root / {source!r}, root / {alias!r}
            os.link(original_path, alias_path)
            real_open, replaced = Path.open, [False]
            def replacing_open(path, *args, **kwargs):
                if path == original_path and args and args[0] == "rb" and not replaced[0]:
                    replaced[0] = True
                    with real_open(path, "rb") as stream: data = stream.read()
                    replacement = path.with_suffix(".new")
                    replacement.write_bytes(data.replace(b"OLD_ASSERTION", b"NEW_ASSERTION"))
                    os.replace(replacement, path)
                return real_open(path, *args, **kwargs)
            Path.open = replacing_open
        """)
        stage, _ = self.collect({source: report, f"{directory}/origin.txt": "state=complete\n"}, prelude=prelude)
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(b"OLD_ASSERTION", digest)
        self.assertIn(b"source incomplete", digest)
        self.assertIn("source_changed=true", (stage / "manifest.txt").read_text())

    def test_unreadable_report_uses_hardlink_for_copy_and_digest(self):
        filler = event("output", output="x" * 140, package="other/pkg")
        failure = event("run", "TestFailure") + event("output", "TestFailure", "ALIAS_ASSERTION")
        failure += event("fail", "TestFailure")
        source = "ut-report/failed-prebuilt-20261208120000/batch-00.jsonl"
        alias = "scratch/run-issues-race-report.out.00"
        prelude = textwrap.dedent(f"""\
            import os
            from pathlib import Path
            workspace = Path(os.environ["GITHUB_WORKSPACE"])
            original_path, alias_path = workspace / {source!r}, workspace / {alias!r}
            alias_path.parent.mkdir(parents=True, exist_ok=True)
            os.link(original_path, alias_path)
            real_open = Path.open
            def inaccessible_open(path, *args, **kwargs):
                if path == original_path and args and args[0] == "rb":
                    raise PermissionError("simulated inaccessible original path")
                return real_open(path, *args, **kwargs)
            Path.open = inaccessible_open
        """)
        stage, _ = self.collect({source: filler * 100 + failure + filler * 100}, prelude=prelude)
        self.assertNotIn(b"ALIAS_ASSERTION", (stage / source).read_bytes())
        self.assertIn(failure, (stage / "failed-tests.jsonl").read_bytes())

    def test_live_source_keeps_unfinished_context_for_failure_in_another_source(self):
        filler = event("output", "Other", "x" * 140, package="other/pkg")
        context = event("output", "TestFailure", "LIVE_BEFORE_FAILURE")
        directory = "ut-report/live-prebuilt-20261208120000"
        live = f"{directory}/live.00.jsonl"
        for observed_run in (True, False):
            with self.subTest(observed_run=observed_run):
                run = event("run", "TestFailure") if observed_run else b""
                stage, _ = self.collect({
                    live: filler * 100 + run + context + filler * 100,
                    "ut-report/ut-report.json": filler * 100 + event("fail", "TestFailure") + filler * 100,
                })
                self.assertNotIn(context, (stage / live).read_bytes())
                digest = (stage / "failed-tests.jsonl").read_bytes()
                self.assertIn(context, digest)
                self.assertIn(live.encode(), digest)
                self.assertIn(b"terminal outcome unconfirmed", digest)
                self.assertEqual(sum(json.loads(line).get("Action") == "fail" for line in digest.splitlines()), 1)

    def test_replacement_uses_the_first_staged_descriptor_as_baseline(self):
        snapshot = "ut-report/ut-report.json"
        padding = event("output", package="other/pkg", output="p" * 200) * 12
        original = padding + event("output", "TestOld", "ORIGINAL_TAIL")
        failure = (event("run", "TestCopy") + event("output", "TestCopy", "NEW_ASSERT")
                   + event("fail", "TestCopy") + event("fail"))
        published = padding * 2 + failure + padding * 2
        for mode in ("expand", "digest", "already_open"):
            with self.subTest(mode=mode):
                # Publish before the first open, or return an already-open old
                # descriptor to ensure that the path alone cannot select the baseline.
                prelude = textwrap.dedent(f"""
                    import inspect
                    from pathlib import Path
                    real_open = Path.open
                    def publish(path, *args, **kwargs):
                        if path.name == "ut-report.json" and args == ("rb",) and any(
                            f.function == "copy_file" and not f.frame.f_locals["minimum"]
                            for f in inspect.stack()
                        ):
                            old = real_open(path, "rb") if {mode!r} == "already_open" else None
                            new = path.with_suffix(".new")
                            new.write_bytes({published!r})
                            new.replace(path)
                            if old is not None:
                                return old
                        return real_open(path, *args, **kwargs)
                    Path.open = publish
                """)
                budget = len(original) if mode == "digest" else len(published)
                stage, _ = self.collect({snapshot: original}, limit=65536 + budget, prelude=prelude)
                manifest = (stage / "manifest.txt").read_text()
                self.assertIn("source_changed=true", manifest)
                raw = (stage / snapshot).read_bytes()
                if mode == "already_open":
                    self.assertEqual(raw, original)
                    self.assertIn("error=source changed", manifest)
                else:
                    self.assertNotIn("error=", manifest)
                    if mode == "digest":
                        self.assertIn(failure, (stage / "failed-tests.jsonl").read_bytes())
                        self.assertIn(b"UT diagnostic file truncated", raw)
                    else:
                        self.assertEqual(raw, published)

    def test_same_size_replacement_before_first_scan_is_marked_incomplete(self):
        filler = event("output", "Other", "x" * 140, package="other/pkg")
        report = filler * 100 + event("output", "TestFailure", "OLD_FAILURE")
        report += event("fail", "TestFailure") + filler * 100
        prelude = textwrap.dedent(
            """\
            import inspect, os
            from pathlib import Path
            real_open, replaced = Path.open, [False]
            def replacing_open(path, *args, **kwargs):
                if path.name == "ut-report.json" and not replaced[0] and any(
                    frame.function == "copy_file" for frame in inspect.stack()
                ):
                    replaced[0] = True
                    with real_open(path, "rb") as source: data = source.read()
                    replacement = path.with_suffix(".new")
                    replacement.write_bytes(data.replace(b"OLD_FAILURE", b"NEW_FAILURE"))
                    os.replace(replacement, path)
                return real_open(path, *args, **kwargs)
            Path.open = replacing_open
        """
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report}, prelude=prelude)
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(b"NEW_FAILURE", digest)
        self.assertIn(b"source incomplete", digest)
        self.assertIn("source_changed=true", (stage / "manifest.txt").read_text())

    def test_growth_after_collection_snapshot_is_visible_in_manifest(self):
        report = event("output", "TestRunning", "initial output")
        prelude = textwrap.dedent(
            """\
            import inspect, os
            from pathlib import Path
            real_stat, added = Path.stat, [False]
            def growing_stat(path, *args, **kwargs):
                if path.name == "ut-report.json" and not added[0] and any(
                    frame.function == "write_manifest" and frame.frame.f_locals.get("complete")
                    for frame in inspect.stack()
                ):
                    added[0] = True
                    fd = os.open(path, os.O_WRONLY | os.O_APPEND)
                    try: os.write(fd, b"later output\\n")
                    finally: os.close(fd)
                return real_stat(path, *args, **kwargs)
            Path.stat = growing_stat
        """
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report}, prelude=prelude)
        manifest = (stage / "manifest.txt").read_text()
        source = next(line for line in manifest.splitlines() if line.startswith("ut-report/ut-report.json\t"))
        self.assertIn("truncated=true", source)
        self.assertIn("source_changed=true", source)
        observed_size = len(report) + len(b"later output\n")
        self.assertIn(f"observed_bytes={observed_size}", source)

    def test_report_changed_during_first_scan_is_marked_incomplete(self):
        filler = event("output", "TestOther", "x" * 140, package="other/pkg")
        report = filler * 100 + event("output", "TestFailure", "ASSERTION")
        report += event("fail", "TestFailure") + filler * 100
        prelude = textwrap.dedent(
            """\
            import inspect, os
            from pathlib import Path
            real_open, scanned = Path.open, [False]
            class AppendingReader:
                def __init__(self, stream, path): self.stream, self.path = stream, path
                def __enter__(self): return self
                def __exit__(self, *args): self.stream.close()
                def __getattr__(self, name): return getattr(self.stream, name)
                def readline(self, size=-1):
                    if not scanned[0]:
                        scanned[0] = True
                        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND)
                        try: os.write(fd, b'{}\\n')
                        finally: os.close(fd)
                    return self.stream.readline(size)
            def appending_open(path, *args, **kwargs):
                stream = real_open(path, *args, **kwargs)
                if path.name == "ut-report.json" and any(
                    frame.function == "report_events" for frame in inspect.stack()
                ) and not scanned[0]:
                    return AppendingReader(stream, path)
                return stream
            Path.open = appending_open
        """
        )
        stage, _ = self.collect({"ut-report/ut-report.json": report}, prelude=prelude)
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(b"ASSERTION", digest)
        self.assertIn(b"source incomplete", digest)

    def test_unreadable_source_does_not_consume_another_reports_budget(self):
        filler = event("output", "TestBatch", "x" * 140)
        batch = (
            filler * 25
            + event("output", "TestBatch", "BATCH_ASSERTION")
            + filler * 25
            + event("fail", "TestBatch")
        )
        stage, _ = self.collect(
            {
                "ut-report/ut-report.json": b"x" * 40000,
                "ut-report/failed-prebuilt-run/batch-00.jsonl": batch,
                "scratch/run-UT.log": b"x" * 40000,
            },
            prelude=UNREADABLE_REPORT,
        )
        self.assertEqual(
            (stage / "ut-report/failed-prebuilt-run/batch-00.jsonl").read_bytes(), batch
        )
        self.assertFalse((stage / "failed-tests.jsonl").exists())

    def test_read_error_reclaims_space_for_complete_failed_batch_before_summary(self):
        batch = event("output", "TestBatch", "x" * 140) * 24
        batch += event("output", "TestBatch", "BATCH_ASSERTION") + event("fail", "TestBatch")
        relative = "ut-report/failed-prebuilt-run/batch-00.jsonl"
        stage, _ = self.collect(
            {"ut-report/top.txt": b"s" * 10000, "ut-report/ut-report.json": b"x" * 50000, relative: batch},
            prelude=UNREADABLE_REPORT,
        )
        self.assertEqual((stage / relative).read_bytes(), batch)
        self.assertFalse((stage / "failed-tests.jsonl").exists())

    def test_unreadable_report_does_not_abort_digest_for_a_large_batch(self):
        filler = event("output", "TestBatch", "x" * 140)
        batch = (
            filler * 200
            + event("output", "TestBatch", "LARGE_BATCH_ASSERTION")
            + event("fail", "TestBatch")
        )
        stage, _ = self.collect(
            {
                "ut-report/ut-report.json": b"x" * 40000,
                "ut-report/failed-prebuilt-run/batch-00.jsonl": batch,
            },
            prelude=UNREADABLE_REPORT,
        )
        self.assertIn(
            b"LARGE_BATCH_ASSERTION", (stage / "failed-tests.jsonl").read_bytes()
        )
        self.assertIn("simulated read failure", (stage / "manifest.txt").read_text())

    def test_unused_space_is_reclaimed_for_an_early_summary(self):
        summary = b"s" * 10000
        stage, _ = self.collect(
            {
                "ut-report/top.txt": summary,
                "ut-report/ut-report.json": b"x" * 50000,
                "scratch/run-UT.log": b"x" * 10000,
            },
            prelude=UNREADABLE_REPORT,
        )
        self.assertEqual((stage / "ut-report/top.txt").read_bytes(), summary)

    def test_partial_read_failure_preserves_and_accounts_for_copied_bytes(self):
        prelude = textwrap.dedent(
            """\
            from pathlib import Path
            real_open = Path.open
            class FailingReader:
                def __init__(self, stream): self.stream, self.calls = stream, 0
                def __enter__(self): return self
                def __exit__(self, *args): self.stream.close()
                def __getattr__(self, name): return getattr(self.stream, name)
                def read(self, size=-1):
                    self.calls += 1
                    if self.calls == 2:
                        raise OSError("simulated partial read failure")
                    return self.stream.read(size)
            def failing_open(path, *args, **kwargs):
                stream = real_open(path, *args, **kwargs)
                if path.name == "ut-report.json" and args and args[0] == "rb":
                    return FailingReader(stream)
                return stream
            Path.open = failing_open
        """
        )
        report = b"EARLY_ASSERTION\n" + b"x" * (2 * 1024 * 1024)
        cases = (
            (
                "full",
                4 * 1024 * 1024,
                {"ut-report/failed-prebuilt-run/batch-00.jsonl": b"batch evidence"},
                b"EARLY_ASSERTION",
            ),
            (
                "tail",
                1024 * 1024 + 65536,
                {"scratch/run-UT.log": b"s" * (1024 * 1024)},
                b"UT diagnostic file truncated",
            ),
        )
        for name, limit, extra, expected in cases:
            with self.subTest(name=name):
                stage, root = self.collect(
                    {"ut-report/ut-report.json": report, **extra},
                    limit=limit,
                    prelude=prelude,
                )
                partial = stage / "incomplete/ut-report/ut-report.json"
                self.assertIn(expected, partial.read_bytes())
                self.assertEqual(
                    (root / "ut-report/ut-report.json").read_bytes(), report
                )
                manifest = (stage / "manifest.txt").read_text()
                self.assertIn("simulated partial read failure", manifest)
                self.assertIn(
                    "partial_path=incomplete/ut-report/ut-report.json", manifest
                )
                stored = sum(
                    p.stat().st_size
                    for p in stage.rglob("*")
                    if p.is_file() and p.name != "manifest.txt"
                )
                self.assertIn(f"stored_bytes={stored}\n", manifest)
                if name == "full":
                    self.assertEqual(
                        (
                            stage / "ut-report/failed-prebuilt-run/batch-00.jsonl"
                        ).read_bytes(),
                        b"batch evidence",
                    )

    def test_timeout_during_copy_leaves_incomplete_report_ready_to_upload(self):
        report = b"EARLY_ASSERTION\n" + b"x" * (2 * 1024 * 1024)
        prelude = textwrap.dedent(
            """\
            import os, time
            from pathlib import Path
            real_open = Path.open
            class SlowReader:
                def __init__(self, stream): self.stream, self.calls = stream, 0
                def __enter__(self): return self
                def __exit__(self, *args): self.stream.close()
                def __getattr__(self, name): return getattr(self.stream, name)
                def read(self, size=-1):
                    self.calls += 1
                    if self.calls == 2:
                        (Path(os.environ["RUNNER_TEMP"]) / "copy-started").touch()
                        time.sleep(30)
                    return self.stream.read(size)
            def slow_open(path, *args, **kwargs):
                stream = real_open(path, *args, **kwargs)
                if path.name == "ut-report.json" and args and args[0] == "rb":
                    return SlowReader(stream)
                return stream
            Path.open = slow_open
        """
        )
        for interrupt in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(interrupt=interrupt):
                stage, _ = self.collect_interrupted(
                    {"ut-report/ut-report.json": report},
                    prelude,
                    "copy-started",
                    limit=4 * 1024 * 1024,
                    interrupt=interrupt,
                )
                partials = [p for p in (stage / "incomplete").rglob("*") if p.is_file()]
                self.assertTrue(
                    any(b"EARLY_ASSERTION" in p.read_bytes() for p in partials)
                )
                self.assertIn(
                    "collection_complete=false", (stage / "manifest.txt").read_text()
                )

    def test_timeout_during_scan_leaves_raw_reports_ready_to_upload(self):
        report = event("output", "TestSlow", "x" * 200) * 150
        report += event("output", "TestSlow", "TAIL_EVIDENCE") + event(
            "fail", "TestSlow"
        )
        prelude = textwrap.dedent(
            """\
            import inspect, os, time
            from pathlib import Path
            real_open = Path.open
            def slow_open(path, *args, **kwargs):
                if path.name == "ut-report.json" and any(
                    frame.function == "report_events" for frame in inspect.stack()
                ):
                    (Path(os.environ["RUNNER_TEMP"]) / "scan-started").touch()
                    time.sleep(30)
                return real_open(path, *args, **kwargs)
            Path.open = slow_open
        """
        )
        stage, _ = self.collect_interrupted(
            {"ut-report/top.txt": "early summary", "ut-report/ut-report.json": report},
            prelude,
            "scan-started",
        )
        self.assertEqual((stage / "ut-report/top.txt").read_text(), "early summary")
        self.assertIn(
            b"TAIL_EVIDENCE", (stage / "ut-report/ut-report.json").read_bytes()
        )
        self.assertIn("collection_complete=false", (stage / "manifest.txt").read_text())
        self.assertFalse(list((stage / "incomplete").rglob("*.*")))

    def test_interrupted_expansion_keeps_the_staged_raw_report(self):
        report = event("output", "TestSlow", "x" * 200) * 150
        report += event("output", "TestSlow", "TAIL_EVIDENCE")
        prelude = textwrap.dedent(
            """\
            import inspect, os, time
            from pathlib import Path
            real_open = Path.open
            def slow_open(path, *args, **kwargs):
                if path.name == "ut-report.json" and any(
                    frame.function == "copy_file" and frame.frame.f_locals.get("minimum", 0)
                    for frame in inspect.stack()
                ):
                    (Path(os.environ["RUNNER_TEMP"]) / "expansion-started").touch()
                    time.sleep(30)
                return real_open(path, *args, **kwargs)
            Path.open = slow_open
        """
        )
        for failure in (b"", event("fail", "TestSlow")):
            with self.subTest(has_failure=bool(failure)):
                stage, _ = self.collect_interrupted(
                    {"ut-report/ut-report.json": report + failure}, prelude, "expansion-started"
                )
                self.assertIn(b"TAIL_EVIDENCE", (stage / "ut-report/ut-report.json").read_bytes())
                self.assertTrue((stage / "failed-tests.jsonl").exists())
                self.assertIn("collection_complete=false", (stage / "manifest.txt").read_text())

    def test_interrupted_shrink_keeps_the_original_staged_report(self):
        filler = event("output", "Other", "x" * 140, package="other/pkg")
        failure = event("output", "TestFailure", "LATE_FAILURE") + event("fail", "TestFailure")
        report = filler * 33 + event("fail", "TestOld") + filler * 33
        prelude = textwrap.dedent(
            """\
            import inspect, os, time
            from pathlib import Path
            real_open, added = Path.open, [False]
            def growing_open(path, *args, **kwargs):
                if path.name == "ut-report.json":
                    for frame in inspect.stack():
                        if frame.function != "copy_file": continue
                        if frame.frame.f_locals["allowed"] < frame.frame.f_locals["minimum"]:
                            (Path(os.environ["RUNNER_TEMP"]) / "shrink-started").touch()
                            time.sleep(30)
                        if not added[0]:
                            added[0] = True
                            fd = os.open(path, os.O_WRONLY | os.O_APPEND)
                            try: os.write(fd, APPENDED)
                            finally: os.close(fd)
                        break
                return real_open(path, *args, **kwargs)
            Path.open = growing_open
        """
        ).replace("APPENDED", repr(failure + filler * 100))
        stage, _ = self.collect_interrupted(
            {"ut-report/ut-report.json": report}, prelude, "shrink-started"
        )
        self.assertEqual((stage / "ut-report/ut-report.json").read_bytes(), report)
        self.assertIn("collection_complete=false", (stage / "manifest.txt").read_text())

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

    def test_scratch_filename_is_not_mistaken_for_a_batch_report(self):
        report = event("output", "TestFailure", "x" * 140) * 200
        report += event("output", "TestFailure", "EXPECTED_ASSERTION")
        report += event("fail", "TestFailure")
        stage, _ = self.collect(
            {
                "ut-report/ut-report.json": report,
                "scratch/failed-prebuilt-run/batch.jsonl-UT.log": b"scratch",
            }
        )
        self.assertIn(
            b"EXPECTED_ASSERTION", (stage / "failed-tests.jsonl").read_bytes()
        )

    def test_nonempty_snapshot_does_not_mask_an_independent_aggregate(self):
        source = "scratch/runner/20261208120000-UT-Report.out"
        snapshot = "ut-report/ut-report.json"
        prefix = event("start")
        failure = event("output", "TestCopy", "MISSING_ASSERTION") + event("fail", "TestCopy")
        stage, _ = self.collect({snapshot: prefix, source: prefix + failure})
        self.assertEqual((stage / source).read_bytes(), prefix + failure)
        self.assertEqual((stage / snapshot).read_bytes(), prefix)

    def test_scratch_alias_does_not_consume_the_budget_twice(self):
        source = "scratch/runner-UT-Report.out"
        report = event("output", "TestCopy", "x" * 10000)
        stage, _ = self.collect({"ut-report/ut-report.json": report}, prelude=textwrap.dedent("""
            import os
            from pathlib import Path
            root = Path(os.environ["GITHUB_WORKSPACE"])
            (root / "scratch").mkdir()
            os.link(root / "ut-report/ut-report.json", root / "scratch/runner-UT-Report.out")
        """))
        self.assertEqual((stage / "ut-report/ut-report.json").read_bytes(), report)
        self.assertFalse((stage / source).exists())
        self.assertIn(source + "\talias_of=ut-report/ut-report.json", (stage / "manifest.txt").read_text())

    def test_interrupt_during_copy_comparison_keeps_staged_diagnostics(self):
        snapshot = "ut-report/ut-report.json"
        source = "scratch/runner-UT-Report.out"
        report = event("output", "TestCopy", "x" * 8192) * 145
        batch = "ut-report/failed-prebuilt-run/batch-01.jsonl"
        checkpoint = "ut-report/ut-checkpoint.log"
        files = {snapshot: report, source: report, batch: event("fail", "TestLost"),
                 checkpoint: b"checkpoint"}
        prelude = textwrap.dedent("""
            import inspect, os, time
            from pathlib import Path
            original = Path.open
            def block_comparison(path, *args, **kwargs):
                if path.name == "ut-report.json" and any(
                        frame.function == "same_aggregate" for frame in inspect.stack()):
                    (Path(os.environ["RUNNER_TEMP"]) / "comparing").touch()
                    time.sleep(30)
                return original(path, *args, **kwargs)
            Path.open = block_comparison
        """)
        stage, _ = self.collect_interrupted(files, prelude, "comparing", limit=2 * 1024 * 1024)
        self.assertIn("collection_complete=false", (stage / "manifest.txt").read_text())
        for path in (batch, checkpoint):
            self.assertEqual((stage / path).read_bytes(), files[path])
        self.assertGreater((stage / snapshot).stat().st_size, 0)

    def test_multiline_source_error_survives_verbose_output_on_both_sides(self):
        name = "TestCopy"
        padding = event("output", package="other/pkg", output="x" * 512) * 300
        noise = event("output", name, "progress " + "x" * 240) * 300
        location = event("output", name, "    tenant_test.go:116: COPY failed:\n")
        reason = event("output", name, "        SQLSTATE HY000: lock wait timeout\n")
        detail = event("output", name, "        statement: alter table outbox\n")
        report = (padding + event("start") + event("run", name) + noise
                  + event("output", name, "short") * 100 + location + reason + detail
                  + noise + event("fail", name) + event("fail") + padding)
        stage, _ = self.collect({"ut-report/ut-report.json": report}, limit=262144)
        digest = (stage / "failed-tests.jsonl").read_bytes()
        self.assertIn(location + reason + detail, digest)
        self.assertIn(event("fail", name), digest)

    def test_evicted_location_cannot_attach_details_to_setup(self):
        padding = event("output", package="other/pkg", output="x" * 512) * 200
        name = "TestCopy"
        reason = event("output", name, "        SQLSTATE HY000: lock wait timeout\n")
        detail = event("output", name, "        statement: alter table outbox\n")
        # Evict on the first detail, on the location itself, or reject an oversized line.
        for setup_size, location_size in ((510, 430), (600, 430), (600, 2000)):
            with self.subTest(setup_size=setup_size, location_size=location_size):
                setup = event("output", name, "    setup.go:12: start " + "a" * setup_size + "\n")
                location = event("output", name, "    copy.go:116: COPY failed:" +
                                 "b" * location_size + "\n")
                report = (padding + event("start") + event("run", name) + setup + location
                          + reason + detail + event("fail", name) + event("fail") + padding)
                stage, _ = self.collect({"ut-report/ut-report.json": report}, limit=65536 + 10240)
                digest = (stage / "failed-tests.jsonl").read_bytes()
                self.assertIn(setup, digest)
                self.assertIn(event("fail", name), digest)
                for line in (location, reason, detail):
                    self.assertNotIn(line, digest)

    def test_snapshot_expansion_retries_only_unchanged_verified_copies(self):
        source = "scratch/runner/20261208120000-UT-Report.out"
        snapshot = "ut-report/ut-report.json"
        padding = event("output", package="other/pkg", output="p" * 200) * 20
        report = padding + event("output", "TestCopy", "SQL_FAILURE") + event("fail", "TestCopy") + padding
        for change in (None, "before", "during"):
            with self.subTest(change=change):
                prelude = textwrap.dedent(f"""
                    import inspect, os
                    from pathlib import Path
                    real_open = Path.open
                    def failing_open(path, *args, **kwargs):
                        candidate = Path(os.environ["GITHUB_WORKSPACE"]) / {source!r}
                        if args == ("rb",) and any(
                            f.function == "copy_file" and f.frame.f_locals.get("minimum")
                            for f in inspect.stack()
                        ):
                            if path.name == "ut-report.json":
                                if {change!r} == "before":
                                    candidate.write_bytes(b"X" * {len(report)})
                                raise OSError("snapshot read failure")
                            if path == candidate and {change!r} == "during":
                                candidate.write_bytes(b"X" * {len(report)})
                        return real_open(path, *args, **kwargs)
                    Path.open = failing_open
                """)
                stage, _ = self.collect({source: report, snapshot: report}, prelude=prelude)
                manifest = (stage / "manifest.txt").read_text()
                self.assertIn(f"{source}\tcopy_of={snapshot}", manifest)
                raw = (stage / snapshot).read_bytes()
                if change:
                    self.assertIn("source_changed=true", manifest)
                    self.assertIn("error=snapshot read failure", manifest)
                    self.assertTrue(raw.startswith(padding[:100]))
                    self.assertLess(len(raw), len(report))
                else:
                    self.assertEqual(raw, report)
                    self.assertNotIn("error=", manifest)

    def test_changed_snapshot_preserves_original_evidence_during_expansion(self):
        source = "scratch/runner/20261208120000-UT-Report.out"
        snapshot = "ut-report/ut-report.json"
        middle = event("output", "TestCopy", "MIDDLE_ASSERT")
        tail = event("output", "TestCopy", "TAIL_ASSERT") + event("fail", "TestCopy")
        for mode in ("missing", "short", "short_partial", "both_lost"):
            with self.subTest(mode=mode):
                # A partial expansion can still read its full head/tail allowance
                # from a shortened file, even though the original tail is gone.
                padding = event("output", package="other/pkg", output="p" * 200) * (
                    40 if mode == "short_partial" else 20)
                report = padding + middle + padding + tail
                prelude = textwrap.dedent(f"""
                    import inspect, os
                    from pathlib import Path
                    real_open = Path.open
                    def change_snapshot(path, *args, **kwargs):
                        if path.name == "ut-report.json" and args == ("rb",) and any(
                            f.function == "copy_file" and f.frame.f_locals.get("minimum")
                            for f in inspect.stack()
                        ):
                            if {mode!r} == "missing":
                                path.unlink(missing_ok=True)
                            else:
                                os.truncate(path, {len(report) - len(tail)})
                            if {mode!r} == "both_lost":
                                (Path(os.environ["GITHUB_WORKSPACE"]) / {source!r}).unlink(missing_ok=True)
                        return real_open(path, *args, **kwargs)
                    Path.open = change_snapshot
                """)
                stage, _ = self.collect({snapshot: report, source: report}, prelude=prelude)
                raw = (stage / snapshot).read_bytes()
                manifest = (stage / "manifest.txt").read_text()
                self.assertIn("source_changed=true", manifest)
                self.assertTrue(raw.endswith(tail))
                if mode in ("missing", "short"):
                    self.assertEqual(raw, report)
                elif mode == "short_partial":
                    self.assertIn(middle, (stage / "failed-tests.jsonl").read_bytes())
                    self.assertGreater(len(raw), 10000)
                else:
                    self.assertIn(b"UT diagnostic file truncated", raw)
                    self.assertIn("error=", manifest)
                    self.assertNotIn(middle, raw)

    def test_snapshot_replacement_checks_open_file_and_allows_append(self):
        source = "scratch/runner/20261208120000-UT-Report.out"
        snapshot = "ut-report/ut-report.json"
        padding = event("output", package="other/pkg", output="p" * 200) * 20
        tail = event("output", "TestCopy", "TAIL_ASSERT") + event("fail", "TestCopy")
        report = padding + event("output", "TestCopy", "MIDDLE_ASSERT") + padding + tail
        for mode in ("swap", "overwrite", "during_read", "swap_no_backup", "append"):
            with self.subTest(mode=mode):
                prelude = textwrap.dedent(f"""
                    import inspect, os
                    from pathlib import Path
                    real_open = Path.open
                    def change_snapshot(path, *args, **kwargs):
                        if path.name == "ut-report.json" and args == ("rb",) and any(
                            f.function == "copy_file" and f.frame.f_locals.get("minimum")
                            for f in inspect.stack()
                        ):
                            mode = {mode!r}
                            if mode in ("swap_no_backup", "append"):
                                (Path(os.environ["GITHUB_WORKSPACE"]) / {source!r}).unlink()
                            if mode == "during_read":
                                stream = real_open(path, *args, **kwargs)
                                read = stream.read
                                def overwrite_and_read(size):
                                    old = path.stat()
                                    path.write_bytes(b"X" * old.st_size)
                                    stamp = old.st_mtime_ns + 1000000000
                                    os.utime(path, ns=(stamp, stamp))
                                    return read(size)
                                stream.read = overwrite_and_read
                                return stream
                            if mode == "append":
                                with real_open(path, "ab") as stream:
                                    stream.write(b"later output\\n")
                            else:
                                old = path.stat()
                                target = path if mode == "overwrite" else path.with_suffix(".new")
                                target.write_bytes(b"X" * old.st_size)
                                # Keep mtime identical for swaps and change only mtime for in-place writes.
                                stamp = old.st_mtime_ns + (1000000000 if mode == "overwrite" else 0)
                                os.utime(target, ns=(stamp, stamp))
                                if target != path:
                                    target.replace(path)
                        return real_open(path, *args, **kwargs)
                    Path.open = change_snapshot
                """)
                stage, _ = self.collect({snapshot: report, source: report}, prelude=prelude)
                raw = (stage / snapshot).read_bytes()
                manifest = (stage / "manifest.txt").read_text()
                self.assertIn("source_changed=true", manifest)
                self.assertTrue(raw.endswith(tail))
                if mode == "swap_no_backup":
                    self.assertIn(b"UT diagnostic file truncated", raw)
                    self.assertIn("error=", manifest)
                else:
                    self.assertEqual(raw, report)
                    self.assertNotIn("error=", manifest)

    def test_copied_aggregate_uses_one_allocation_and_one_digest_entry(self):
        source = "scratch/runner/20261208120000-UT-Report.out"
        snapshot = "ut-report/ut-report.json"
        padding = event("output", output="p" * 200, package="other/pkg")
        failure = event("output", "TestCopy", "SQL_FAILURE") + event("fail", "TestCopy")
        for count in (20, 100):
            with self.subTest(count=count):
                report = padding * count + failure + padding * count
                stage, root = self.collect({snapshot: report, source: report})
                self.assertFalse(os.path.samefile(root / source, root / snapshot))
                self.assertFalse((stage / source).exists())
                self.assertIn(f"{source}\tcopy_of={snapshot}", (stage / "manifest.txt").read_text())
                if count == 20:
                    self.assertEqual((stage / snapshot).read_bytes(), report)
                    self.assertFalse((stage / "failed-tests.jsonl").exists())
                else:
                    digest = (stage / "failed-tests.jsonl").read_bytes()
                    self.assertEqual(digest.count(failure), 1)

    def test_equal_size_is_not_proof_of_an_aggregate_copy(self):
        source = "scratch/run-UT-Report.out"
        snapshot = "ut-report/ut-report.json"
        prefix = event("run", "TestCopy")
        suffix = event("fail", "TestCopy")
        files = {path: prefix + event("output", "TestCopy", marker) + suffix
                 for path, marker in [(source, "original"), (snapshot, "snapshot")]}
        stage, _ = self.collect(files)
        for path, report in files.items():
            self.assertEqual((stage / path).read_bytes(), report)

    def test_copied_aggregate_growing_during_staging_is_retained(self):
        source = "scratch/run-UT-Report.out"
        snapshot = "ut-report/ut-report.json"
        prefix = event("run", "TestCopy")
        failure = event("output", "TestCopy", "NEW_FAILURE") + event("fail", "TestCopy")
        prelude = textwrap.dedent(f"""
            import os, inspect
            from pathlib import Path
            root = Path(os.environ["GITHUB_WORKSPACE"])
            original_open = Path.open
            def grow(path, *args, **kwargs):
                if path == root / {snapshot!r} and any(f.function == "copy_file" for f in inspect.stack()):
                    Path.open = original_open
                    (root / {source!r}).write_bytes({prefix + failure!r})
                return original_open(path, *args, **kwargs)
            Path.open = grow
        """)
        stage, _ = self.collect({snapshot: prefix, source: prefix}, prelude=prelude)
        self.assertEqual((stage / source).read_bytes(), prefix + failure)
        self.assertNotIn("copy_of=", (stage / "manifest.txt").read_text())

    def test_late_append_after_comparison_is_reported_without_rescanning(self):
        source = "scratch/run-UT-Report.out"
        snapshot = "ut-report/ut-report.json"
        prefix = event("start")
        late = event("fail", "TestLate")
        prelude = textwrap.dedent(f"""
            import inspect, os
            from pathlib import Path
            real_open = Path.open
            def append_during_scan(path, *args, **kwargs):
                if any(frame.function == "report_events" for frame in inspect.stack()):
                    Path.open = real_open
                    with (Path(os.environ["GITHUB_WORKSPACE"]) / {source!r}).open("ab") as out:
                        out.write({late!r})
                return real_open(path, *args, **kwargs)
            Path.open = append_during_scan
        """)
        filler = event("output", output="x" * 200, package="other/pkg")
        stage, _ = self.collect({
            source: prefix, snapshot: prefix,
            "ut-report/failed-prebuilt-run/batch-01.jsonl": filler * 100 + event("fail", "TestOther"),
            "ut-report/failed-prebuilt-run/origin.txt": "state=complete\n",
        }, prelude=prelude)
        manifest = (stage / "manifest.txt").read_text().splitlines()
        entry = next(line for line in manifest if line.startswith(source + "\t"))
        self.assertIn("source_changed=true", entry)
        self.assertIn(f"compared_bytes={len(prefix)}", entry)
        self.assertIn(f"observed_bytes={len(prefix) + len(late)}", entry)
        self.assertIn("truncated=true", next(line for line in manifest
                                             if line.startswith("failed-tests.jsonl\t")))

    def test_source_prefixed_cleanup_logs_cannot_evict_sql_error(self):
        name = "TestCopy"
        padding = event("output", output="x" * 512, package="other/pkg") * 300
        error = (event("output", name, "    copy_test.go:116: SQL failed")
                 + event("output", name, "        Error: unexpected SQL error")
                 + event("output", name, "               lock wait timeout"))
        log = event("output", name, "    cleanup_test.go:42: closing " + "x" * 240)
        for count in (30, 300):
            with self.subTest(count=count):
                last = event("output", name, "    copy_test.go:121: rollback failed")
                case = event("run", name) + error + log * count + last + event("fail", name)
                stage, _ = self.collect({"ut-report/ut-report.json":
                                         padding + event("start") + case + event("fail") + padding},
                                        limit=262144)
                digest = (stage / "failed-tests.jsonl").read_bytes()
                self.assertIn(error, digest)
                self.assertIn(last, digest)
                self.assertIn(event("fail", name), digest)
                if count == 30:
                    self.assertIn(case, digest)

    def test_repeated_assertions_survive_verbose_cleanup(self):
        name = "TestCopy"
        noise = event("output", name, "progress " + "x" * 240) * 300
        padding = event("output", output="x" * 512, package="other/pkg") * 300
        assertions = []
        report = padding
        for attempt in ("first", "second"):
            location = event("output", name, "    copy_test.go:116: " + attempt)
            detail = (event("output", name, "        Error:       Received unexpected error:")
                      + event("output", name, "                     " + attempt + " SQL failure")
                      + event("output", name, "                     while copying tenant rows"))
            assertions.extend([location, detail])
            report += (event("start") + event("run", name) + noise
                       + event("output", name, "normal log") * 100 + location + detail
                       + noise + event("fail", name) + event("fail"))
        stage, _ = self.collect({"ut-report/ut-report.json": report + padding}, limit=262144)
        digest = (stage / "failed-tests.jsonl").read_bytes()
        for line in assertions:
            self.assertIn(line, digest)
        self.assertEqual(digest.count(event("fail", name)), 2)
        self.assertLess(digest.index(assertions[0]), digest.index(event("fail", name)))
        self.assertLess(digest.index(event("fail", name)), digest.index(assertions[2]))

    def test_build_and_partial_output_survive_an_unrelated_failure(self):
        padding = event("output", output="x" * 512, package="other/pkg") * 300
        build = (json.dumps({"Action": "build-output", "ImportPath": "build/pkg",
                             "Output": "compiler diagnostic"}) + "\n").encode()
        partial = event("output", "TestPartial", "last SQL query", package="partial/pkg")
        failed = event("output", "TestCopy", "assertion") + event("fail", "TestCopy")
        stage, _ = self.collect({
            "ut-report/ut-report.json": padding + failed + build + padding,
            "ut-report/failed-prebuilt-run/batch-01.jsonl": padding + partial + padding,
            "ut-report/failed-prebuilt-run/origin.txt": "state=live-potentially-partial\n",
        }, limit=262144)
        digest = (stage / "failed-tests.jsonl").read_bytes()
        for line in (build, partial, failed):
            self.assertIn(line, digest)
        self.assertIn(b"terminal outcome unconfirmed", digest)
        self.assertEqual(sum(json.loads(line)["Action"] == "fail" for line in digest.splitlines()), 1)

    def test_legacy_scratch_aggregate_retains_failure_evidence(self):
        filler = event("output", output="x" * 140, package="other/pkg")
        failure = event("run", "TestFailure") + event("output", "TestFailure", "SCRATCH_ASSERTION")
        failure += event("fail", "TestFailure")
        source = "scratch/runner/20261208120000-UT-Report.out"
        stage, _ = self.collect({source: filler * 100 + failure + filler * 100})
        self.assertIn(b"SCRATCH_ASSERTION", (stage / "failed-tests.jsonl").read_bytes())
        self.assertNotIn(b"SCRATCH_ASSERTION", (stage / source).read_bytes())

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
