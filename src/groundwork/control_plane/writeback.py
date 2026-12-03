"""Idempotent outbound write-back driven by control-store operation keys.

E1 evidence 8 (doc/08 section 13): a repeated write-back, an API timeout, or a
process restart must not create a parallel issue, comment, or pull request.

Every outbound action is recorded under one operation key. Exactly one attempt
may create the external object: before it inserts the pending operation row it
holds a per-key creation lease (an advisory file lock beside the control
database), and it keeps that lease until its outcome is recorded. The first
caller also inserts the pending operation row with an attempt-unique kind, so
the control store's primary key and transaction turn every competing insert
into an OperationConflict instead of a silent "record already exists". The
loser therefore fails closed, never reaches the adapter's create(), and is
told to reconcile later. A call whose outcome was not recorded is never
retried automatically: the caller must query the external system with
resolve() first.

A pending row alone does not prove that its creator stopped. The row becomes
reconcilable only once the creation lease is free, and the operating system
releases that lease when its holder exits. resolve() therefore never settles a
live attempt from one not-found lookup: while the lease is held it leaves the
row pending and reports that reconciliation must be retried later.

A missing local row does not prove that no external object exists either: the
control database may have been lost, restored, or corrupted. A caller that
holds the creation lease but finds no local row therefore queries the external
system with adapter.lookup(key) before it writes. That query has exactly two
authoritative answers. Returning the external object proves an earlier write
happened, so it is adopted and recorded as succeeded without a second create().
Returning None means the adapter can prove that no object exists for this key
and that none can still appear, which is the only confirmed absence that may
proceed to the first create(). Every other answer is indeterminate: a timeout,
a transport error, a 5xx response, or any adapter-specific exception is
recorded as unknown, which is non-terminal - never failed, never created - so
resolve() can query the external system again later.

Cross-process safety therefore rests on the store's atomic operation row and
the creation lease, not on _PROCESS_LOCK (which only serializes callers inside
one process) and not on the single active ControllerInstance alone. The lease
is taken first and is non-blocking; _PROCESS_LOCK covers only local store
transitions, so a caller stuck in an external lookup or create never delays
another caller's lease check.

The executor also refuses an operation key it cannot re-derive. It freezes one
canonical snapshot of the payload first, and that single snapshot drives the
payload digest, the canonical key, the pending registration, the external
lookup and create(). A key that was built from a different payload or action
(including a different kind) is rejected before the first query or write, and
nested containers are detached from the caller and made deeply immutable - a
read-only MappingProxyType for every mapping and a tuple for every sequence -
so neither item assignment nor a dict/list base-class shortcut can change what
was registered or sent.

resolve() applies the same binding. A caller that only supplies a key could
settle one operation on behalf of another, so resolve() requires the expected
kind and payload, re-derives the canonical key from a frozen snapshot and checks
the supplied action and payload digest against the registered row before it
marks that row unknown or queries the external system. A mismatch raises
OperationConflict with no adapter call and no change to the row.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterator, Mapping, Protocol

from .errors import (
    ControlPlaneError,
    OperationConflict,
    UnknownRecord,
    WritebackFailed,
    WritebackNeedsReconciliation,
    WritebackOutcomeUnknown,
    WritebackTimeout,
)
from .store import ControlStore, canonical_payload, payload_digest

_PROCESS_LOCK = threading.Lock()

# Adapter calls are untrusted I/O, so every Exception is an indeterminate
# answer rather than a fixed family: a 5xx wrapper, a TLS or DNS error, or a
# custom Transient class must not escape as a raw error, because each failure
# may hide an external effect and must be recorded as an indeterminate outcome,
# never as a confirmed absence and never as a recorded failure. Naming the
# surface once keeps that intent explicit at every handler. BaseException is
# deliberately absent, so a process shutdown still propagates and the kernel
# releases the creation lease.
_ADAPTER_FAILURES = (Exception,)

OPERATION_KEY_PREFIX = "wb"
ATTEMPT_SEPARATOR = "#"
ATTEMPT_NONCE_BYTES = 16
LEASE_DIRECTORY_SUFFIX = ".writeback-leases"
LEASE_FILE_SUFFIX = ".lease"
LEASE_OWNER_BYTES = 8


class WritebackAdapter(Protocol):
    """The small external surface the executor needs; adapters supply the rest."""

    def lookup(self, marker: str) -> Mapping[str, Any] | None:
        """Return the external object for this operation key, or None.

        None is an authoritative answer: return it only when the external
        system proves that no object for this key exists now and cannot still
        appear (for example a 404 from a strongly consistent read). A timeout,
        a transport error, a 5xx response, or any answer that cannot rule out
        an in-flight write must be raised instead, so the local row stays
        unknown and resolve() can query again.
        """

    def create(self, marker: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        """Create the external object; any exception means the outcome is unknown."""


@dataclass(frozen=True)
class WritebackResult:
    key: str
    kind: str
    status: str
    result: Mapping[str, Any] | None
    deduplicated: bool


@dataclass
class _CreationLease:
    """The advisory lock that proves no other attempt owns one operation key."""

    descriptor: int
    path: Path
    owner: str

    def release(self) -> None:
        try:
            os.ftruncate(self.descriptor, 0)
            fcntl.flock(self.descriptor, fcntl.LOCK_UN)
        finally:
            os.close(self.descriptor)


def _text(label: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ControlPlaneError(f"{label} must be a non-empty string")
    return value.strip()


def operation_key(scope: str, action: str, payload: Mapping[str, Any]) -> str:
    """Derive a stable key from scope, action and the exact payload.

    Scope and action are length-prefixed, so a value that contains the field
    separator cannot shift the field boundary and collide with another pair
    (for example ("a:b", "c") versus ("a", "b:c")). The trailing digest binds
    the complete payload. WritebackExecutor.run requires action to equal the
    operation kind, and refuses a key it cannot re-derive from that kind and
    payload.
    """
    scope_text = _text("scope", scope)
    action_text = _text("action", action)
    if not isinstance(payload, Mapping):
        raise ControlPlaneError("payload must be a mapping")
    digest = payload_digest(dict(payload))
    return (
        f"{OPERATION_KEY_PREFIX}:{len(scope_text)}:{scope_text}"
        f":{len(action_text)}:{action_text}:{digest}"
    )


def _attempt_kind(kind: str) -> str:
    """Return a kind that is unique to this attempt.

    ControlStore.begin_operation treats (kind, payload_hash) as the uniqueness
    tuple of one operation row: an identical second insert returns the existing
    row instead of raising. Adding an attempt-only suffix makes a concurrent
    creator collide with this attempt, so only the caller whose insert actually
    committed may proceed to adapter.create().
    """
    return f"{kind}{ATTEMPT_SEPARATOR}{secrets.token_hex(ATTEMPT_NONCE_BYTES)}"


def _base_kind(record_kind: str) -> str:
    return record_kind.split(ATTEMPT_SEPARATOR, 1)[0]


def _kind_matches(record_kind: str, kind: str) -> bool:
    return record_kind == kind or record_kind.startswith(kind + ATTEMPT_SEPARATOR)


def _freeze(value: Any) -> Any:
    """Return a deeply immutable representation of a decoded JSON value.

    A mapping becomes a read-only MappingProxyType and a sequence becomes a
    tuple. The snapshot is then not a dict or a list at all, so item
    assignment and the base-class shortcuts that bypass a subclass override
    (dict.__setitem__(payload, ...) or list.append(payload[...], ...)) all
    fail with TypeError instead of mutating it.
    """
    if isinstance(value, Mapping):
        return MappingProxyType({name: _freeze(item) for name, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _document(value: Any) -> Any:
    """Return a detached, JSON-encodable copy of a frozen snapshot.

    The control store encodes JSON with plain containers only, so every digest,
    registration and replay check is computed from this document. It is derived
    from the immutable snapshot on each use and is never stored or exposed, so
    no caller can mutate it to smuggle a change into a digest.
    """
    if isinstance(value, Mapping):
        return {name: _document(item) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_document(item) for item in value]
    return value


def _payload_snapshot(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return one deeply immutable, canonical snapshot of the payload.

    The canonical round-trip first proves that every nested value is exactly
    representable in the control store's JSON encoding, and it detaches the
    snapshot from every container the caller still owns. Freezing each mapping
    into a MappingProxyType and each sequence into a tuple then makes the
    snapshot immutable in a way no dict or list base-class method can bypass,
    so neither the caller nor a racing thread can change a digest, a
    registration or an adapter payload after the snapshot was taken. The store
    serialises _document(snapshot); the snapshot itself is only sent to the
    adapter.
    """
    if not isinstance(payload, Mapping):
        raise ControlPlaneError("payload must be a mapping")
    try:
        encoded = canonical_payload(dict(payload))
    except (TypeError, ValueError) as exc:
        raise ControlPlaneError("payload must be a JSON object") from exc
    return _freeze(json.loads(encoded))


