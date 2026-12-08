"""Conservative timeout reconciliation for isolated admission experiments.

Provider methods are deliberately injected; no job is canceled from this
module unless the caller supplies an independently authenticated provider.
"""


def reconcile_claim(admission, provider, claim_id, worker, *, operation_id):
    """Reconcile one overdue claim; fail closed on missing or ambiguous state.

    A queued job with a runner identity is already assigned and must never be
    canceled merely because its status has not caught up. Cancellation is only
    requested for a confirmed unassigned queued worker, and the claim remains
    held until a subsequent independent read confirms the exact worker ended.
    """
    if not worker:
        # A timed-out POST can succeed even if its response is lost. A provider
        # must positively establish that nothing was dispatched, not just fail
        # to find a worker in an eventually consistent listing.
        if provider.definitely_not_dispatched(claim_id) is not True:
            return 'held_ambiguous_dispatch'
        return 'released' if admission.release(operation_id, claim_id,
                                                proof='definitely_not_dispatched') else 'held'
    state = provider.observe(worker)
    if not isinstance(state, dict) or state.get('worker') != worker:
        return 'held_unverified_worker'
    if state.get('terminal') is True:
        return 'released' if admission.release(operation_id, claim_id, proof='verified_terminal',
                                                worker=worker) else 'held'
    if state.get('status') != 'queued' or state.get('runner_id') is not None or state.get('runner_name'):
        return 'held_assigned_or_active'
    # Re-read immediately before cancellation; this is not itself atomic.
    # The provider must perform an atomic conditional cancel or return False;
    # a normal observe-then-cancel API is not sufficient.
    current = provider.observe(worker)
    if (not isinstance(current, dict) or current.get('worker') != worker or current.get('terminal') is True
            or current.get('status') != 'queued' or current.get('runner_id') is not None or current.get('runner_name')):
        return 'held_changed'
    if provider.cancel_if_unassigned(worker) is not True:
        return 'held_cancel_unconfirmed'
    after = provider.observe(worker)
    if not isinstance(after, dict) or after.get('worker') != worker or after.get('terminal') is not True:
        return 'held_until_terminal'
    return 'released' if admission.release(operation_id, claim_id, proof='verified_terminal',
                                            worker=worker) else 'held'
