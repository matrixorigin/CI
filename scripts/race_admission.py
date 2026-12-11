"""Single-controller placement planner; NOT a distributed reservation store.

All admission decisions sharing this SQLite database are serialized. The
snapshot must conservatively account for other workloads. Claims are not
discarded just because a deadline passed: the controller must first confirm
the associated worker ended. It cannot coordinate independent Actions jobs
on different hosts; GitHub/ARC may queue when multiple PRs choose a pool.
"""

import math
import re
import sqlite3
import time
import uuid

TTL_SECONDS = 300
MAX_SNAPSHOT_AGE = 60


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0


class Admission:
    def __init__(self, path):
        self.path = path
        with self._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS claims (id TEXT PRIMARY KEY, kind TEXT NOT NULL, "
                       "pool TEXT NOT NULL, site TEXT NOT NULL, node TEXT NOT NULL, worker TEXT, "
                       "state TEXT NOT NULL, deadline REAL NOT NULL)")

    def _connect(self):
        return sqlite3.connect(self.path, timeout=10, isolation_level=None)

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
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            claims = db.execute("SELECT kind, site, node FROM claims").fetchall()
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
            # Every site needs a verified node, and duplicate node identities
            # must never be counted twice toward available capacity.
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
                db.rollback()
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
                db.rollback()
                return {"action": "wait", "reason": "no_capacity"}
            _, _, site, node = max(choices, key=lambda x: (x[0], x[1], x[2]))
            node_id = node['node'][-1]
            pool = f"cs-{site}-nc-n{node_id}{'-pr' if kind == 'coverage' else ''}-v1"
            claim_id = uuid.uuid4().hex
            db.execute("INSERT INTO claims VALUES (?, ?, ?, ?, ?, NULL, 'reserved', ?)",
                       (claim_id, kind, pool, site, node["node"], now + TTL_SECONDS))
            db.commit()
            return {"action": "dispatch", "claim": claim_id, "pool": pool}

    def attach_worker(self, claim_id, worker):
        if not isinstance(worker, str) or not worker:
            raise ValueError("worker identity required")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            updated = db.execute("UPDATE claims SET worker=?, state=CASE WHEN state='reconcile' "
                                 "THEN 'reconcile' ELSE 'dispatched' END "
                                 "WHERE id=? AND state IN ('reserved','reconcile') AND worker IS NULL",
                                 (worker, claim_id)).rowcount
            db.commit()
            return updated == 1

    def expire(self, *, now=None):
        """Mark overdue claims for reconciliation; never infer worker ended."""
        now = time.time() if now is None else now
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE claims SET state='reconcile' WHERE deadline<=?", (now,))
            rows = db.execute("SELECT id,worker FROM claims WHERE state='reconcile'").fetchall()
            db.commit()
            return rows

    def release(self, claim_id, *, proof, worker=None):
        """Caller must supply independently verified terminal/no-dispatch proof.

        A reservation with an ambiguous dispatch must remain held. A worker
        known to be assigned/running is not released merely on timeout.
        """
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT worker FROM claims WHERE id=?", (claim_id,)).fetchone()
            if row is None:
                db.rollback()
                return False
            valid = (row[0] is None and proof == "definitely_not_dispatched") or (
                row[0] is not None and worker == row[0] and proof == "verified_terminal")
            if not valid:
                db.rollback()
                return False
            db.execute("DELETE FROM claims WHERE id=?", (claim_id,))
            db.commit()
            return True