def _read_key_field(key: str, position: int, label: str) -> tuple[str, int]:
    """Read one length-prefixed field of an operation key."""
    separator = key.find(":", position)
    if separator <= position:
        raise ControlPlaneError(f"malformed operation key {key!r}: missing {label}")
    length_text = key[position:separator]
    if not length_text.isdigit() or len(length_text) > 9:
        raise ControlPlaneError(f"malformed operation key {key!r}: bad {label} length")
    start = separator + 1
    end = start + int(length_text)
    if end > len(key):
        raise ControlPlaneError(f"malformed operation key {key!r}: truncated {label}")
    value = key[start:end]
    if not value:
        raise ControlPlaneError(f"malformed operation key {key!r}: empty {label}")
    return value, end


def _parse_operation_key(key: str) -> tuple[str, str, str]:
    """Split an operation key into its scope, action and payload digest."""
    prefix = OPERATION_KEY_PREFIX + ":"
    if not key.startswith(prefix):
        raise ControlPlaneError(f"malformed operation key {key!r}")
    scope, position = _read_key_field(key, len(prefix), "scope")
    if key[position:position + 1] != ":":
        raise ControlPlaneError(f"malformed operation key {key!r}: missing action")
    action, position = _read_key_field(key, position + 1, "action")
    if key[position:position + 1] != ":":
        raise ControlPlaneError(f"malformed operation key {key!r}: missing digest")
    digest = key[position + 1:]
    if len(digest) != 64 or any(name not in "0123456789abcdef" for name in digest):
        raise ControlPlaneError(f"malformed operation key {key!r}: bad digest")
    return scope, action, digest


