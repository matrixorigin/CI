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


class UTDiagnosticBudgetTest(unittest.TestCase):
    def test_failed_batches_survive_an_oversized_aggregate_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = base / "workspace"
            runner = base / "runner"
            root.mkdir()
            runner.mkdir()

            def write(relative, payload):
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(payload, str):
                    payload = payload.encode()
                path.write_bytes(payload)
                return payload

            write("ut-report/top.txt", "top")
            write("ut-report/ut-checkpoint.log", "checkpoint")
            write("ut-report/ut-stderr.log", "stderr")
            write("ut-report/failed-prebuilt-run/origin.txt", "origin")
            write("scratch/run-UT.log", "scratch")
            report = write("ut-report/ut-report.json", b"r" * 50000)

            batches = {}
            for index in range(4):
                assertion = f"failure assertion {index}: SQL error {index}\n".encode()
                payload = assertion + b"x" * (1000 - len(assertion))
                relative = f"ut-report/failed-prebuilt-run/batch-{index:02d}.jsonl"
                batches[relative] = write(relative, payload)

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

            stage = runner / "ut-diagnostics"
            for relative, expected in batches.items():
                retained = stage / relative
                self.assertTrue(retained.is_file(), relative)
                self.assertGreater(retained.stat().st_size, 0, relative)
                self.assertEqual(retained.read_bytes(), expected, relative)

            self.assertEqual(
                (stage / "ut-report/ut-stderr.log").read_text(), "stderr"
            )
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


if __name__ == "__main__":
    unittest.main()
