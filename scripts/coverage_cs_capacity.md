# Coverage runner placement

The protected PR workflow authorizes the exact head before choosing a
runner. Its existing hosted eligibility job reads ARC state for both
groups under one 15-second budget. Two verified spare online runners
send both groups straight to the shared CS queue. A single spare online
runner can fill one group while the collector checks cold capacity for
the other. The online read gets a 250-millisecond head start before
the cold scan proceeds in parallel. A completed cold result is usable
while the online read is still pending. Each group joins GitHub Actions
once as a native job. The assigned worker verifies the runner and uses
the site's local storage.

Prefer CS pools with verified capacity and spread the groups across
sites when possible. A slot is a registered idle runner or room to
provision another runner with the required CPU, memory and DirectPV
work volume. Pending ARC replicas consume provisionable capacity.
When all approved CS pools are accounted for, Shanghai can take one
group without a confirmed CS slot. When both groups lack a slot, the
other group stays eligible for the first CS capacity that returns.
A confirmed scheduling restriction contributes zero new slots on
that node. Missing inventory and uncertain capacity leave the
unmatched groups on the shared CS queue. A failed-job rerun uses
the shared CS queue and checks the live PR again.

The snapshot is advisory. Both paths deduct work that ARC already
assigned from the same count of spare online runners. A capped replica
count can conceal outstanding demand, so an ambiguous online offer
leaves the pool's capacity uncertain. Another job can claim capacity
after the read, and GitHub keeps the selected label for a queued job.
Inspect the assigned pool and ARC events if the runner cannot start.

## Capacity credentials and diagnostics

Set each `CS_COVERAGE_CAPACITY_KUBECONFIG_<SITE>` in the `ci` environment
to the approved read-only kubeconfig for JED, MTY, MNL2 or RUH. The
active context requires HTTPS and a static token or an inline client
certificate and key. Kubectl parses the config offline. Auth plugins,
file references, proxies and disabled TLS checks are rejected.
`CS_COVERAGE_CAPACITY_READ` also supports JSON entries with `server`,
`token` and an optional `ca_pem` for sites without a kubeconfig.

The credential needs list access to nodes, pods, storage classes,
DirectPV drives and ARC autoscaling runner sets, ephemeral runner sets
and ephemeral runners in `cicd`. Use the exact read-only identity to
verify these grants and confirm that Secret access and mutating verbs
are denied. The preflight exports just the selected runner labels.

Run `python3 -m scripts.coverage_cs_capacity` to inspect the same
capacity data. It writes aggregate JSON to stdout and reports
unavailable sites on stderr.