def _canonical_key(key: str, kind: str, payload: Mapping[str, Any]) -> str:
    """Re-derive the key from this kind and payload, or refuse the claim.

    The action field of a write-back key is the operation kind. The executor
    never trusts a caller-supplied key: it recomputes the canonical key from
    the frozen payload snapshot and rejects any key built from a different
    payload or kind before a row or an external object can be touched.
    """
    scope, action, _digest = _parse_operation_key(key)
    if action != kind:
        raise OperationConflict(f"operation key {key} is bound to {action}, not {kind}")
    canonical = operation_key(scope, kind, _document(payload))
    if canonical != key:
        raise OperationConflict(
            f"operation key {key} does not derive from the supplied payload"
        )
    return canonical


def _require_canonical_key(
    key: str, kind: str, payload: Mapping[str, Any]
) -> str:
    """Like _canonical_key, but every malformed key is an OperationConflict.

    A reconciliation caller can only prove which operation it intends to
    settle by supplying a key that is exactly canonical for its kind and
    payload. A key that is not even parseable (including a non-write-back key)
    is therefore reported as a conflict between the request and the binding,
    not as a separate control-plane error.
    """
    try:
        return _canonical_key(key, kind, payload)
    except OperationConflict:
        raise
    except ControlPlaneError as exc:
        raise OperationConflict(
            f"operation key {key!r} is not a canonical write-back key"
        ) from exc


