# Coverage runner placement

The protected PR workflow authorizes the exact head before choosing a
runner. Its existing hosted eligibility job reads ARC state for both
groups under one 15-second budget. Two verified spare online runners
send both groups straight to the native shared CS queue. A single spare
online runner can fill one group while the collector checks cold capacity
for the other. The online read gets a 250-millisecond head start. The cold
scan keeps completed node offers when a peer times out or returns an error.
Both paths use ARC readiness and assigned-job accounting across ARC versions.

Prefer CS pools with verified capacity and spread the groups across
sites when possible. A slot is a registered idle runner or room to
provision another runner with the required CPU, memory and DirectPV
work volume. Pending ARC replicas consume provisionable capacity.
When all approved CS pools are accounted for and there are too few CS slots,
group 1 can use Shanghai immediately. The same group owns overflow during
reassignment, so a run can place at most one group there.
A confirmed scheduling restriction contributes zero new slots on
that node. Missing inventory and uncertain capacity leave unmatched groups
on the shared CS queue.

A targeted CS or Shanghai placement uses the existing single-group reservation.
The selector allows three minutes for runner assignment once the reservation is
visible. It checks for an assignment at the deadline and grants a worker that
has picked up the job. If the reservation still cannot start, the selector
withdraws it and verifies that it ended before refreshing capacity once. A
verified alternative CS pool takes precedence, with a preference for another
site. If there is insufficient evidence, the group enters the shared CS queue.
The selector allows 15 minutes for a final shared reservation and 30 minutes
for selection overall. The reservation identity and grant bind one group to one
worker. GitHub schedules native shared groups directly.

A failed-job rerun uses the shared CS queue and rechecks the live PR. The
selector confirms that older grants for that group have ended before retrying.
The worker validates the assigned runner and uses site-local storage. The
parent collects the selected group's profile and merges both groups.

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
are denied. The placement output carries group labels and a snapshot timestamp.
The credentials are only used by hosted preflight and recovery steps.

Run `python3 -m scripts.coverage_cs_capacity` to inspect the same
capacity data. It writes aggregate JSON to stdout and reports
unavailable sites on stderr.
