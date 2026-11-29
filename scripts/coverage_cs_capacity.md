# Inspect CS runner capacity

Run `python3 -m scripts.coverage_cs_capacity` to see current slots and pending
pods for approved CS Coverage runner sets. Slots account for node readiness,
CPU, memory and provisionable DirectPV space. Use this snapshot to investigate
a queue or size a runner set. GitHub Actions handles placement.

Set `CS_COVERAGE_CAPACITY_READ` to a JSON object keyed by site (`mty`,
`jed`, `mnl2`, `ruh`). Each entry has an HTTPS Kubernetes API origin
`server`, a short-lived read-only `token`, and the trusted `ca_pem` when
needed. The collector requires list access to nodes, pods, storage classes,
DirectPV drives, and the ARC runner sets in the `cicd` namespace.

The command writes aggregate JSON to stdout and reports unavailable sites
on stderr. A stalled site shares the 15-second collection budget with the
remaining sites. Pending runners consume slots before their pods bind.
Cordoned and terminating drives contribute zero slots.
