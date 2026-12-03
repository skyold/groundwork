"""Pre-authorized closure, reconciliation and reopen policy (E1 evidence 9).

Evidence 9 asks for four properties that the raw store does not enforce:

* automatic closure may only cover pre-authorized work item classes;
* the creator identity alone never authorizes a closure;
* an unknown closure outcome must be reconciled before it can close anything;
* a rejected parent candidate or a regression may reopen a closed work item by
  policy without deleting the closure history.

This module keeps the caller-facing rules in one deterministic place. The
authorization, operation reconciliation, claim finalization and CLOSED write
itself happen inside one transactional store method, so a caller that reaches
the store directly cannot skip them. It is pure standard library, performs no
network or GitHub writes, and never removes or edits an existing closure event.

The begin/unknown/reconcile helpers here only handle closure.github-close
operations: an external adapter starts one before it writes to GitHub, records
an unknown outcome when the answer is not observable, and reconciles it after a
query. The local close and reopen transactions record their own
closure.local-close / closure.local-reopen operations instead, so they never
claim an external GitHub write happened.
"""

from __future__ import annotations

from typing import Any, Mapping

from .errors import (
    ClosureDenied,
    ControlPlaneError,
    OperationConflict,
)
from .store import (
    CLOSABLE_STATES,
    CLOSURE_AUTHORITY_AGENT,
    CLOSURE_OPERATION_KIND,
    CLOSURE_POLICIES,
    PREAUTHORIZED_ISSUE_CLASSES,
    REOPEN_POLICIES,
    REQUESTER_KINDS,
    ClosureEvent,
    ClosureRequester,
    ControlStore,
    OperationRecord,
    WorkItemPolicy,
    closure_evidence_payload,
    closure_operation_digest,
    closure_operation_payload,
    closure_operation_prefix,
    operation_key_token,
    reopen_operation_prefix,
)

RECONCILED_OUTCOMES = ("succeeded", "failed")


def _require_authorized_requester(requester: ClosureRequester) -> None:
    if not isinstance(requester, ClosureRequester):
        raise ControlPlaneError("a closure request needs an explicit requester")
    if requester.kind == "creator":
        raise ClosureDenied(
            "the creator identity alone cannot close or reopen a work item"
        )


def _require_preauthorized_class(
    store: ControlStore,
    work_item_id: str,
    *,
    require_closable: bool = True,
) -> WorkItemPolicy:
    facts = store.work_item_policy(work_item_id)
    if facts.closure_authority != CLOSURE_AUTHORITY_AGENT:
        raise ClosureDenied(
            f"work item {work_item_id} is owned by {facts.closure_authority}"
        )
    if facts.issue_class not in PREAUTHORIZED_ISSUE_CLASSES:
        raise ClosureDenied(
            f"issue class {facts.issue_class} is not pre-authorized for automatic closure"
        )
    if require_closable and facts.state not in CLOSABLE_STATES:
        raise ClosureDenied(f"work item {work_item_id} is {facts.state}")
    return facts


def _validate_operation_key(operation_key: str, work_item_id: str) -> str:
    """A closure key is exactly the work item namespace plus one token."""
    prefix = closure_operation_prefix(work_item_id)
    if operation_key_token(prefix, operation_key) is None:
        raise ControlPlaneError(
            f"operation key must be {prefix}<token> with no other work item prefix"
        )
    return operation_key


def _validate_reopen_operation_key(operation_key: str, work_item_id: str) -> str:
    prefix = reopen_operation_prefix(work_item_id)
    if operation_key_token(prefix, operation_key) is None:
        raise ControlPlaneError(
            f"reopen operation key must be {prefix}<token>"
            " with no other work item prefix"
        )
    return operation_key


def operation_key_prefix(work_item_id: str) -> str:
    """Closure operation keys are namespaced by work item so they cannot cross-use."""
    return closure_operation_prefix(work_item_id)


def _require_cleared_kind(
    store: ControlStore,
    work_item_id: str,
    operation_key: str,
    *,
    evidence: Mapping[str, Any] | None = None,
) -> OperationRecord:
    record = store.get_operation(operation_key)
    if operation_key_token(closure_operation_prefix(work_item_id), operation_key) is None:
        raise OperationConflict(
            f"operation {operation_key} does not belong to work item {work_item_id}"
        )
    facts = store.work_item_policy(work_item_id)
    if facts.closure_policy is None or facts.closure_policy not in CLOSURE_POLICIES:
        raise ClosureDenied(
            f"work item {work_item_id} has no pre-authorized closure policy"
        )
    expected = closure_operation_digest(
        work_item_id, str(facts.closure_policy), evidence
    )
    if record.payload_hash != expected:
        raise OperationConflict(
            f"operation {operation_key} payload is not bound to work item"
            f" {work_item_id} and its registered policy"
        )
    if record.kind != CLOSURE_OPERATION_KIND:
        raise OperationConflict(
            f"operation {operation_key} is {record.kind}, not a closure operation"
        )
    return record


