"""CAS-backed admission adapter for isolated and opt-in PR control flows.

Only trusted callers may supply snapshots and terminal proofs. Claims and
idempotency receipts are updated together; automatic claim expiry is forbidden.
"""
import os
import sqlite3
import tempfile
import time

from race_admission import Admission
from race_cas_state import UnsafeState, transact


class SharedAdmission:
    def __init__(self, backend):
        self.backend = backend

    def _apply(self, operation_id, operation, *, intent, owner=None):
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
                if owner is not None and isinstance(result, dict) and result.get('action') == 'dispatch':
                    reservations = state.setdefault('reservations', {})
                    if not isinstance(reservations, dict) or operation_id in reservations:
                        raise UnsafeState('invalid or duplicated reservation')
                    claims = ([item['claim'] for item in result['plan']] if 'plan' in result
                              else [result['claim']])
                    reservations[operation_id] = dict(owner, claims=claims)
                return result
        return transact(self.backend, operation_id, mutate, intent=intent)

    def acquire(self, operation_id, kind, snapshot, *, now, coverage_reserve=2, exclude_sites=(), owner=None):
        started = time.monotonic()
        intent = {'action': 'acquire', 'kind': kind, 'snapshot': snapshot, 'now': now, 'reserve': coverage_reserve,
                  'exclude_sites': list(exclude_sites), 'owner': owner}
        return self._apply(operation_id, lambda a: a.acquire(kind, snapshot, now=now + time.monotonic() - started,
                                                              coverage_reserve=coverage_reserve,
                                                              exclude_sites=exclude_sites), intent=intent, owner=owner)

    def acquire_bundle(self, operation_id, snapshot, *, now, coverage_reserve=2, owner=None):
        started = time.monotonic()
        intent = {'action': 'bundle', 'snapshot': snapshot, 'now': now, 'reserve': coverage_reserve, 'owner': owner}
        def allocate(admission):
            selected = []
            for kind in ('coverage', 'coverage', 'race'):
                result = admission.acquire(kind, snapshot, now=now + time.monotonic() - started,
                                           coverage_reserve=coverage_reserve)
                if result['action'] != 'dispatch':
                    # All mutations are on a private scratch DB; a wait result
                    # does not commit any of these partial claims to S3.
                    return {'action': 'wait', 'reason': result['reason']}
                selected.append({'kind': kind, 'pool': result['pool'], 'claim': result['claim']})
            return {'action': 'dispatch', 'plan': selected}
        return self._apply(operation_id, allocate, intent=intent, owner=owner)

    def attach_worker(self, operation_id, claim_id, worker):
        return self._apply(operation_id, lambda a: a.attach_worker(claim_id, worker),
                           intent={'action': 'attach', 'claim': claim_id, 'worker': worker})

    def expire(self, operation_id, *, now):
        return self._apply(operation_id, lambda a: [list(row) for row in a.expire(now=now)],
                           intent={'action': 'expire', 'now': now})

    def release(self, operation_id, claim_id, *, proof, worker=None):
        return self._apply(operation_id, lambda a: a.release(claim_id, proof=proof, worker=worker),
                           intent={'action': 'release', 'claim': claim_id, 'proof': proof, 'worker': worker})
