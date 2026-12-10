"""Conditional-write state envelope for isolated, fail-closed coordination.

The backend must provide read() -> (object bytes or None, ETag or None), and
write(data, expected_etag) with atomic If-Match/If-None-Match semantics. A
write conflict raises Conflict; uncertain outcomes raise OutcomeUnknown.
This module performs no dispatch or network I/O by itself.
"""
import copy
import hashlib
import json
import time
import uuid


class Conflict(Exception):
    pass


class OutcomeUnknown(Exception):
    pass


class UnsafeState(Exception):
    pass


def _decode(data):
    if data is None:
        return {"version": 1, "nonce": "", "claims": [], "operations": {}}
    if not isinstance(data, bytes) or len(data) > 1024 * 1024:
        raise UnsafeState("invalid object size")
    try:
        result = json.loads(data)
    except (ValueError, UnicodeError) as error:
        raise UnsafeState("invalid object format") from error
    if (not isinstance(result, dict) or result.get("version") != 1
            or not isinstance(result.get("claims"), list)
            or not isinstance(result.get("operations"), dict)
            or not isinstance(result.get("nonce"), str)):
        raise UnsafeState("invalid object schema")
    return result


def transact(backend, operation_id, operation, *, intent=None, attempts=12):
    """Apply a side-effect-free operation once, even after an unknown result.

    All clients must use the same operation ID when retrying an uncertain
    request. The operation receives a private state copy and returns a JSON
    serializable result. The complete result is recorded in the same CAS as
    the claim changes. It must never perform a dispatch or any other I/O.
    """
    if not isinstance(operation_id, str) or not operation_id or len(operation_id) > 200:
        raise ValueError("invalid operation id")
    try:
        fingerprint = hashlib.sha256(json.dumps(intent, sort_keys=True, separators=(',', ':'),
                                                allow_nan=False).encode()).hexdigest()
    except (TypeError, ValueError) as error:
        raise ValueError('invalid operation intent') from error
    uncertain = False
    for _ in range(attempts):
        try:
            data, etag = backend.read()
        except Exception as error:
            raise OutcomeUnknown("cannot confirm shared state") from error
        state = _decode(data)
        if operation_id in state["operations"]:
            receipt = state["operations"][operation_id]
            if not isinstance(receipt, dict) or receipt.get('fingerprint') != fingerprint or 'result' not in receipt:
                raise UnsafeState('operation id reused with different intent')
            return receipt['result']
        updated = copy.deepcopy(state)
        result = operation(updated)
        # A rejected admission is not a durable reservation: the exact same
        # request must be able to retry once capacity is released.
        if isinstance(result, dict) and result.get('action') == 'wait':
            return result
        # A parent controller cannot live beyond GitHub's bounded job window.
        # Old idempotency receipts are safe to prune after two days; active
        # claims and dispatch intents are separate and are never TTL-pruned.
        cutoff = time.time() - 48 * 3600
        updated['operations'] = {key: receipt for key, receipt in updated['operations'].items()
                                 if not isinstance(receipt, dict) or
                                 not isinstance(receipt.get('recorded_at'), (int, float)) or
                                 receipt['recorded_at'] >= cutoff}
        updated["operations"][operation_id] = {'fingerprint': fingerprint, 'result': result,
                                                'recorded_at': time.time()}
        # A unique nonce prevents an old ETag becoming valid again after ABA.
        updated["nonce"] = uuid.uuid4().hex
        try:
            payload = json.dumps(updated, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        except (TypeError, ValueError) as error:
            raise UnsafeState("operation result is not serializable") from error
        if len(payload) > 1024 * 1024:
            raise UnsafeState("shared state exceeds safety limit")
        try:
            backend.write(payload, etag)
            return result
        except Conflict:
            continue
        except OutcomeUnknown:
            uncertain = True
            # Re-read and inspect the committed operation ID before retrying.
            continue
    if uncertain:
        raise OutcomeUnknown("write result could not be reconciled")
    raise Conflict("too much concurrent contention")
