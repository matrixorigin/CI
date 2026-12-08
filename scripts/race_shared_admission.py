"""Isolated CAS-backed admission adapter; not wired to production CI.

Only trusted callers may supply snapshots and terminal proofs. Claims and
idempotency receipts are updated together; automatic claim expiry is forbidden.
"""
import os
import sqlite3
import tempfile

from race_admission import Admission
from race_cas_state import UnsafeState, transact


class SharedAdmission:
    def __init__(self, backend):
        self.backend = backend

    def _apply(self, operation_id, operation):
        def mutate(state):
            # Local SQLite is used only as a deterministic scratch engine;
            # S3 CAS, not this file, is the cross-host serialization point.
            with tempfile.TemporaryDirectory(prefix='race-admission-') as directory:
                admission = Admission(os.path.join(directory, 'state.db'))
                with sqlite3.connect(admission.path) as db:
                    for row in state['claims']:
                        if not isinstance(row, list) or len(row) != 8:
                            raise UnsafeState('invalid claim')
                        db.execute('INSERT INTO claims VALUES (?, ?, ?, ?, ?, ?, ?, ?)', row)
                result = operation(admission)
                with sqlite3.connect(admission.path) as db:
                    state['claims'] = [list(row) for row in db.execute(
                        'SELECT id,kind,pool,site,node,worker,state,deadline FROM claims ORDER BY id')]
                return result
        return transact(self.backend, operation_id, mutate)

    def acquire(self, operation_id, kind, snapshot, *, now, coverage_reserve=2):
        return self._apply(operation_id, lambda a: a.acquire(kind, snapshot, now=now,
                                                              coverage_reserve=coverage_reserve))

    def attach_worker(self, operation_id, claim_id, worker):
        return self._apply(operation_id, lambda a: a.attach_worker(claim_id, worker))

    def expire(self, operation_id, *, now):
        return self._apply(operation_id, lambda a: [list(row) for row in a.expire(now=now)])

    def release(self, operation_id, claim_id, *, proof, worker=None):
        return self._apply(operation_id, lambda a: a.release(claim_id, proof=proof, worker=worker))
