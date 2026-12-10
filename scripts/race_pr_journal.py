"""Durable dispatch intentions in the same CAS object as capacity claims.

The intent is committed before a GitHub dispatch POST. If the POST response is
lost, another controller/reaper can search by nonce; it must never POST again.
"""
from race_cas_state import UnsafeState, _decode, transact


def _intents(state):
    intents = state.setdefault('intents', {})
    if not isinstance(intents, dict):
        raise UnsafeState('invalid dispatch journal')
    return intents


def _claim(state, claim):
    rows = [r for r in state['claims'] if isinstance(r, list) and len(r) == 8 and r[0] == claim]
    if len(rows) != 1:
        raise UnsafeState('missing or ambiguous claim')
    return rows[0]


class DispatchJournal:
    def __init__(self, backend):
        self.backend = backend

    def record(self, operation_id, record):
        required = ('ticket', 'generation', 'claim', 'kind', 'pool', 'nonce', 'parent', 'attempt',
                    'pr', 'base', 'head', 'source', 'created_at', 'dispatch_ref', 'revision')
        if not isinstance(record, dict) or any(k not in record for k in required):
            raise ValueError('incomplete dispatch intent')
        def change(state):
            row = _claim(state, record['claim'])
            ticket = state.get('tickets', {}).get(record['ticket'])
            if (row[1] != record['kind'] or row[2] != record['pool'] or row[5] is not None
                    or not isinstance(ticket, dict) or ticket.get('claim') != record['claim']
                    or ticket.get('generation') != record['generation'] or ticket.get('phase') != 'pending'):
                raise UnsafeState('dispatch intent does not own pending claim')
            intents = _intents(state)
            key = record['ticket'] + ':' + str(record['generation'])
            if key in intents:
                if intents[key] != record:
                    raise UnsafeState('conflicting dispatch intent')
                return {'action': 'recorded'}
            if any(i.get('nonce') == record['nonce'] for i in intents.values() if isinstance(i, dict)):
                raise UnsafeState('duplicate dispatch nonce')
            intents[key] = dict(record)
            return {'action': 'recorded'}
        return transact(self.backend, operation_id, change,
                        intent={'action': 'record_intent', 'record': record})

    def attach(self, operation_id, ticket, generation, claim, expected):
        if not isinstance(expected, dict) or not isinstance(expected.get('id'), int):
            raise ValueError('authenticated child metadata required')
        def change(state):
            row = _claim(state, claim)
            key = ticket + ':' + str(generation)
            intent = _intents(state).get(key)
            if not isinstance(intent, dict) or intent.get('claim') != claim:
                raise UnsafeState('unknown dispatch intent')
            if row[5] not in (None, str(expected['id'])):
                raise UnsafeState('claim already attached to another worker')
            if intent.get('expected') not in (None, expected):
                raise UnsafeState('intent already attached to another worker')
            row[5] = str(expected['id'])
            row[6] = 'dispatched' if row[6] == 'reserved' else row[6]
            intent['expected'] = expected
            return {'action': 'attached'}
        return transact(self.backend, operation_id, change,
                        intent={'action': 'attach_intent', 'ticket': ticket, 'generation': generation,
                                'claim': claim, 'expected': expected})

    def forget_terminal(self, operation_id, ticket, generation, claim):
        def change(state):
            key = ticket + ':' + str(generation)
            intent = _intents(state).get(key)
            if intent is None:
                return {'action': 'absent'}
            if intent.get('claim') != claim or any(row[0] == claim for row in state['claims']):
                raise UnsafeState('cannot forget live claim')
            del state['intents'][key]
            logical = state.get('tickets', {}).get(ticket)
            if isinstance(logical, dict) and logical.get('claim') == claim and logical.get('phase') == 'terminal':
                del state['tickets'][ticket]
            return {'action': 'forgotten'}
        return transact(self.backend, operation_id, change,
                        intent={'action': 'forget_terminal', 'ticket': ticket,
                                'generation': generation, 'claim': claim})

    def list(self):
        state = self.ledger()
        intents = _intents(state)
        if any(not isinstance(value, dict) for value in intents.values()):
            raise UnsafeState('invalid dispatch journal entry')
        return [dict(value) for value in intents.values()]

    def ledger(self):
        data, _ = self.backend.read()
        return _decode(data)

    def forget_reservation(self, operation_id, reservation_id):
        def change(state):
            reservations = state.setdefault('reservations', {})
            if not isinstance(reservations, dict):
                raise UnsafeState('invalid reservation journal')
            item = reservations.get(reservation_id)
            if item is None:
                return {'action': 'absent'}
            if not isinstance(item, dict) or any(
                    any(row[0] == claim for row in state['claims']) for claim in item.get('claims', [])):
                raise UnsafeState('cannot forget live reservation')
            del reservations[reservation_id]
            return {'action': 'forgotten'}
        return transact(self.backend, operation_id, change,
                        intent={'action': 'forget_reservation', 'reservation': reservation_id})
