import base64
import io
import json
import os
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import coverage_cs_capacity as cap
from scripts import coverage_standby as standby


HOST = "mo-standard-1"
PROFILE = "matrixone.cloud/profile"


def site_reader(site, free, *, replicas=0, limit=None, runner_bound=False, pod_cpu="0", pod_mem="0", ready=True, taints=()):
    name = f"cs-{site}-nc-n1-pr-v1"
    node = {"metadata": {"name": HOST, "labels": {"kubernetes.io/hostname": HOST, PROFILE: "cn.cloudsigma"}},
            "spec": {"taints": list(taints)},
            "status": {"conditions": [{"type": k, "status": v} for k, v in
                                      {"Ready": "True" if ready else "False", "DiskPressure": "False",
                                       "MemoryPressure": "False", "PIDPressure": "False"}.items()],
                       "allocatable": {"cpu": "16", "memory": "28Gi"}}}
    template = {"nodeSelector": {"kubernetes.io/hostname": HOST, PROFILE: "cn.cloudsigma"},
                "containers": [{"name": "runner", "resources": {"requests": {"cpu": "7", "memory": "12Gi"}}}],
                "volumes": [{"name": "work", "ephemeral": {"volumeClaimTemplate": {
                    "spec": {"storageClassName": cap.WORK_CLASS, "resources": {"requests": {"storage": "80Gi"}}}}}}]}
    scale = {"metadata": {"name": name, "uid": "scale-uid", "generation": 1, "annotations": {"runner-scale-set-id": "1"}},
             "spec": {"runnerScaleSetName": name, "runnerScaleSetLabels": [cap.LABEL],
                      "template": {"spec": template}},
             "status": {"phase": "Running", "observedGeneration": 1}}
    if limit is not None:
        scale["spec"]["maxRunners"] = limit
    runner_set = {"metadata": {"name": name, "ownerReferences": [
                      {"apiVersion": cap.ARC_API, "kind": "AutoscalingRunnerSet", "name": name,
                       "uid": "scale-uid", "controller": True}]},
                  "spec": {"replicas": replicas} if replicas else {}}
    drives = [{"metadata": {"labels": {"directpv.min.io/node": HOST, "directpv.min.io/tier": "ephemeral"}},
               "status": {"status": "Ready", "freeCapacity": value * cap.GIB,
                          "topology": {"directpv.min.io/identity": "allowed"}}} for value in free]
    storage_class = {"metadata": {"name": cap.WORK_CLASS}, "provisioner": "directpv-min-io",
                     "volumeBindingMode": "WaitForFirstConsumer", "parameters": {"directpv.min.io/tier": "ephemeral"},
                     "allowedTopologies": [{"matchLabelExpressions": [
                         {"key": "directpv.min.io/identity", "values": ["allowed"]}]}]}
    pod = {"metadata": {"name": "unrelated", "namespace": "other"},
           "spec": {"nodeName": HOST, "containers": [{"resources": {"requests": {"cpu": pod_cpu, "memory": pod_mem}}}]},
           "status": {"phase": "Running"}}
    if runner_bound:
        pod["metadata"] = {"name": f"{name}-runner-fresh", "namespace": "cicd",
                           "labels": {"actions-ephemeral-runner": "True"}}
        pod["spec"]["containers"] = template["containers"]

    def get(path, filters):
        if path == cap.PODS_PATH:
            if filters.get("fieldSelector") != f"spec.nodeName={HOST},status.phase!=Succeeded,status.phase!=Failed":
                raise AssertionError("capacity read must be limited to a candidate node")
            return [pod]
        return {cap.NODES_PATH: [node], cap.ARS_PATH: [scale], cap.CLASSES_PATH: [storage_class],
                cap.DRIVES_PATH: drives, cap.ERS_PATH: [runner_set]}[path]

    return get


def fixture_reader(config):
    if config.get("stall"):
        time.sleep(60)
    if error := config.get("error"):
        raise OSError(error)
    return site_reader(**config)


