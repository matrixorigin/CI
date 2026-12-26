"""Exercise the legacy coverage driver and its workflow handoff to the Go compactor."""

import json
import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("run_coverage_ut_phases.sh")

WORKFLOW = (SCRIPT.parents[1] / ".github/workflows/coverage-ut-pre-cutover.yaml").read_text()
PLAN = textwrap.dedent(WORKFLOW[WORKFLOW.index('          candidates='):WORKFLOW.index('          embedded_count=')])
COMPACT = textwrap.dedent(WORKFLOW.split("          phase_start compact_profile\n", 1)[1]
                         .split("      - name:", 1)[0])

# The fake records one JSON line per invocation in GO_LOG, prints one go test
# JSON event per package, writes a profile row per package, and exits with the
# status named for the first package in FAIL_STATUS ("pkg=status,...").
FAKE_GO = r"""#!/usr/bin/env bash
set -euo pipefail
[[ "$1" == test ]] || exit 99
profile=''
parallel=''
packages=()
args=("${@:2}")
for (( i=0; i<${#args[@]}; i++ )); do
  case "${args[i]}" in
    -p) parallel=${args[i+1]}; i=$((i + 1)) ;;
    -coverprofile=*) profile=${args[i]#-coverprofile=} ;;
    -*) ;;
    *) packages+=("${args[i]}") ;;
  esac
done
python3 - "$GO_LOG" "${parallel}" "${MO_TEST_CLUSTER_ADMISSION_POOL_SIZE:-}" "$*" "${packages[@]}" <<'PY'
import json, sys
log, parallel, pool, argv, *packages = sys.argv[1:]
with open(log, "a") as out:
    out.write(json.dumps({"parallel": parallel, "pool": pool, "argv": argv, "packages": packages}) + "\n")
PY
printf 'mode: set\n' > "${profile}"
printf 'warning: no packages being tested depend on matches for pattern x/unused\n' >&2
printf 'go: other stderr\n' >&2
for package in "${packages[@]}"; do
  printf '{"Action":"pass","Package":"%s"}\n' "${package}"
  printf '%s/a.go:1.1,2.2 1 1\n' "${package}" >> "${profile}"
done
status=0
IFS=',' read -r -a rules <<< "${FAIL_STATUS:-}"
for rule in "${rules[@]}"; do
  if [[ "${rule%%=*}" == "${packages[0]}" ]]; then status=${rule#*=}; fi
done
exit "${status}"
"""


class RunCoverageUTPhasesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.helper = str(Path(directory.name) / "compact")
        subprocess.run(["go", "build", "-o", cls.helper, str(SCRIPT.with_name("compact_coverage_profile.go"))],
                       check=True)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "go"
        fake.write_text(FAKE_GO)
        fake.chmod(0o755)
        self.path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
        self.log = self.tmp / "go.log"
        self.profile = self.tmp / "coverage.out"
        self.timing = self.tmp / "timing.txt"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_phases(self, scope, embedded, fail_status="", before_compact="", *,
                   base="4.2-dev", discovery_status=0, real_go=False):
        tools = self.tmp / "optools/ut_tools.bash"
        tools.parent.mkdir(exist_ok=True)
        tools.write_text("""list_embedded_cluster_test_packages() {
    printf '%s\\n' "$@" > "$RUNNER_TEMP/classified"
    echo "$CLUSTER_PACKAGES"
    return "$DISCOVERY_STATUS"
}
""")
        env = dict(os.environ, PATH=os.environ["PATH"] if real_go else self.path,
                   GITHUB_WORKSPACE=str(self.tmp), GITHUB_BASE_REF=base, MO_TEST_CLUSTER_ADMISSION_POOL_SIZE="2",
                   CLUSTER_PACKAGES="\n".join(embedded), DISCOVERY_STATUS=str(discovery_status),
                   GO_LOG=str(self.log), FAIL_STATUS=fail_status, COVERAGE_UT_DISCOVERY_TIMEOUT_SECONDS="30",
                   package_error=str(self.tmp / "list.err"), cover_pkgs=",".join(scope), GOPROXY="off",
                   RUNNER_TEMP=str(self.tmp), test_scope="\n".join(scope),
                   coverage_profile=str(self.profile), coverage_helper=self.helper, phase_timing=str(self.timing))
        # Keep the workflow's planned inputs in the same parent shell across
        # execution and publication. Only the driver writes to the JSON stream.
        run = """
"$1" --profile "$coverage_profile" --phase-timing "$phase_timing" \
    --parallelism 8 --embedded-parallelism 2 \
    --ordinary "$ordinary_file" --embedded "$embedded_file" \
    -- -json -tags=matrixone_test -covermode=set -coverpkg="$cover_pkgs"
exec > "$RUNNER_TEMP/compact.log"
"""
        script = "phase_start() { :; }; phase_end() { :; }\n" + PLAN + run + before_compact + "\n" + COMPACT
        return subprocess.run(["bash", "-euc", script, "test", str(SCRIPT)], cwd=self.tmp, env=env,
                              capture_output=True, text=True, timeout=90)

    def test_each_pass_must_contribute_coverage(self):
        module = "github.com/matrixorigin/matrixone"
        (self.tmp / "go.mod").write_text(f"module {module}\n\ngo 1.20\n")
        for package in ("plain", "client"):
            root = self.tmp / package
            root.mkdir(parents=True)
            (root / "value.go").write_text(f"package {root.name}\nfunc Value() int {{ return 1 }}\n")
        (self.tmp / "plain/value_test.go").write_text(
            'package plain\nimport "testing"\nfunc TestValue(t *testing.T) { Value() }\n')
        fixture = self.tmp / "client/value_test.go"
        fixture.write_text(
            'package client\nimport ("os"; "testing")\n'
            'func TestMain(m *testing.M) { os.Exit(0) }\n'
            'func TestValue(t *testing.T) { Value() }\n')
        scope = [f"{module}/plain", f"{module}/client"]
        # Go exits successfully without writing counters when TestMain skips m.Run.
        result = self.run_phases(scope, [scope[1]], real_go=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("coverage profile has no records", result.stderr)
        self.assertFalse(self.profile.exists())
        fixture.write_text(fixture.read_text().replace("os.Exit(0)", "os.Exit(m.Run())"))
        result = self.run_phases(scope, [scope[1]], real_go=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("client/value.go:2.", self.profile.read_text())
        self.assertIn("phase=coverage_ut_embedded status=0", self.timing.read_text())

    def test_main_runs_mixed_scope_once_with_admission(self):
        scope = ["a", "emb", "b"]
        (self.tmp / "ut-coverage-cluster-candidates.txt").write_text("emb\n")
        result = self.run_phases(scope, ["emb"], base="main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.tmp / "classified").exists())
        call, = self.calls()
        self.assertEqual((call["packages"], call["parallel"], call["pool"]), (scope, "8", "2"))
        self.assertEqual(len(self.profile.read_text().splitlines()), 4)

    def test_failed_discovery_discards_partial_results(self):
        result = self.run_phases(["a", "b"], ["a"], discovery_status=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("::warning::Cluster discovery failed", result.stdout)
        self.assertEqual([c["packages"] for c in self.calls()], [["a", "b"]])

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_embedded_packages_run_in_their_own_pass(self) -> None:
        result = self.run_phases(["a", "emb1", "b", "emb2"], ["emb1", "emb2", "not-in-scope", "emb1"])
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertEqual([c["packages"] for c in calls], [["a", "b"], ["emb1", "emb2"]])
        self.assertEqual([c["parallel"] for c in calls], ["8", "2"])
        self.assertEqual((self.tmp / "classified").read_text().splitlines(), ["a", "emb1", "b", "emb2"])
        self.assertEqual([c["pool"] for c in calls], ["2", "2"])
        for call in calls:
            self.assertIn("-covermode=set -coverpkg=a,emb1,b,emb2", call["argv"])
        # stdout is the JSON report: nothing but go test events.
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([e["Package"] for e in events], ["a", "b", "emb1", "emb2"])
        # The unimported -coverpkg warning is dropped; other stderr is kept.
        self.assertEqual(result.stderr, "go: other stderr\ngo: other stderr\n")
        profile = self.profile.read_text().splitlines()
        self.assertEqual(profile[0], "mode: set")
        self.assertEqual(profile.count("mode: set"), 1)
        self.assertEqual(profile[1:], [f"{p}/a.go:1.1,2.2 1 1" for p in ("a", "b", "emb1", "emb2")])
        self.assertFalse(Path(f"{self.profile}.ordinary").exists())
        self.assertFalse(Path(f"{self.profile}.embedded").exists())
        timing = self.timing.read_text()
        self.assertIn("phase=coverage_ut_ordinary status=0", timing)
        self.assertIn("phase=coverage_ut_embedded status=0", timing)

    def test_no_embedded_packages_is_one_pass(self) -> None:
        # A skipped pass must not contribute an old file from a prior run.
        Path(f"{self.profile}.embedded").write_text("mode: set\nstale/a.go:1.1,2.2 1 1\n")
        result = self.run_phases(["a", "b"], [])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c["packages"] for c in self.calls()], [["a", "b"]])
        self.assertIn("phase=coverage_ut_embedded status=skipped", self.timing.read_text())
        self.assertEqual(len(self.profile.read_text().splitlines()), 3)

    def test_embedded_only_ignores_stale_ordinary_profile(self) -> None:
        Path(f"{self.profile}.ordinary").write_text("mode: set\nstale/a.go:1.1,2.2 1 1\n")
        result = self.run_phases(["emb"], ["emb"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.profile.read_text().splitlines(), ["mode: set", "emb/a.go:1.1,2.2 1 1"])

    def test_compaction_requires_every_selected_pass_before_publish(self):
        self.profile.write_text("previous complete profile\n")
        for bad in ("missing", "", "mode: count\n", "mode: set\n", "mode: set\ntruncated"):
            with self.subTest(bad=bad):
                damage = ('rm "${coverage_profile}.embedded"' if bad == "missing" else
                          f"printf '%s' '{bad}' > \"${{coverage_profile}}.embedded\"")
                result = self.run_phases(["a", "emb"], ["emb"], before_compact=damage)
                self.assertNotEqual(result.returncode, 0)
                if bad == "mode: set\n":
                    self.assertIn("coverage profile has no records", result.stderr)
                self.assertEqual(self.profile.read_text(), "previous complete profile\n")
                self.assertTrue(Path(f"{self.profile}.ordinary").is_file())
                self.assertFalse(list(self.tmp.glob("coverage.out.compacted.*")))

    def test_failed_publish_preserves_raw_inputs(self):
        self.profile.mkdir()
        self.assertNotEqual(self.run_phases(["a", "emb"], ["emb"]).returncode, 0)
        for name in ("ordinary", "embedded"):
            self.assertTrue(Path(f"{self.profile}.{name}").is_file(), name)
        self.assertFalse(list(self.tmp.glob("coverage.out.compacted.*")))

    def test_ordinary_failure_still_runs_embedded_pass(self) -> None:
        result = self.run_phases(["a", "emb"], ["emb"], fail_status="a=1")
        self.assertEqual(result.returncode, 1)
        self.assertEqual([c["packages"] for c in self.calls()], [["a"], ["emb"]])
        self.assertFalse(self.profile.exists())

    def test_embedded_failure_is_reported(self) -> None:
        result = self.run_phases(["a", "emb"], ["emb"], fail_status="emb=1")
        self.assertEqual(result.returncode, 1)

    def test_signal_stops_before_embedded_pass(self) -> None:
        result = self.run_phases(["a", "emb"], ["emb"], fail_status="a=143")
        self.assertEqual(result.returncode, 143)
        self.assertEqual([c["packages"] for c in self.calls()], [["a"]])

    def test_invalid_arguments(self) -> None:
        result = subprocess.run(
            ["bash", str(SCRIPT), "--profile", str(self.profile)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
