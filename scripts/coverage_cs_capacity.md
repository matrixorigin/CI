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
that node. With missing inventory or an unavailable preflight, unmatched
groups enter the shared CS queue through the same reservation flow.

The selector checks a targeted reservation after three minutes if it is still
waiting. For a shared reservation it checks after five minutes and again at
15 minutes if capacity remains unknown. Each check uses the same bounded
capacity collector. A verified alternative CS pool takes precedence, with a
preference for another site. Before moving the group, the selector reconciles
any assignment that became visible during the capacity read and verifies
that an ungranted reservation has ended. A group can reserve up to four
distinct labels within its 30-minute selection budget. GitHub read cooldowns
can cross a queue checkpoint within that budget. The reservation identity and
grant bind one group to one worker.

A failed-job rerun rechecks the live PR and starts on the shared CS queue.
For a reserved group, the selector confirms that older grants have ended
before retrying. The worker validates the assigned runner and uses site-local
storage. The parent collects the selected group's profile and merges both groups.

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