def close_preauthorized(
    store: ControlStore,
    work_item_id: str,
    *,
    policy: str,
    evidence_digest: str,
    requester: ClosureRequester,
    evidence: Mapping[str, Any] | None = None,
    operation_key: str | None = None,
    claim_id: str | None = None,
    disposition: str = "completed",
) -> ClosureEvent:
    """Close with structured evidence bound to the operation and audit."""
    _require_authorized_requester(requester)
    if policy not in CLOSURE_POLICIES:
        raise ClosureDenied(f"unknown closure policy: {policy}")
    facts = _require_preauthorized_class(store, work_item_id, require_closable=False)
    if facts.closure_policy is None or policy != str(facts.closure_policy):
        raise ClosureDenied(
            f"closure policy {policy} does not match the registered policy"
        )
    if disposition != "completed":
        raise ClosureDenied(f"disposition {disposition} is not a completion")
    if not isinstance(operation_key, str) or not operation_key.strip():
        raise ClosureDenied("a closure requires a stable operation key")
    allowed = _validate_operation_key(operation_key, work_item_id)
    # The store owns the transaction: item state, operation reconciliation,
    # exact key shape and the same-key replay are decided atomically there.
    return store._close_preauthorized_work_item(
        work_item_id,
        disposition=disposition,
        policy=policy,
        evidence_digest=evidence_digest,
        requester=requester,
        evidence=closure_evidence_payload(evidence),
        operation_key=allowed,
        claim_id=claim_id,
    )


def begin_closure_operation(
    store: ControlStore,
    work_item_id: str,
    *,
    policy: str,
    operation_key: str,
    requester: ClosureRequester,
    evidence: Mapping[str, Any] | None = None,
) -> OperationRecord:
    _require_authorized_requester(requester)
    if policy not in CLOSURE_POLICIES:
        raise ClosureDenied(f"unknown closure policy: {policy}")
    operation_key = _validate_operation_key(operation_key, work_item_id)
    # Read policy facts without requiring a closable state first: a closure
    # retires the work item, but an adapter that lost the response must still
    # be able to retry its begin call and receive the recorded operation.
    facts = _require_preauthorized_class(store, work_item_id, require_closable=False)
    if facts.closure_policy is None or policy != str(facts.closure_policy):
        raise ClosureDenied(
            f"closure policy {policy} does not match the registered policy"
        )
    # A terminal operation is replayed as the original result even though the
    # work item is now CLOSED, but only while that closure is still the latest
    # lifecycle event; a pending/unknown record still has to pass the
    # closable-state gate below before it can be handed back.
    replayed = store._closure_operation_replay(
        operation_key,
        work_item_id=work_item_id,
        expected_digest=closure_operation_digest(work_item_id, policy, evidence),
    )
    if replayed is not None:
        return replayed
    if facts.state not in CLOSABLE_STATES:
        raise ClosureDenied(f"work item {work_item_id} is {facts.state}")
    return store.begin_operation(
        operation_key,
        kind=CLOSURE_OPERATION_KIND,
        payload=closure_operation_payload(work_item_id, policy, evidence),
    )


def record_closure_unknown(
    store: ControlStore,
    work_item_id: str,
    operation_key: str,
    *,
    requester: ClosureRequester,
    evidence: Mapping[str, Any] | None = None,
) -> OperationRecord:
    _require_authorized_requester(requester)
    key = _validate_operation_key(operation_key, work_item_id)
    _require_cleared_kind(store, work_item_id, key, evidence=evidence)
    return store.mark_operation_unknown(key, kind=CLOSURE_OPERATION_KIND)


def reconcile_closure(
    store: ControlStore,
    work_item_id: str,
    operation_key: str,
    *,
    outcome: str,
    requester: ClosureRequester,
    evidence: Mapping[str, Any] | None = None,
) -> OperationRecord:
    _require_authorized_requester(requester)
    if outcome not in RECONCILED_OUTCOMES:
        raise ControlPlaneError("outcome must be succeeded or failed")
    key = _validate_operation_key(operation_key, work_item_id)
    _require_cleared_kind(store, work_item_id, key, evidence=evidence)
    return store.reconcile_operation(
        key, outcome=outcome, kind=CLOSURE_OPERATION_KIND
    )


def reopen_work_item(
    store: ControlStore,
    work_item_id: str,
    *,
    reason: str,
    evidence_digest: str,
    requester: ClosureRequester,
    operation_key: str | None = None,
) -> str:
    _require_authorized_requester(requester)
    if reason not in REOPEN_POLICIES:
        raise ClosureDenied(f"unknown reopen policy: {reason}")
    if not isinstance(evidence_digest, str) or not evidence_digest.strip():
        raise ClosureDenied("reopen requires a non-empty evidence digest")
    if not isinstance(operation_key, str) or not operation_key.strip():
        raise ClosureDenied("a reopen requires a stable operation key")
    allowed = _validate_reopen_operation_key(operation_key, work_item_id)
    return store._reopen_closed_work_item(
        work_item_id,
        reason=reason,
        evidence_digest=evidence_digest,
        requester=requester,
        operation_key=allowed,
    )


__all__ = [
    "CLOSURE_OPERATION_KIND",
    "ClosureRequester",
    "PREAUTHORIZED_ISSUE_CLASSES",
    "REOPEN_POLICIES",
    "REQUESTER_KINDS",
    "begin_closure_operation",
    "closure_evidence_payload",
    "operation_key_prefix",
    "close_preauthorized",
    "reconcile_closure",
    "record_closure_unknown",
    "reopen_work_item",
]
