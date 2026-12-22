"""In-process placement planner for one PR's Coverage and Race workers.

It accounts for selections made by this controller only. Independent PRs may
select the same pool; GitHub/ARC queues them. No shared reservation persists.
"""

import math
import re
import time
import uuid

MAX_SNAPSHOT_AGE = 60


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0


class Admission:
    def __init__(self):
        self.claims = {}

    def acquire(self, kind, snapshot, *, now=None, coverage_reserve=2, exclude_sites=()):
        now = time.time() if now is None else now
        if kind not in ("coverage", "race"):
            raise ValueError("invalid kind")
        if (not isinstance(exclude_sites, (tuple, list)) or
                any(site not in ('jed', 'mty', 'mnl2', 'ruh') for site in exclude_sites)):
            raise ValueError('invalid excluded site')
        if (not isinstance(snapshot, dict) or snapshot.get("complete") is not True
                or not _number(now) or not _number(snapshot.get("captured_at"))
                or not 0 <= now - snapshot["captured_at"] <= MAX_SNAPSHOT_AGE
                or not isinstance(snapshot.get("nodes"), list)
                or not isinstance(coverage_reserve, int) or isinstance(coverage_reserve, bool)
                or coverage_reserve < 0):
            return {"action": "wait", "reason": "invalid_snapshot"}
        claims = [(item['kind'], item['site'], item['node']) for item in self.claims.values()]
        rows = []
        for node in snapshot["nodes"]:
            if not isinstance(node, dict) or node.get("verified") is not True:
                continue
            site, name = node.get("site"), node.get("node")
            if site not in ("jed", "mty", "mnl2", "ruh") or not isinstance(name, str) or not re.fullmatch(r"mo-standard-[012]", name):
                continue
            fields = ("cpu_m", "memory_gib", "pods", "race_pool_free", "coverage_pool_free",
                      "coverage_disk_slots", "race_disk_free_gib", "coverage_cpu_m", "coverage_memory_gib")
            if not all(_number(node.get(field)) for field in fields):
                continue
            if not node["coverage_cpu_m"] or not node["coverage_memory_gib"]:
                continue
            race = sum(k == "race" and s == site and n == name for k, s, n in claims)
            cov = sum(k == "coverage" and s == site and n == name for k, s, n in claims)
            cpu = node["cpu_m"] - 7000 * race - node["coverage_cpu_m"] * cov
            mem = node["memory_gib"] - 14 * race - node["coverage_memory_gib"] * cov
            pods = node["pods"] - race - cov
            cov_slots = max(0, int(min(cpu // node["coverage_cpu_m"], mem // node["coverage_memory_gib"],
                                       pods, node["coverage_pool_free"] - cov,
                                       node["coverage_disk_slots"] - cov)))
            rows.append(dict(node=node, cpu=cpu, mem=mem, pods=pods, race=race, cov=cov, slots=cov_slots))
        # Require a verified node for every available site; never count duplicates.
        identities = [(r['node']['site'], r['node']['node']) for r in rows]
        verified_sites = {site for site, _ in identities}
        site_status = snapshot.get('site_status')
        if site_status is None:
            complete_sites = verified_sites == {'jed', 'mty', 'mnl2', 'ruh'}
        else:
            complete_sites = (isinstance(site_status, dict) and
                              set(site_status) == {'jed', 'mty', 'mnl2', 'ruh'} and
                              set(site_status.values()) <= {'verified', 'unavailable'} and
                              verified_sites == {site for site, status in site_status.items()
                                                 if status == 'verified'} and bool(verified_sites))
        if not complete_sites or len(set(identities)) != len(identities):
            return {"action": "wait", "reason": "incomplete_nodes"}
        total = sum(r["slots"] for r in rows)
        choices = []
        for row in rows:
            node = row["node"]
            if node['site'] in exclude_sites:
                continue
            if kind == "coverage":
                if row["slots"] < 1:
                    continue
                after = total - 1
            else:
                if (node['node'] != 'mo-standard-0' or row["cpu"] < 7000 or row["mem"] < 14 or row["pods"] < 1
                        or node["race_pool_free"] - row["race"] < 1
                        or node["race_disk_free_gib"] - row["race"] * 60 < 60):
                    continue
                left = max(0, int(min((row["cpu"] - 7000) // node["coverage_cpu_m"],
                                      (row["mem"] - 14) // node["coverage_memory_gib"],
                                      row["pods"] - 1, node["coverage_pool_free"] - row["cov"],
                                      node["coverage_disk_slots"] - row["cov"])))
                after = total - row["slots"] + left
                if after < coverage_reserve:
                    continue
            choices.append((after, row["cpu"], node["site"], node))
        if not choices:
            return {"action": "wait", "reason": "no_capacity"}
        _, _, site, node = max(choices, key=lambda x: (x[0], x[1], x[2]))
        node_id = node['node'][-1]
        pool = f"cs-{site}-nc-n{node_id}{'-pr' if kind == 'coverage' else ''}-v1"
        claim_id = uuid.uuid4().hex
        self.claims[claim_id] = dict(kind=kind, pool=pool, site=site, node=node['node'])
        return {"action": "dispatch", "claim": claim_id, "pool": pool}

    def release_unused(self, claim_id):
        """Return a partial selection before any worker has been dispatched."""
        return self.claims.pop(claim_id, None) is not None