class Capacity(unittest.TestCase):
    def test_disk_must_fit_whole_claim_and_not_block_other_sites(self):
        inventory = {site: dict(site=site, free=space)
                     for site, space in (("jed", [34]), ("mnl2", [159]), ("ruh", [80, 79]))}
        receipt = cap.snapshot(inventory, reader=fixture_reader)
        self.assertEqual([row for row in receipt["pools"] if row["slots"] > row["pending"]], [
            {"pool": "cs-mnl2-nc-n1-pr-v1", "slots": 1, "pending": 0},
            {"pool": "cs-ruh-nc-n1-pr-v1", "slots": 1, "pending": 0},
        ])
        self.assertCountEqual(standby.first_cs_pool_plan(json.dumps(receipt), receipt["captured_at"]),
                              ("cs-mnl2-nc-n1-pr-v1", "cs-ruh-nc-n1-pr-v1"))
        for free in ([34], [63, 73]):
            row, = cap.collect_site("jed", site_reader("jed", free))
            self.assertEqual(row["slots"], 0)

    def test_allocatable_pending_and_node_readiness(self):
        for kwargs, expected in [
            ({"replicas": 2}, (2, 2)),
            ({"pod_cpu": "1600m", "pod_mem": "5Gi"}, (1, 0)),
            ({"pod_cpu": "9100m"}, (0, 0)),
            ({"ready": False}, None),
            ({"taints": [{"key": "reserved", "effect": "NoSchedule"}]}, None),
        ]:
            with self.subTest(kwargs=kwargs):
                rows = cap.collect_site("mnl2", site_reader("mnl2", [160], **kwargs))
                self.assertEqual([(r["slots"], r["pending"]) for r in rows], [] if expected is None else [expected])

    def test_listener_replicas_and_capped_slots_use_same_fields_across_arc_versions(self):
        for version, status in (
            ("0.14", {"phase": "Running", "currentRunners": 1, "pendingEphemeralRunners": 1}),
            ("0.15", {"phase": "Running", "observedGeneration": 1}),
        ):
            for replicas, limit, bound, available in ((0, 2, False, 2), (1, 1, False, 0),
                                                       (1, 2, True, 1), (1, 1, True, 0), (0, 1, True, 0)):
                with self.subTest(version=version, replicas=replicas, limit=limit, bound=bound):
                    inventory = site_reader("jed", [160], replicas=replicas, limit=limit, runner_bound=bound)

                    def get(path, filters):
                        rows = inventory(path, filters)
                        if path == cap.ARS_PATH:
                            rows[0]["status"] = status
                        return rows

                    row, = cap.collect_site("jed", get)
                    self.assertEqual(row["slots"] - row["pending"], available)

    def test_stale_or_ambiguous_runner_sets_do_not_offer_capacity(self):
        for case in ("wrong owner", "deleting", "overlapping", "old generation"):
            with self.subTest(case=case):
                inventory = site_reader("jed", [160], limit=2)

                def get(path, filters):
                    rows = inventory(path, filters)
                    if path == cap.ERS_PATH:
                        if case == "wrong owner":
                            rows[0]["metadata"]["ownerReferences"][0]["uid"] = "old-uid"
                        if case == "deleting":
                            rows[0]["metadata"]["deletionTimestamp"] = "2026-11-20T00:00:00Z"
                        if case == "overlapping":
                            return rows * 2
                    if path == cap.ARS_PATH and case == "old generation":
                        rows[0]["metadata"]["generation"] = 2
                    return rows

                self.assertEqual(cap.collect_site("jed", get), [])

    def test_init_container_resources_and_overhead(self):
        spec = {"containers": [{"resources": {"requests": {"cpu": "2"}}}],
                "initContainers": [
                    {"restartPolicy": "Always", "resources": {"requests": {"cpu": "700m"}}},
                    {"resources": {"requests": {"cpu": "2500m"}}},
                ], "overhead": {"cpu": "45m"}}
        self.assertEqual(cap.pod_request(spec, "cpu"), 3245)

    def test_only_provisionable_drives_offer_slots(self):
        healthy = cap.collect_site("mnl2", site_reader("mnl2", [80]))
        for name, section, fields in (
            ("outside topology", "status", {"topology": {"directpv.min.io/identity": "wrong"}}),
            ("cordoned", "spec", {"unschedulable": True}),
            ("terminating", "metadata", {"deletionTimestamp": "2026-11-20T00:00:00Z"}),
        ):
            with self.subTest(drive=name):
                inventory = site_reader("jed", [160])

                def get(path, filters):
                    items = inventory(path, filters)
                    if path == cap.DRIVES_PATH:
                        items[0].setdefault(section, {}).update(fields)
                    return items

                pools = cap.collect_site("jed", get) + healthy
                receipt = json.dumps({"captured_at": 100, "pools": pools})
                self.assertEqual(standby.first_cs_pool_plan(receipt, 100), ("cs-mnl2-nc-n1-pr-v1",))

    def test_missing_or_unreachable_sites_do_not_emit_credentials(self):
        with patch("builtins.print") as out:
            receipt = cap.snapshot({"mty": {"error": "test-sensitive connection information"}}, reader=fixture_reader)
        self.assertEqual(receipt["pools"], [])
        out.assert_called_once()
        self.assertNotIn("test-sensitive", str(out.call_args_list))
        self.assertEqual(standby.first_cs_pool_plan(json.dumps(receipt), receipt["captured_at"]), ())

    def test_stalled_site_keeps_healthy_offer_at_snapshot_deadline(self):
        inventory = {"mty": {"stall": True}, "jed": {"site": "jed", "free": [80]}}
        start = time.monotonic()
        with patch.object(cap, "SNAPSHOT_SECONDS", 3):
            receipt = cap.snapshot(inventory, reader=fixture_reader)
        self.assertLess(time.monotonic() - start, 12)
        self.assertEqual(receipt["pools"], [{"pool": "cs-jed-nc-n1-pr-v1", "slots": 1, "pending": 0}])

    def test_two_healthy_sites_can_dispatch_without_waiting_for_first_site(self):
        inventory = {"mty": {"stall": True, "kubeconfig": "test-only"},
                     "jed": {"site": "jed", "free": [80]}, "ruh": {"site": "ruh", "free": [80]}}
        start = time.monotonic()
        with patch.object(cap, "SNAPSHOT_SECONDS", 5):
            receipt = cap.snapshot(inventory, reader=fixture_reader)
        self.assertLess(time.monotonic() - start, 4)
        raw = json.dumps(receipt)
        self.assertCountEqual(standby.first_cs_pool_plan(raw, receipt["captured_at"], parent=42),
                              ("cs-jed-nc-n1-pr-v1", "cs-ruh-nc-n1-pr-v1"))

    def test_budget_exhausted_for_both_input_formats_keeps_shared_queue(self):
        collect = cap.snapshot
        for extra in ({}, {"kubeconfig": "test-only"}):
            inventory = {site: {"stall": True, **extra} for site in ("mty", "jed")}
            with self.subTest(kubeconfig=bool(extra)), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp, "outputs")
                start = time.monotonic()
                with patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}, clear=True), \
                     patch.object(cap, "SNAPSHOT_SECONDS", 1), \
                     patch.object(cap, "capacity_configs", return_value=inventory), \
                     patch.object(cap, "snapshot", side_effect=lambda configs: collect(configs, reader=fixture_reader)), \
                     patch("builtins.print") as log:
                    cap.main()
                self.assertLess(time.monotonic() - start, 4)
                self.assertFalse(output.exists())
                self.assertIn("keeping the shared queue", str(log.call_args_list))
                self.assertEqual(standby.first_cs_pool_plan("", time.time()), ())

    def test_output_is_aggregate_only_and_empty_credentials_keep_shared_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp, "outputs")
            with patch.dict(os.environ, CS_COVERAGE_CAPACITY_READ="", GITHUB_OUTPUT=str(output)):
                cap.main()
            self.assertFalse(output.exists())
            secret = '{"jed":{"token":"test-private-capacity-key"}}'
            receipt = {"captured_at": 123, "pools": [{"pool": "cs-jed-nc-n1-pr-v1", "slots": 1, "pending": 0}]}
            with patch.dict(os.environ, CS_COVERAGE_CAPACITY_READ=secret, GITHUB_OUTPUT=str(output)), \
                 patch.object(cap, "snapshot", return_value=receipt):
                cap.main()
            self.assertEqual(output.read_text().strip().split("=", 1)[1], json.dumps(receipt, separators=(",", ":")))

    def test_https_read_follows_pagination_but_not_redirects(self):
        config = {"server": "https://capacity.invalid", "token": "test-only"}
        opener = Mock()
        opener.open.side_effect = [
            io.BytesIO(b'{"metadata":{"continue":"next/+?"},"items":[1]}'),
            io.BytesIO(b'{"metadata":{},"items":[2]}'),
        ]
        with patch.object(cap.urllib.request, "build_opener", return_value=opener):
            get = cap.kube_reader(config)
            self.assertEqual(get(cap.DRIVES_PATH, {"labelSelector": "test=only"}), [1, 2])
        self.assertIn("continue=next%2F%2B%3F", opener.open.call_args.args[0].full_url)
        self.assertEqual(opener.open.call_args.args[0].get_method(), "GET")
        self.assertIsNone(cap.NoRedirect().redirect_request(None, None, 302, "", {}, "https://elsewhere.invalid"))
        for bad in ["http://capacity.invalid", "https://user@c.invalid", "https://c.invalid/other", "https://c.invalid/?x=1"]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cap.kube_reader(dict(config, server=bad))

    @staticmethod
    def kubeconfig(identity, **cluster_options):
        return {
            "apiVersion": "v1", "kind": "Config", "current-context": "capacity",
            "clusters": [{"name": "site", "cluster": {"server": "https://capacity.invalid", **cluster_options}}],
            "users": [{"name": "reader", "user": identity}],
            "contexts": [{"name": "capacity", "context": {"cluster": "site", "user": "reader"}}],
        }

    def test_kubeconfig_uses_static_token_and_private_local_file(self):
        raw = json.dumps(self.kubeconfig({"token": "test-only-token"}))
        parser_output = Mock(stdout=raw.encode())
        opener = Mock()
        opener.open.return_value = io.BytesIO(b'{"metadata":{},"items":[1]}')
        config_path = None

        def parse(args, **kwargs):
            nonlocal config_path
            self.assertEqual(args[:4], ["kubectl", "config", "view", "--kubeconfig"])
            self.assertNotIn("--flatten", args)
            self.assertEqual(kwargs["timeout"], 10)
            config_path = Path(args[4])
            self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(config_path.read_text(), raw)
            self.assertNotIn("CS_COVERAGE_CAPACITY_KUBECONFIG_JED", kwargs["env"])
            return parser_output

        with patch.object(cap.subprocess, "run", side_effect=parse), \
             patch.object(cap.urllib.request, "build_opener", return_value=opener):
            get = cap.kube_reader({"kubeconfig": raw})
            self.assertFalse(config_path.exists())
            self.assertEqual(get(cap.NODES_PATH, {}), [1])
        self.assertEqual(opener.open.call_args.args[0].get_header("Authorization"), "Bearer test-only-token")

    def test_kubeconfig_parser_timeout_returns_no_offer_without_contacting_api(self):
        timed_out = subprocess.TimeoutExpired(["kubectl", "config", "view"], 10)
        with patch.object(cap.subprocess, "run", side_effect=timed_out), \
             patch.object(cap.urllib.request, "build_opener") as opener:
            self.assertIsNone(cap.site_offer("jed", {"kubeconfig": "test-config"}, cap.kube_reader))
            opener.assert_not_called()

    def test_inline_client_certificate_without_authorization_header(self):
        encode = lambda data: base64.b64encode(data).decode("ascii")
        raw = json.dumps(self.kubeconfig(
            {"client-certificate-data": encode(b"fake cert"), "client-key-data": encode(b"fake key")},
            **{"certificate-authority-data": encode(b"fake ca")},
        ))
        ctx = Mock()
        paths = []

        def load(cert, key):
            paths.extend(map(Path, (cert, key)))
            self.assertEqual([p.stat().st_mode & 0o777 for p in paths], [0o600, 0o600])
            self.assertEqual([p.read_bytes() for p in paths], [b"fake cert", b"fake key"])

        ctx.load_cert_chain.side_effect = load
        opener = Mock()
        opener.open.return_value = io.BytesIO(b'{"metadata":{},"items":[1]}')
        with patch.object(cap.subprocess, "run", return_value=Mock(stdout=raw.encode())), \
             patch.object(cap.ssl, "create_default_context", return_value=ctx) as build_tls, \
             patch.object(cap.urllib.request, "build_opener", return_value=opener):
            get = cap.kube_reader({"kubeconfig": raw})
            build_tls.assert_called_once_with(cadata="fake ca")
            self.assertEqual(len(paths), 2)
            self.assertTrue(all(not p.exists() for p in paths))
            self.assertEqual(get(cap.NODES_PATH, {}), [1])
        self.assertIsNone(opener.open.call_args.args[0].get_header("Authorization"))

    def test_kubeconfig_rejects_plugins_file_references_and_unsafe_transport(self):
        for identity, transport in [
            ({"exec": {"command": "not-run"}, "token": "test-only"}, {}),
            ({"auth-provider": {"name": "not-run"}}, {}),
            ({"tokenFile": "/not-read"}, {}),
            ({"client-certificate": "/not-read", "client-key": "/not-read"}, {}),
            ({"token": "test-only"}, {"certificate-authority": "/not-read"}),
            ({"token": "test-only"}, {"proxy-url": "https://other.invalid"}),
            ({"token": "test-only"}, {"insecure-skip-tls-verify": True}),
            ({"token": "test-only"}, {"server": "http://capacity.invalid"}),
        ]:
            raw = json.dumps(self.kubeconfig(identity, **transport))
            with self.subTest(keys=list(identity) + list(transport)), \
                 patch.object(cap.subprocess, "run", return_value=Mock(stdout=raw.encode())), \
                 patch.object(cap.urllib.request, "build_opener") as opener:
                with self.assertRaises(ValueError):
                    cap.kube_reader({"kubeconfig": raw})
                opener.assert_not_called()

    def test_kubeconfig_secret_has_per_site_precedence(self):
        self.assertEqual(cap.capacity_configs({
            "CS_COVERAGE_CAPACITY_READ": '{"jed":{"token":"previous"},"mty":{"token":"legacy"}}',
            "CS_COVERAGE_CAPACITY_KUBECONFIG_JED": "test-config",
            "CS_COVERAGE_CAPACITY_KUBECONFIG_UNKNOWN": "ignored",
        }), {"jed": {"kubeconfig": "test-config"}, "mty": {"token": "legacy"}})
        self.assertEqual(cap.capacity_configs({
            "CS_COVERAGE_CAPACITY_READ": "invalid JSON",
            "CS_COVERAGE_CAPACITY_KUBECONFIG_JED": "test-config",
        }), {"jed": {"kubeconfig": "test-config"}})

    def test_collector_selector_and_worker_allowlist_are_consistent(self):
        workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
        worker = (workflows / "coverage-worker-cs.yaml").read_text()
        allowlist = set(re.findall(r'"(cs-[a-z0-9]+-nc-n[0-2]-pr-v1)"', worker))
        self.assertEqual(allowlist, cap.POOLS)
        self.assertEqual(standby.FIRST_CS_POOLS, cap.POOLS)
        selector = (workflows / "coverage-queue-handoff.yaml").read_text()
        self.assertNotIn("CS_COVERAGE_CAPACITY_READ", selector)
        self.assertNotIn("CS_COVERAGE_CAPACITY_READ", worker)
        for site in cap.SITES:
            name = f"CS_COVERAGE_CAPACITY_KUBECONFIG_{site.upper()}"
            self.assertNotIn(name, selector)
            self.assertNotIn(name, worker)
        self.assertIn("COVERAGE_CS_FIRST_POOL_SNAPSHOT: ${{ inputs.first_pool_snapshot }}", selector)
        self.assertIn("COVERAGE_CS_SITE_RETRY: ${{ inputs.enable_cs_site_retry }}", selector)
        self.assertIn("github.actor == 'github-actions[bot]'", worker)
        self.assertIn("fromJSON(inputs.ticket || '{}').attempt == 1", worker)
        self.assertNotIn("32922", worker)

    def test_only_authorized_first_attempts_on_supported_bases_can_read_capacity(self):
        workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
        entry = (workflows / "coverage-ut-standby.yaml").read_text()
        before, capacity = entry.split("\n  read_cs_capacity:", 1)
        capacity = capacity.split("\n  legacy:", 1)[0]
        self.assertIn("id: entry", before)
        self.assertIn("Retain the authorized PR head receipt", before)
        self.assertNotIn("coverage_cs_capacity.py", before)
        self.assertLessEqual(cap.SNAPSHOT_SECONDS, 15)
        self.assertLess(cap.KUBECONFIG_PARSE_SECONDS, cap.SNAPSHOT_SECONDS)
        for gate in ("needs: check_coverage_eligibility", "continue-on-error: true",
                     "timeout-minutes: 2", "timeout-minutes: 1", "inputs.enable_cs_first_pool",
                     "needs.check_coverage_eligibility.outputs.route == 'cache'",
                     "needs.check_coverage_eligibility.outputs.allowed == 'true'", "github.run_attempt == 1",
                     "github.repository == 'matrixorigin/matrixone'",
                     "github.event_name == 'pull_request_target'",
                     "entrypoint.yaml@refs/heads/main", "github.event.pull_request.base.ref == 'main'",
                     "inputs.enable_4_2_dev && github.event.pull_request.base.ref == '4.2-dev'",
                     "entrypoint.yaml@refs/heads/4.2-dev"):
            self.assertIn(gate, capacity)
        for unrelated_gate in ("32922", "pull_request.number", "pull_request.draft", "kind/test-ci"):
            self.assertNotIn(unrelated_gate, capacity)
        self.assertIn("CS_COVERAGE_CAPACITY_READ: ${{ secrets.CS_COVERAGE_CAPACITY_READ }}", capacity)
        for site in cap.SITES:
            name = f"CS_COVERAGE_CAPACITY_KUBECONFIG_{site.upper()}"
            self.assertIn(name + ": ${{ secrets." + name + " }}", capacity)
            self.assertNotIn("secrets." + name, before)

    def test_optional_capacity_failure_or_skip_does_not_gate_the_dispatch(self):
        entry = (Path(__file__).resolve().parents[1] / ".github/workflows/coverage-ut-standby.yaml").read_text()
        route = entry.split("\n  ut-coverage-linux-x86:", 1)[1].split("\n  merge-coverage-groups:", 1)[0]
        self.assertIn("needs: [check_coverage_eligibility, read_cs_capacity]", route)
        condition = route.split("if: >-", 1)[1].split("strategy:", 1)[0]
        self.assertIn("!cancelled() && needs.check_coverage_eligibility.result == 'success'", condition)
        self.assertIn("needs.check_coverage_eligibility.outputs.allowed == 'true'", condition)
        self.assertNotIn("read_cs_capacity", condition)
        self.assertIn("needs.read_cs_capacity.result == 'success' && needs.read_cs_capacity.outputs.snapshot || ''",
                      route)


if __name__ == "__main__":
    unittest.main()
