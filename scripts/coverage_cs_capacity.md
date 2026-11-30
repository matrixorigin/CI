# Capacity-aware first placement for CS Coverage UT

The `enable_cs_first_pool` input is default-off. Once enabled in the protected
MatrixOne entrypoint, the initial run of every PR authorized for CS Coverage
against `main` or the existing opted-in `4.2-dev` path can use it, including
Draft PRs and PRs without `kind/test-ci`. It does not change the live PR identity,
membership, source or fixture checks. Synchronize the standby caller, both
worker pins and cross-repository contract to the same reviewed CI revision
before enabling the caller's `CS_COVERAGE_FIRST_POOL_ENABLED` setting. Missing
or disabled settings leave the existing routing in place.

Only the GitHub-hosted trusted preflight, after PR authorization, reads
capacity credentials. For a JED-only rollout, put the dedicated read-only
kubeconfig directly in the `ci` environment secret
`CS_COVERAGE_CAPACITY_KUBECONFIG_JED`. MTY, MNL2, and RUH use the analogous
site-suffixed secrets. The active context must use an HTTPS API origin and
self-contained authentication: a static token or an inline client
certificate/key pair, plus inline CA data when needed. The runner needs
`kubectl` for offline parsing only. The collector rejects auth plugins,
referenced credential files, proxies, and disabled TLS verification. It
keeps the same bounded, non-redirecting inventory reads.

The optional `CS_COVERAGE_CAPACITY_READ` JSON input remains supported for sites
without an individual kubeconfig secret. It is keyed by site; an entry has
`server` (an HTTPS Kubernetes API origin), `token` (a dedicated read-only
bearer credential), and optionally `ca_pem`. A configured but invalid
kubeconfig makes its site unavailable instead of silently trying the JSON
credential. Use a platform-approved network path and restricted identity.
Do not copy a personal kubeconfig or grant a CI credential access to Secrets
or to any write API. The read-only identity needs list access to nodes, pods,
storage classes, and DirectPV drives, plus list access to
`autoscalingrunnersets` and `ephemeralrunnersets` in the `cicd` namespace. The
preflight filters pod reads to candidate nodes. Standard Kubernetes RBAC grants
cluster-wide pod list access for that query, so approve this scope before
connecting a site.

No credential or Kubernetes resource body is passed to selectors or workers.
Only a timestamp and numerical capacity counts for allowlisted pools are
passed. Missing credentials, inaccessible data, stale data and insufficient
resources fall back to the shared queue. Sites run in parallel with one
15-second collection budget for both groups, including worker startup, offline
kubeconfig parsing and API reads. The parser's 10-second limit is inside that
budget, not additional. Two distinct pools with positive net capacity are
enough to return early. If the budget expires, only completed sites contribute,
and any group without a usable offer goes to the shared queue. The optional
read runs after authorization in its own hosted job, so its failure or timeout
does not invalidate authorization. Equally suitable pools are spread by parent
run ID. ARC 0.14 and 0.15 expose desired
replicas on the owned `EphemeralRunnerSet`. Pods already bound to the candidate node count
toward that target and already consume the node's resources. The remaining
desired replicas reduce the offer. Validate read access, S3 fixture health and
real allocations at the configured sites before enabling the repository setting.
Use the exact production preflight identity for this check: verify the required
list calls succeed, and use `kubectl auth can-i` to check that Secret access and
mutating verbs are denied. A successful inventory read with a deployment
kubeconfig is not evidence that this least-privilege check passed.

Cordoned and terminating DirectPV drives contribute no work slots, even when
their status is `Ready`.

An exact probe uses an approved CS scale set and a worker dispatched by GitHub
Actions. The worker still needs the exact parent grant before checking out PR
code. The selector starts the 30-second probe budget when it initiates the
reservation, including time in `pending`, `requested` or `waiting`. It then
checks the exact worker's assignment and run state. When GitHub starts
reporting an assignment, up to ten more seconds are available for runner
metadata to settle. A verified assignment wins. Otherwise the selector confirms
that worker is terminal before dispatching one shared CS reservation. Run
identity verification remains a prerequisite for withdrawal, and the handoff
window bounds cancellation. An attempt without a usable pool hint follows the
existing queue policy. The one-hour Shanghai timer starts at the first observed
CS queue wait.
