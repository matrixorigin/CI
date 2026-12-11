"""Guarded timeout handoff: reserve elsewhere, fence, then dispatch.

This module does not issue GitHub cancellations. Its caller must fetch an
authenticated observation for the exact old workflow and must dispatch the
returned replacement at most once, retaining both capacity claims until each
worker is conclusively terminal. Ambiguous state/API outcomes must not trigger a
second dispatch or a speculative capacity release.
"""
import math

from race_fencing import Fence
from race_shared_admission import SharedAdmission


def prepare_handoff(backend, *, operation_id, ticket, kind, generation, old_claim, old_site,
                    old_worker, observation, snapshot, now, coverage_reserve=2, owner=None):
    observed_at = observation.get('observed_at') if isinstance(observation, dict) else None
    if (not isinstance(observation, dict) or observation.get('worker') != old_worker
            or observation.get('status') != 'queued' or 'runner_id' not in observation
            or observation['runner_id'] not in (None, 0) or 'runner_name' not in observation
            or observation['runner_name'] not in (None, '')
            or not isinstance(observed_at, (int, float)) or isinstance(observed_at, bool)
            or not math.isfinite(observed_at) or not 0 <= now - observed_at <= 10):
        return {'action': 'hold', 'reason': 'assignment_or_metadata_uncertain'}
    admission = SharedAdmission(backend)
    replacement = admission.acquire(operation_id + '-reserve', kind, snapshot, now=now,
                                    coverage_reserve=coverage_reserve, exclude_sites=(old_site,), owner=owner)
    if replacement['action'] != 'dispatch':
        return {'action': 'wait', 'reason': replacement['reason']}
    # If this CAS response is lost, propagate the uncertainty and retain both
    # claims. Retrying the same operation ID reconciles the committed result.
    decision = Fence(backend).handoff(operation_id + '-fence', ticket, generation,
                                       old_claim, replacement['claim'], observation)
    if decision['action'] != 'handoff':
        # No replacement dispatch has been attempted, so only this newly
        # reserved capacity can be safely returned.
        released = admission.release(operation_id + '-unused', replacement['claim'],
                                     proof='definitely_not_dispatched')
        if not released:
            raise RuntimeError('unused replacement claim could not be released')
        return {'action': 'hold', 'reason': 'worker_started_or_ticket_changed'}
    return {'action': 'dispatch', 'pool': replacement['pool'], 'claim': replacement['claim'],
            'generation': decision['generation'], 'old_claim': old_claim}
