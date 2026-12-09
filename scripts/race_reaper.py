"""Release capacity only after the exact fenced worker is confirmed terminal."""
from race_cas_state import UnsafeState, transact


def release_terminal(backend, *, operation_id, claim, expected, observed):
    """Fail closed for unavailable, partial, mismatched, or nonterminal metadata.

    The caller must obtain `observed` directly from an authenticated GitHub API,
    not from a PR input or a stale log. `expected` must be created by the
    trusted dispatch controller when the worker is first identified.
    """
    required = ('id', 'repository', 'path', 'event', 'head_branch', 'head_sha', 'run_attempt', 'display_title')
    if not isinstance(expected, dict) or not isinstance(observed, dict):
        return {'action': 'hold', 'reason': 'metadata_unavailable'}
    if any(key not in expected or key not in observed for key in required):
        return {'action': 'hold', 'reason': 'metadata_incomplete'}
    def repository_name(value):
        return value.get('full_name') if isinstance(value, dict) else None

    expected_repo = repository_name(expected['repository'])
    observed_repo = repository_name(observed['repository'])
    if not expected_repo or not observed_repo:
        return {'action': 'hold', 'reason': 'metadata_incomplete'}
    if expected_repo != observed_repo or any(
        observed[key] != expected[key] for key in required if key != 'repository'
    ):
        return {'action': 'hold', 'reason': 'identity_mismatch'}
    if observed.get('status') != 'completed':
        return {'action': 'hold', 'reason': 'worker_not_terminal'}
    # Update the logical ticket and release the resource in the same CAS.
    # Otherwise a terminal worker could leave a ticket pointing at a claim
    # that has already disappeared, preventing any safe retry.
    def release(state):
        rows = [row for row in state['claims'] if isinstance(row, list) and len(row) == 8 and row[0] == claim]
        if len(rows) != 1 or rows[0][5] != str(expected['id']):
            return {'action': 'hold', 'reason': 'claim_mismatch'}
        tickets = state.get('tickets', {})
        if not isinstance(tickets, dict):
            raise UnsafeState('invalid ticket state')
        active = [item for item in tickets.values() if isinstance(item, dict) and item.get('claim') == claim]
        if len(active) > 1:
            raise UnsafeState('claim belongs to multiple tickets')
        if active:
            active[0]['phase'] = 'terminal'
            active[0]['terminal_worker'] = str(expected['id'])
        state['claims'].remove(rows[0])
        return {'action': 'released', 'reason': 'terminal'}
    return transact(backend, operation_id, release,
                    intent={'action': 'release_terminal', 'claim': claim, 'expected': expected})