def _registration_payload(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Return the registration payload whose digest the operation row binds.

    The digest is re-derived from the same immutable snapshot that drives the
    adapter call. The JSON document exists only because the store encodes plain
    containers; it is a fresh copy on every use and never a second source of
    truth.
    """
    return {"payload": _document(snapshot)}


def _require_registered_binding(
    key: str, expected: Mapping[str, Any], record: Any
) -> None:
    """Refuse a key or payload that is not the one the row registered.

    The caller-supplied kind and payload were already proven canonical for the
    key. This second check compares them with the persisted row, which is the
    only authority on which operation the key names: the key's action must be
    the row's base kind and the row's payload digest must re-derive from the
    same registration payload that run() writes. Nothing is mutated here, so a
    refusal leaves the row exactly as it was.
    """
    _scope, action, _digest = _parse_operation_key(key)
    record_kind = _base_kind(record.kind)
    if action != record_kind:
        raise OperationConflict(
            f"operation {key} is registered as {record_kind}, not {action}"
        )
    if record.payload_hash != payload_digest(dict(expected)):
        raise OperationConflict(
            f"operation {key} is registered with a different payload"
        )


def _materialize_result(key: str, found: Any) -> dict[str, Any]:
    """Copy an adapter response into a plain dict before recording success.

    isinstance(found, Mapping) alone proves nothing: a lazy or custom Mapping
    can raise while it is iterated, and by then the store would already hold a
    succeeded reconciliation. The copy validates that the response is
    representable exactly as the store would encode it, and any failure is
    reported as an unknown outcome chained from the original error so the key
    stays reconcilable instead of falsely settled.
    """
    if not isinstance(found, Mapping):
        raise WritebackOutcomeUnknown(
            f"operation {key} lookup returned a malformed response;"
            " its outcome is still unknown and must be reconciled"
        )
    try:
        materialized = dict(found)
        for name in materialized:
            if not isinstance(name, str) or not name.strip():
                raise ValueError("response keys must be non-empty strings")
        canonical_payload(materialized)
    except _ADAPTER_FAILURES as exc:
        raise WritebackOutcomeUnknown(
            f"operation {key} lookup response is not recordable;"
            " its outcome is still unknown and must be reconciled"
        ) from exc
    return materialized


class WritebackExecutor:
    """Run at most one external write per operation key."""

    def __init__(self, store: ControlStore) -> None:
        if not isinstance(store, ControlStore):
            raise ControlPlaneError("store must be a ControlStore")
        self._store = store
        self._lock = threading.Lock()

    def run(
        self,
        key: str,
        *,
        kind: str,
        payload: Mapping[str, Any],
        adapter: WritebackAdapter,
    ) -> WritebackResult:
        """Create the external object once and record its result.

        One deep-frozen payload snapshot is taken at entry. The canonical key
        is re-derived from that snapshot and the given kind, and the same
        snapshot then drives the pending registration, the external lookup and
        create(); the caller's containers are never read again. A key built
        from another payload or action (including another kind) is refused
        before any row exists or any adapter method runs.
        """
        key = _text("operation key", key)
        kind = _text("operation kind", kind)
        if ATTEMPT_SEPARATOR in kind:
            raise ControlPlaneError(
                f"operation kind must not contain {ATTEMPT_SEPARATOR!r}"
            )
        snapshot = _payload_snapshot(payload)
        _require_adapter(adapter)
        key = _canonical_key(key, kind, snapshot)
        expected = _registration_payload(snapshot)
        # The sidecar lease comes first: it is non-blocking, so a second
        # caller fails fast instead of queueing behind an external call. The
        # in-process locks are taken only for the store transitions below and
        # are never held across adapter I/O (see _store_guard).
        with self._lease(key):
            with self._store_guard():
                existing = self._existing(key)
                if existing is not None:
                    return self._replay(key, kind, expected, existing)
            # Holding the creation lease proves that no live attempt owns this
            # key. It does not prove that no external object exists: the local
            # row may have been lost with the store. Query the external system
            # before creating anything (see the module docstring).
            return self._recover_or_create(
                key,
                kind,
                expected,
                snapshot,
                adapter,
            )

    def _recover_or_create(
        self,
        key: str,
        kind: str,
        expected: Mapping[str, Any],
        payload: Mapping[str, Any],
        adapter: WritebackAdapter,
    ) -> WritebackResult:
        """Adopt a pre-existing external object, or create the first one.

        Called only while this process holds the creation lease and no local
        operation row exists. The external lookup is authoritative: an object
        already there means an earlier write happened but was not recorded, so
        this attempt reconstructs the succeeded row instead of creating a
        duplicate. A lookup that fails or answers ambiguously leaves the key
        recordable but unsettled (unknown), never failed and never created:
        only the adapter's explicit object or its authoritative None may
        settle anything.
        """
        try:
            found = adapter.lookup(key)
        except _ADAPTER_FAILURES as exc:
            # Any adapter exception means the question was not answered, so
            # absence is unproven and no create() may follow.
            self._record_unresolved(key, kind, expected)
            raise WritebackOutcomeUnknown(
                f"operation {key} could not be looked up; its external state"
                " is unknown and must be reconciled"
            ) from exc
        if found is not None:
            return self._adopt_existing(key, kind, expected, found)
        return self._create_once(key, kind, expected, payload, adapter)

    def _adopt_existing(
        self,
        key: str,
        kind: str,
        expected: Mapping[str, Any],
        found: Any,
    ) -> WritebackResult:
        """Rebuild the local succeeded record for an object found externally."""
        try:
            stored = _materialize_result(key, found)
        except WritebackOutcomeUnknown:
            self._record_unresolved(key, kind, expected)
            raise
        with self._store_guard():
            replayed = self._claim(key, kind, expected)
        if replayed is not None:
            return replayed
        try:
            with self._store_guard():
                self._store.complete_operation(key, result=stored)
        except (TypeError, ValueError) as exc:
            with self._store_guard():
                self._store.mark_operation_unknown(key)
            raise WritebackOutcomeUnknown(
                f"operation {key} result is not recordable"
            ) from exc
        return WritebackResult(
            key=key,
            kind=kind,
            status="succeeded",
            result=stored,
            deduplicated=True,
        )

    def _create_once(
        self,
        key: str,
        kind: str,
        expected: Mapping[str, Any],
        payload: Mapping[str, Any],
        adapter: WritebackAdapter,
    ) -> WritebackResult:
        """Insert the pending row and create, after absence was confirmed."""
        with self._store_guard():
            replayed = self._claim(key, kind, expected)
        if replayed is not None:
            return replayed
        try:
            created = adapter.create(key, payload)
        except WritebackTimeout as exc:
            with self._store_guard():
                self._store.mark_operation_unknown(key)
            raise WritebackOutcomeUnknown(
                f"operation {key} may or may not have taken effect"
            ) from exc
        # Every adapter failure may hide an external effect: a transport
        # error, a runtime error, a serialisation error, or a caller-defined
        # exception outside the builtin hierarchy. Name the whole surface so
        # none escapes raw and gets mistaken for a retryable failure.
        # BaseException is excluded, so a shutdown still propagates.
        except _ADAPTER_FAILURES as exc:
            with self._store_guard():
                self._store.mark_operation_unknown(key)
            raise WritebackOutcomeUnknown(
                f"operation {key} failed without a recorded outcome"
            ) from exc
        try:
            stored = _materialize_result(key, created)
        except WritebackOutcomeUnknown:
            with self._store_guard():
                self._store.mark_operation_unknown(key)
            raise
        try:
            with self._store_guard():
                self._store.complete_operation(key, result=stored)
        except (TypeError, ValueError) as exc:
            with self._store_guard():
                self._store.mark_operation_unknown(key)
            raise WritebackOutcomeUnknown(
                f"operation {key} result is not recordable"
            ) from exc
        return WritebackResult(
            key=key,
            kind=kind,
            status="succeeded",
            result=stored,
            deduplicated=False,
        )

    def _claim(
        self, key: str, kind: str, expected: Mapping[str, Any]
    ) -> WritebackResult | None:
        """Insert this attempt's pending row, or replay the winner's.

        Returns None only when this attempt's INSERT committed, which is the
        sole state from which create() may be called.
        """
        try:
            # A caller only proceeds to create() after its INSERT committed
            # and while it holds the creation lease.
            self._store.begin_operation(
                key, kind=_attempt_kind(kind), payload=expected
            )
        except OperationConflict as exc:
            record = self._existing(key)
            if record is None:
                raise
            try:
                return self._replay(key, kind, expected, record)
            except WritebackNeedsReconciliation:
                raise WritebackNeedsReconciliation(
                    f"operation {key} was claimed by another attempt"
                    " and must be resolved"
                ) from exc
        return None

    def _record_unresolved(
        self, key: str, kind: str, expected: Mapping[str, Any]
    ) -> None:
        """Record a non-terminal row when the external state is indeterminate.

        The row must not be reported as failed (that invites a blind retry) or
        as succeeded, so it is persisted as unknown and resolve() can settle it
        once the external system answers. A key another attempt already owns is
        left exactly as it is.
        """
        with self._store_guard():
            try:
                self._store.begin_operation(
                    key, kind=_attempt_kind(kind), payload=expected
                )
            except OperationConflict:
                return
            self._store.mark_operation_unknown(key)

    def resolve(
        self,
        key: str,
        *,
        kind: str,
        payload: Mapping[str, Any],
        adapter: WritebackAdapter,
    ) -> WritebackResult:
        """Settle an operation whose outcome was not recorded.

        The caller repeats the expected kind and payload, exactly as run() took
        them. resolve() freezes that payload, re-derives the canonical key from
        it and checks the result against the registered row before changing any
        local state or querying the external system: the key must be canonical,
        its action must equal the row's base kind and the row's payload digest
        must re-derive from the same snapshot. A key supplied for another
        operation raises OperationConflict with no adapter call and the row left
        exactly as it was, so resolution can never settle one operation on
        behalf of another.

        A pending row does not prove that its creator stopped. Resolution takes
        the same per-key creation lease; while a creator still holds it the row
        stays pending and this call reports that reconciliation must be retried
        later. Only the lease holder may treat a pending attempt as abandoned
        and query the external system, so one not-found lookup can never mark a
        live attempt as failed.

        A lookup that raises leaves the row unknown (a pending row is already
        unknown by the time the query runs) and reports WritebackOutcomeUnknown
        chained from the adapter error, exactly like the first lookup in
        _recover_or_create(): a failed query is never a confirmed absence and
        never a recorded failure, so the row can be resolved again. Only
        adapter.lookup() returning None - the adapter's authoritative statement
        that no object exists and none can still appear - settles the operation
        as failed.
        """
        key = _text("operation key", key)
        kind = _text("operation kind", kind)
        if ATTEMPT_SEPARATOR in kind:
            raise ControlPlaneError(
                f"operation kind must not contain {ATTEMPT_SEPARATOR!r}"
            )
        snapshot = _payload_snapshot(payload)
        _require_adapter(adapter)
        # The supplied binding is checked before the lease, the store and the
        # adapter: a caller that cannot re-derive the key has no operation to
        # reconcile, so nothing may be touched on its behalf.
        key = _require_canonical_key(key, kind, snapshot)
        expected = _registration_payload(snapshot)
        # Same order as run(): the non-blocking lease is taken before the
        # in-process locks, and the external lookup runs while only the lease
        # is held. A concurrent run() therefore fails fast rather than
        # deadlocking on the global lock.
        with self._lease(key):
            with self._store_guard():
                record = self._require_resolvable(key)
                _require_registered_binding(key, expected, record)
                if record.status == "pending":
                    # This process holds the lease, so the previous creator
                    # provably exited without recording an outcome.
                    self._store.mark_operation_unknown(key)
            try:
                found = adapter.lookup(key)
            except _ADAPTER_FAILURES as exc:
                # Every adapter exception - timeout, transport, 5xx, or a
                # custom Transient - leaves the question unanswered. The row
                # is already unknown (pending was converted above), so nothing
                # is settled and the caller may resolve it again later.
                raise WritebackOutcomeUnknown(
                    f"operation {key} could not be looked up; its external state"
                    " is unknown and must be reconciled"
                ) from exc
            if found is None:
                # None is the adapter's authoritative absence, not a failed
                # query: only this answer may settle the operation as failed.
                with self._store_guard():
                    self._store.reconcile_operation(key, outcome="failed")
                raise WritebackFailed(f"no external object exists for operation {key}")
            # Materialize the response before committing the succeeded
            # reconciliation, so a lazy or custom Mapping that raises during
            # iteration cannot leave the key permanently recorded as settled.
            stored = _materialize_result(key, found)
            with self._store_guard():
                self._store.reconcile_operation(key, outcome="succeeded")
            return WritebackResult(
                key=key,
                kind=_base_kind(record.kind),
                status="reconciled",
                result=stored,
                deduplicated=True,
            )

    @contextmanager
    def _store_guard(self) -> Iterator[None]:
        """Serialize store transitions without ever covering adapter I/O.

        Acquired only after the per-key lease, so the lock order is always
        lease -> executor lock -> process lock: a caller that is waiting for an
        external response never blocks another thread's lease check.
        """
        with self._lock, _PROCESS_LOCK:
            yield

    @contextmanager
    def _lease(self, key: str) -> Iterator[None]:
        """Hold the per-key creation lease for the duration of the block.

        A held lease means another attempt may still publish the external
        object, so both run() and resolve() refuse to act on an in-flight
        attempt instead of treating it as abandoned.
        """
        lease = self._acquire_lease(key)
        if lease is None:
            raise WritebackNeedsReconciliation(
                f"operation {key} is still owned by another attempt;"
                " retry after it exits"
            )
        try:
            yield
        finally:
            lease.release()

    def _acquire_lease(self, key: str) -> _CreationLease | None:
        """Try to take the per-key creation lease without blocking.

        The lock lives in a sidecar file next to the control database, so the
        liveness signal needs no schema column or migration. The operating
        system releases it when the holding process exits, which is exactly
        the evidence resolve() needs before it may treat a pending attempt as
        abandoned. No expiry timestamp is needed: the kernel drops the lock
        with its holder, so a lease cannot outlive the process that owns it.
        """
        directory = self._store.path.with_name(
            self._store.path.name + LEASE_DIRECTORY_SUFFIX
        )
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
            path = directory / f"{digest}{LEASE_FILE_SUFFIX}"
            descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise ControlPlaneError(
                f"cannot prepare the write-back lease for {key}: {exc}"
            ) from exc
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(descriptor)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return None
            raise ControlPlaneError(
                f"cannot lock the write-back lease for {key}: {exc}"
            ) from exc
        owner = secrets.token_hex(LEASE_OWNER_BYTES)
        lease = _CreationLease(descriptor=descriptor, path=path, owner=owner)
        document = json.dumps(
            {"operation_key": key, "owner": owner, "pid": os.getpid()},
            sort_keys=True,
            separators=(",", ":"),
        )
        try:
            os.ftruncate(descriptor, 0)
            os.write(descriptor, document.encode("utf-8"))
        except OSError as exc:
            lease.release()
            raise ControlPlaneError(
                f"cannot record the write-back lease for {key}: {exc}"
            ) from exc
        return lease

    def _require_resolvable(self, key: str) -> Any:
        try:
            record = self._store.get_operation(key)
        except UnknownRecord as exc:
            raise OperationConflict(f"operation {key} does not exist") from exc
        if record.status not in ("pending", "unknown"):
            raise OperationConflict(
                f"operation {key} is {record.status} and needs no resolution"
            )
        return record

    def _existing(self, key: str) -> Any:
        try:
            return self._store.get_operation(key)
        except UnknownRecord:
            return None

    def _replay(
        self, key: str, kind: str, expected: Mapping[str, Any], record: Any
    ) -> WritebackResult:
        if not _kind_matches(record.kind, kind):
            raise OperationConflict(
                f"operation {key} is {_base_kind(record.kind)}, not {kind}"
            )
        if record.payload_hash != payload_digest(dict(expected)):
            raise OperationConflict(
                f"operation {key} exists with a different kind or payload"
            )
        return self._result_from_record(key, record)

    def _result_from_record(self, key: str, record: Any) -> WritebackResult:
        kind = _base_kind(record.kind)
        if record.status == "succeeded":
            result = json.loads(record.result) if record.result else None
            return WritebackResult(
                key=key,
                kind=kind,
                status="succeeded",
                result=result,
                deduplicated=True,
            )
        if record.status == "reconciled":
            outcome: Any = None
            if record.result:
                parsed = json.loads(record.result)
                if isinstance(parsed, Mapping):
                    outcome = parsed.get("outcome")
            if outcome == "succeeded":
                # The store's reconcile API persists the outcome only; the
                # external object stays queryable through adapter.lookup(key).
                return WritebackResult(
                    key=key,
                    kind=kind,
                    status="reconciled",
                    result=None,
                    deduplicated=True,
                )
            raise WritebackFailed(
                f"operation {key} was reconciled as {outcome or 'unknown'}"
            )
        raise WritebackNeedsReconciliation(
            f"operation {key} is {record.status}; call resolve() before retrying"
        )


def _require_adapter(adapter: WritebackAdapter) -> None:
    for attribute in ("lookup", "create"):
        if not callable(getattr(adapter, attribute, None)):
            raise ControlPlaneError(f"adapter must provide a callable {attribute}()")
