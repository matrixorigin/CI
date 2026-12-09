"""Isolated CAS fencing for worker start versus timeout handoff.

The controller must authenticate the observed GitHub job and reserve the new
capacity before calling handoff. Revoking execution rights does not release the
old capacity claim or cancel its Actions run. A worker must claim execution
rights before checkout, credentials exposure, or PR code execution.
"""
from race_cas_state import UnsafeState, transact


def _tickets(state):
    tickets = state.setdefault('tickets', {})
    if not isinstance(tickets, dict):
        raise UnsafeState('invalid ticket state')
    return tickets


def _claim(state, claim):
    rows = [row for row in state['claims'] if isinstance(row, list) and len(row) == 8 and row[0] == claim]
    if len(rows) != 1:
        raise UnsafeState('missing or ambiguous capacity claim')
    return rows[0]


class Fence:
    def __init__(self, backend):
        self.backend = backend

    def create(self, operation_id, ticket, claim, kind):
        if not isinstance(ticket, str) or not ticket or kind not in ('coverage', 'race'):
            raise ValueError('invalid logical ticket')
        def change(state):
            row = _claim(state, claim)
            if row[1] != kind:
                raise UnsafeState('capacity claim kind mismatch')
            tickets = _tickets(state)
            if ticket in tickets:
                return {'action': 'exists'}
            if any(isinstance(existing, dict) and existing.get('claim') == claim for existing in tickets.values()):
                raise UnsafeState('capacity claim already belongs to another ticket')
            tickets[ticket] = {'generation': 1, 'claim': claim, 'kind': kind, 'phase': 'pending'}
            return {'action': 'created', 'generation': 1}
        return transact(self.backend, operation_id, change,
                        intent={'action': 'create', 'ticket': ticket, 'claim': claim, 'kind': kind})

    def replace_terminal(self, operation_id, ticket, generation, new_claim):
        """Reuse a logical ticket only after a verified terminal transition."""
        def change(state):
            tickets = _tickets(state)
            current = tickets.get(ticket)
            if not isinstance(current, dict):
                raise UnsafeState('unknown logical ticket')
            new = _claim(state, new_claim)
            if (current.get('generation') != generation or current.get('phase') != 'terminal'):
                return {'action': 'hold'}
            if (new[1] != current.get('kind') or new[5] is not None or new[6] != 'reserved'
                    or any(key != ticket and isinstance(value, dict) and value.get('claim') == new_claim
                           for key, value in tickets.items())):
                raise UnsafeState('invalid replacement capacity claim')
            current.update({'generation': generation + 1, 'claim': new_claim, 'phase': 'pending'})
            current.pop('worker', None)
            current.pop('terminal_worker', None)
            return {'action': 'replaced', 'generation': generation + 1}
        return transact(self.backend, operation_id, change,
                        intent={'action': 'replace_terminal', 'ticket': ticket,
                                'generation': generation, 'claim': new_claim})

    def start(self, operation_id, ticket, generation, claim, worker):
        if not isinstance(worker, str) or not worker:
            raise ValueError('invalid worker')
        def change(state):
            ticket_state = _tickets(state).get(ticket)
            if not isinstance(ticket_state, dict):
                raise UnsafeState('unknown logical ticket')
            row = _claim(state, claim)
            if row[5] != worker:
                raise UnsafeState('worker does not own capacity claim')
            if (ticket_state.get('generation') != generation or ticket_state.get('claim') != claim
                    or ticket_state.get('phase') != 'pending'):
                return {'action': 'stale'}
            ticket_state['phase'] = 'started'
            ticket_state['worker'] = worker
            return {'action': 'start'}
        return transact(self.backend, operation_id, change,
                        intent={'action': 'start', 'ticket': ticket, 'generation': generation,
                                'claim': claim, 'worker': worker})

    def handoff(self, operation_id, ticket, generation, old_claim, new_claim, observation):
        if not isinstance(observation, dict):
            raise ValueError('invalid observation')
        def change(state):
            ticket_state = _tickets(state).get(ticket)
            if not isinstance(ticket_state, dict):
                raise UnsafeState('unknown logical ticket')
            old = _claim(state, old_claim)
            new = _claim(state, new_claim)
            if (old_claim == new_claim or old[1] != new[1] or old[1] != ticket_state.get('kind')
                    or old[3] == new[3] or new[5] is not None or new[6] != 'reserved'):
                raise UnsafeState('invalid replacement capacity claim')
            if any(key != ticket and isinstance(value, dict) and value.get('claim') == new_claim
                   for key, value in _tickets(state).items()):
                raise UnsafeState('replacement already belongs to another ticket')
            if (ticket_state.get('generation') != generation or ticket_state.get('claim') != old_claim
                    or ticket_state.get('phase') != 'pending'):
                return {'action': 'hold'}
            # A partial or lagging GitHub job record is never proof of an idle
            # worker. An assigned runner keeps its existing reservation.
            if (not old[5] or observation.get('worker') != old[5] or observation.get('status') != 'queued' or 'runner_id' not in observation
                    or observation['runner_id'] not in (None, 0) or 'runner_name' not in observation
                    or observation['runner_name'] not in (None, '')):
                return {'action': 'hold'}
            ticket_state.update({'generation': generation + 1, 'claim': new_claim, 'phase': 'pending'})
            # Old claim deliberately remains charged until verified terminal.
            return {'action': 'handoff', 'generation': generation + 1, 'old_claim': old_claim}
        return transact(self.backend, operation_id, change,
                        intent={'action': 'handoff', 'ticket': ticket, 'generation': generation,
                                'old': old_claim, 'new': new_claim, 'observation': observation})
