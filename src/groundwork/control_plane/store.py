"""Deterministic local control state store (E1 evidence 2).

The store is a single-writer SQLite database that records Requirement,
DelegationEnvelope, WorkGraph, WorkItem, Claim/lease, budget counters, closure
decisions, operation keys and an append-only event log. It is pure standard
library, performs no network or GitHub writes, and every mutating method runs
in one immediate transaction so a failure leaves no partial state.

Security boundaries enforced here:

* the database path must be absolute and outside the checkout/worktree;
* a frozen delegation envelope is immutable (store check and SQLite trigger);
* only one instance may hold the database lock at a time;
* events and closure events are append-only (SQLite triggers); a durable
  worktree intent is not an event and not a table: it lives in an atomic
  sidecar journal beside the database, so schema v1 is unchanged;
* an unknown outbound result cannot be marked succeeded before reconciliation.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable, Iterator, Mapping

from .errors import (
    BudgetExhausted,
    BudgetLimitMismatch,
    ClaimConflict,
    ClaimExpired,
    ClaimNotFound,
    ClosureDenied,
    ControlPlaneError,
    ControllerInstanceLocked,
    DuplicateRecord,
    EnvelopeCapacityExceeded,
    EnvelopeNotFrozen,
    HandoffConflict,
    ImmutableEnvelope,
    InvalidRunTransition,
    InvalidWorkItemTransition,
    LeaseNotExpired,
    OperationConflict,
    OperationNotReconciled,
    PolicyGateRejected,
    SchemaMigrationError,
    UnknownRecord,
    UnsafeDatabasePath,
    UnsupportedSchemaVersion,
    WorktreeConflict,
    WorktreeDrifted,
    WorktreeFactCommitUncertain,
)
from .policy_gate import BUNDLE_REL as POLICY_BUNDLE_REL
from .policy_gate import L2_PATHS_V1 as POLICY_L2_PATHS
from .policy_gate import LOCK_REL as POLICY_LOCK_REL
from .policy_gate import PolicySnapshot, read_policy_snapshot
from .schema import MIGRATIONS, SCHEMA_VERSION

RISK_LEVELS = ("R0", "R1", "R2", "R3")
REOPEN_POLICIES = ("parent-candidate-rejected", "regression-evidence")

WORK_ITEM_STATES = (
    "PLANNED",
    "READY",
    "CLAIMED",
    "IN_PROGRESS",
    "VALIDATING",
    "CHANGES_REQUESTED",
    "RESOLVED",
    "CLOSED",
)

WORK_ITEM_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "PLANNED": ("READY",),
    "READY": ("PLANNED", "CLAIMED"),
    "CLAIMED": ("IN_PROGRESS", "READY"),
    "IN_PROGRESS": ("VALIDATING", "CHANGES_REQUESTED"),
    "VALIDATING": ("CHANGES_REQUESTED", "RESOLVED"),
    "CHANGES_REQUESTED": ("IN_PROGRESS",),
    # CLOSED is deliberately absent: only the controlled closure transaction
    # may add a closure event and move an item into CLOSED.
    "RESOLVED": ("VALIDATING",),
    "CLOSED": (),
}

CLOSURE_AUTHORITY_AGENT = "agent"
CLOSURE_AUTHORITY_HUMAN = "human"
CLOSURE_AUTHORITIES = (CLOSURE_AUTHORITY_HUMAN, CLOSURE_AUTHORITY_AGENT)
TAKEOVER_STATES = (
    "READY",
    "CLAIMED",
    "IN_PROGRESS",
    "VALIDATING",
    "CHANGES_REQUESTED",
)
CLOSURE_POLICIES = ("agent-implementation",)
PREAUTHORIZED_ISSUE_CLASSES = ("agent-implementation",)
CLOSABLE_STATES = ("VALIDATING", "RESOLVED")
CLAIM_STATES = ("active", "expired", "released")
OPERATION_OUTCOMES = ("succeeded", "failed")
#: The only worktree facts that belong in the append-only event stream.  A
#: successful create or remove writes exactly one of these; the durable intent
#: that precedes the Git change lives in the sidecar journal beside the database, not in `events`.
WORKTREE_EVENT_KINDS = (
    "worktree.created",
    "worktree.head_recorded",
    "worktree.removed",
)
WORKTREE_INTENT_KINDS = ("create", "remove")
#: The one event kind each intent kind may close with.  A staged close must
#: name an event of exactly this kind; anything else is not its fact.
WORKTREE_CLOSING_EVENT_KINDS = {
    "create": "worktree.created",
    "remove": "worktree.removed",
}
#: Suffix of the directory beside the database that holds one JSON file per
#: durable worktree intent.  Keeping it outside SQLite leaves schema v1 and
#: its migration untouched.
WORKTREE_INTENT_JOURNAL_SUFFIX = ".worktree-intents"
_FULL_SHA = re.compile(r"[0-9a-f]{40}")

RUN_STATUSES = (
    "running",
    "succeeded",
    "failed",
    "cancelled",
    "timed_out",
    "crashed",
    "partial",
)
RUN_TERMINAL_STATES = RUN_STATUSES[1:]
RUN_PHASES = ("started", "implementing", "validating", "reviewing", "handing_off")
RUN_PERMISSIONS = (
    "read_files",
    "write_worktree",
    "run_tests",
    "run_git",
    "network",
    "none",
)
RUN_ARTIFACT_KINDS = (
    "diff",
    "test_log",
    "receipt",
    "report",
    "patch",
    "transcript",
    "other",
)
_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_SECRET_PATTERNS = (
    re.compile(r"(?:^|[^A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"xox[bpas]-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

REQUESTER_KINDS = ("controller", "human", "creator")
AUTHORIZED_CLOSURE_REQUESTER_KINDS = ("controller", "human")
# A local close/reopen only writes the local SQLite state and records its own
# local kind.  The github-* kinds belong to the external adapter: they may only
# be consumed here after the adapter recorded the external write as succeeded or
# after an unknown outcome was queried and reconciled to succeeded.
LOCAL_CLOSE_OPERATION_KIND = "closure.local-close"
LOCAL_REOPEN_OPERATION_KIND = "closure.local-reopen"
CLOSURE_OPERATION_KIND = "closure.github-close"
REOPEN_OPERATION_KIND = "closure.github-reopen"
CLOSURE_OPERATION_KINDS = (CLOSURE_OPERATION_KIND, LOCAL_CLOSE_OPERATION_KIND)
REOPEN_OPERATION_KINDS = (REOPEN_OPERATION_KIND, LOCAL_REOPEN_OPERATION_KIND)
# Local kinds are written only by the close/reopen transactions.  The public
# operation API must reject them so a caller cannot pre-build a pending local
# operation and poison every later transaction for that Work Item.
LOCAL_OPERATION_KINDS = (LOCAL_CLOSE_OPERATION_KIND, LOCAL_REOPEN_OPERATION_KIND)
# Audit events that move a WorkItem between states.  A replay must reject its
# operation key when any of these was appended after the event it replays, even
# if the item later returned to the same state.
WORK_ITEM_STATE_EVENT_KINDS = (
    "work_item.transitioned",
    "work_item.claimed",
    "work_item.closed",
    "work_item.reopened",
)
OPERATION_TOKEN_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]*"
# A closure is only meaningful when it names the immutable commit it applies
# to, the parent PR that carried it and the oracle/receipt that verified it.
# These shapes are checked here, on both the public and the store-side entry,
# so a caller cannot substitute a free-form evidence digest alone.
HEAD_SHA_PATTERN = r"[0-9a-f]{40}"
DIGEST_PATTERN = r"[0-9a-f]{64}"
ORACLE_ID_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}"
CLOSURE_EVIDENCE_FIELDS = ("head_sha", "parent_pr", "oracle_id", "receipt_digest")
CLOSURE_EVIDENCE_OPTIONAL_FIELDS = ("review_receipt_digest",)
# Local correlation metadata is nested under one versioned envelope so a raw
# external result_json cannot impersonate a consumed operation with a
# top-level closure_event_id/reopen_event_id.  A marker only counts after its
# event is verified to exist, to belong to the same Work Item and to name this
# operation key in its audit payload.
LOCAL_CONSUMPTION_FIELD = "local_consumption"
LOCAL_CONSUMPTION_VERSION = 1
LOCAL_CONSUMPTION_FIELDS = ("version", "event_id", "event_kind", "operation_key")
CLOSURE_EVENT_KIND = "closure_event"
REOPEN_EVENT_KIND = "reopen_event"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def from_iso(text: str) -> datetime:
    return datetime.fromisoformat(text)


def canonical_payload(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def payload_digest(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_payload(payload).encode("utf-8")).hexdigest()


def require_text(label: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ControlPlaneError(f"{label} must be a non-empty string")
    return value


@dataclass(frozen=True)
class ClosureRequester:
    kind: str
    identifier: str

    def __post_init__(self) -> None:
        if self.kind not in REQUESTER_KINDS:
            raise ControlPlaneError(
                "requester kind must be one of " + ", ".join(REQUESTER_KINDS)
            )
        if not isinstance(self.identifier, str) or not self.identifier.strip():
            raise ControlPlaneError("requester identifier must be a non-empty string")


def closure_operation_prefix(work_item_id: str) -> str:
    require_text("work_item_id", work_item_id)
    return f"closure:{work_item_id}:"


def _require_evidence_shape(label: str, value: Any, pattern: str) -> str:
    # The type check comes before the shape check so a non-string value is a
    # stable ClosureDenied instead of an error from the regular-expression
    # engine or a later operation digest.
    if not isinstance(value, str):
        raise ClosureDenied(
            f"closure evidence {label} must be a string, not"
            f" {type(value).__name__}"
        )
    if re.fullmatch(pattern, value) is None:
        raise ClosureDenied(
            f"closure evidence {label} has an invalid shape; expected {pattern}"
        )
    return value


def _safe_field_repr(field: Any) -> str:
    """Render an untrusted evidence field name without running its own repr."""
    if field is None:
        return "None"
    if type(field) is bool:
        return "True" if field else "False"
    if type(field) is int and field.bit_length() <= 1024:
        return repr(field)
    return f"<{type(field).__name__}>"


def closure_evidence_payload(evidence: Any) -> dict[str, Any]:
    """Validate and normalize the structured evidence a closure must carry.

    The normalized mapping is the one bound into the operation payload digest
    and the work_item.closed audit payload.  Missing, extra or malformed
    fields are a ClosureDenied: the caller cannot fall back to a bare digest.
    """
    if not isinstance(evidence, Mapping):
        raise ClosureDenied(
            "a closure requires structured evidence with head_sha, parent_pr,"
            " oracle_id and receipt_digest"
        )
    # Field names are part of the contract.  A non-string name (int, None, a
    # mixed-type mapping, ...) must be denied before the set arithmetic below:
    # sorted() and ", ".join() would otherwise escape as a TypeError instead
    # of the promised ClosureDenied.
    non_string_fields = [
        field for field in evidence if not isinstance(field, str)
    ]
    if non_string_fields:
        raise ClosureDenied(
            "closure evidence field names must be strings; got "
            + ", ".join(
                sorted(_safe_field_repr(field) for field in non_string_fields)
            )
        )
    unknown = sorted(set(evidence) - set(CLOSURE_EVIDENCE_FIELDS)
                     - set(CLOSURE_EVIDENCE_OPTIONAL_FIELDS))
    if unknown:
        raise ClosureDenied(
            "closure evidence has unsupported fields: " + ", ".join(unknown)
        )
    missing = [name for name in CLOSURE_EVIDENCE_FIELDS if name not in evidence]
    if missing:
        raise ClosureDenied(
            "closure evidence is missing fields: " + ", ".join(missing)
        )
    parent_pr = evidence["parent_pr"]
    if isinstance(parent_pr, bool) or not isinstance(parent_pr, int) or parent_pr < 1:
        raise ClosureDenied("closure evidence parent_pr must be a positive integer")
    normalized: dict[str, Any] = {
        "head_sha": _require_evidence_shape(
            "head_sha", evidence["head_sha"], HEAD_SHA_PATTERN
        ),
        "parent_pr": parent_pr,
        "oracle_id": _require_evidence_shape(
            "oracle_id", evidence["oracle_id"], ORACLE_ID_PATTERN
        ),
        "receipt_digest": _require_evidence_shape(
            "receipt_digest", evidence["receipt_digest"], DIGEST_PATTERN
        ),
    }
    if "review_receipt_digest" in evidence:
        normalized["review_receipt_digest"] = _require_evidence_shape(
            "review_receipt_digest",
            evidence["review_receipt_digest"],
            DIGEST_PATTERN,
        )
    return normalized


def closure_operation_payload(
    work_item_id: str, policy: str, evidence: Any
) -> dict[str, Any]:
    require_text("work_item_id", work_item_id)
    require_text("policy", policy)
    return {
        "work_item_id": work_item_id,
        "policy": policy,
        "evidence": closure_evidence_payload(evidence),
    }


def closure_operation_digest(work_item_id: str, policy: str, evidence: Any) -> str:
    return payload_digest(closure_operation_payload(work_item_id, policy, evidence))


def reopen_operation_prefix(work_item_id: str) -> str:
    require_text("work_item_id", work_item_id)
    return f"reopen:{work_item_id}:"


def reopen_operation_payload(
    work_item_id: str, reason: str, evidence_digest: str
) -> dict[str, str]:
    """Bind a reopen to the Work Item, its policy reason and its evidence.

    The evidence digest is part of the operation identity: an external adapter
    that writes a remote reopen must begin its operation with this exact
    payload, so a caller cannot consume it after swapping the evidence.
    """
    require_text("work_item_id", work_item_id)
    require_text("reason", reason)
    require_text("evidence_digest", evidence_digest)
    return {
        "work_item_id": work_item_id,
        "reason": reason,
        "evidence_digest": evidence_digest,
    }


def reopen_operation_digest(
    work_item_id: str, reason: str, evidence_digest: str
) -> str:
    return payload_digest(
        reopen_operation_payload(work_item_id, reason, evidence_digest)
    )


def _require_public_operation_kind(kind: str) -> str:
    """Reject operation kinds that only the private transactions may write."""
    if kind in LOCAL_OPERATION_KINDS:
        raise OperationConflict(
            f"operation kind {kind} is reserved for the local transaction path"
        )
    return kind


def operation_key_token(prefix: str, key: str) -> str | None:
    """Return the token of an exact prefix-plus-token key, or None.

    A WorkItem id may contain a colon, so a plain startswith scan of
    closure:a: also matches the key of WorkItem a:b.  Requiring the whole
    key to match the current namespace plus one token keeps those namespaces
    apart.
    """
    require_text("prefix", prefix)
    if not isinstance(key, str) or not key.startswith(prefix):
        return None
    token = key[len(prefix):]
    if re.fullmatch(OPERATION_TOKEN_PATTERN, token) is None:
        return None
    return token


def validate_issue_classes(classes: Iterable[str]) -> list[str]:
    if isinstance(classes, (str, bytes)) or not isinstance(classes, Iterable):
        raise ControlPlaneError("allowed_issue_classes must be a sequence of names")
    ordered: list[str] = []
    for item in classes:
        ordered.append(require_text("allowed issue class", item))
    if not ordered:
        raise ControlPlaneError("an envelope must authorize at least one issue class")
    if len(set(ordered)) != len(ordered):
        raise ControlPlaneError("allowed_issue_classes must not repeat")
    return ordered


def validate_closure_policies(
    closure_authority: str, policies: Iterable[str]
) -> list[str]:
    if isinstance(policies, (str, bytes)) or not isinstance(policies, Iterable):
        raise ControlPlaneError("closure_policies must be a sequence of policy names")
    ordered: list[str] = []
    for item in policies:
        policy = require_text("closure policy", item)
        if policy not in CLOSURE_POLICIES:
            raise ControlPlaneError(f"unknown closure policy: {policy}")
        ordered.append(policy)
    if len(set(ordered)) != len(ordered):
        raise ControlPlaneError("closure_policies must not repeat")
    if closure_authority == CLOSURE_AUTHORITY_HUMAN and ordered:
        raise ControlPlaneError(
            "a human-owned envelope cannot pre-authorize an agent closure policy"
        )
    if closure_authority == CLOSURE_AUTHORITY_AGENT and not ordered:
        raise ControlPlaneError(
            "an agent-owned envelope needs a pre-authorized closure policy"
        )
    return ordered


def require_int(label: str, value: Any, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ControlPlaneError(f"{label} must be an integer >= {minimum}")
    return value


def require_sha(label: str, value: Any) -> str:
    if not isinstance(value, str) or not _SHA_PATTERN.fullmatch(value):
        raise ControlPlaneError(
            f"{label} must be a 40-character lowercase hexadecimal commit SHA"
        )
    return value


def require_digest(label: str, value: Any) -> str:
    if not isinstance(value, str) or not _DIGEST_PATTERN.fullmatch(value):
        raise ControlPlaneError(
            f"{label} must be a 64-character lowercase hexadecimal digest"
        )
    return value


def reject_secret_shapes(label: str, value: Any) -> str:
    require_text(label, value)
    for pattern in _SECRET_PATTERNS:
        if pattern.search(value):
            raise ControlPlaneError(f"{label} looks like a secret and is refused")
    return value


def validate_run_permissions(permissions: Iterable[str]) -> list[str]:
    if isinstance(permissions, (str, bytes)) or not isinstance(permissions, Iterable):
        raise ControlPlaneError("allowed_permissions must be a sequence of names")
    ordered: list[str] = []
    for item in permissions:
        name = require_text("allowed permission", item)
        if name not in RUN_PERMISSIONS:
            raise ControlPlaneError(f"unknown run permission: {name}")
        if name in ordered:
            raise ControlPlaneError("allowed_permissions must not repeat")
        ordered.append(name)
    if not ordered:
        raise ControlPlaneError("a run must declare at least one allowed permission")
    if "none" in ordered and len(ordered) > 1:
        raise ControlPlaneError("the none permission cannot be combined with others")
    return ordered


def resolve_database_path(
    database_path: str | os.PathLike[str], checkout_root: str | os.PathLike[str]
) -> Path:
    """Return an absolute database path that is outside the checkout root."""
    root = Path(checkout_root).resolve()
    candidate = Path(database_path)
    if not candidate.is_absolute():
        raise UnsafeDatabasePath("the control database path must be absolute")
    resolved = candidate.resolve()
    if resolved == root or root in resolved.parents:
        raise UnsafeDatabasePath("the control database must live outside the checkout/worktree")
    return resolved


@dataclass(frozen=True)
class ClaimRecord:
    id: str
    work_item_id: str
    run_id: str
    base_sha: str
    branch: str
    worktree: str
    state: str
    lease_expires_at: str


@dataclass(frozen=True)
class WorkItemPolicy:
    work_item_id: str
    issue_class: str
    closure_authority: str
    closure_policy: str | None
    state: str


@dataclass(frozen=True)
class ClosureEvent:
    id: int
    work_item_id: str
    disposition: str
    closure_authority: str
    policy: str
    evidence_digest: str
    created_at: str


@dataclass(frozen=True)
class OperationRecord:
    key: str
    kind: str
    payload_hash: str
    status: str
    result: str | None


@dataclass(frozen=True)
class WorktreeFacts:
    """Recorded worktree facts for one claim; paths and SHAs are exact strings."""

    claim_id: str
    path: str | None
    branch: str | None
    base_sha: str | None
    head_sha: str | None
    removed: bool
    pending_create: bool = False
    pending_remove: bool = False
    #: Content-level digest recorded with the creation or the latest head
    #: advance.  Older events carry none, and a consumer that needs trustworthy
    #: content evidence fails closed on None instead of trusting a stale path.
    evidence_digest: str | None = None


@dataclass(frozen=True)
class RunRecord:
    id: str
    requirement_id: str
    requirement_version: int
    envelope_id: str
    envelope_version: int
    graph_id: str
    graph_version: int
    work_item_id: str
    issue_ref: str | None
    claim_id: str | None
    base_sha: str
    agent_role: str
    engine_name: str
    engine_version: str
    model_identity: str
    role_package_version: str
    toolset_version: str
    prompt_digest: str
    allowed_permissions: tuple[str, ...]
    status: str
    head_sha: str | None
    started_at: str
    finished_at: str | None
    # Schema 3: the L2 policy digest verified immediately before the row was
    # written. Legacy rows keep None because the column arrived later.
    l2_policy_digest: str | None = None


@dataclass(frozen=True)
class RunTransition:
    id: int
    run_id: str
    seq: int
    state: str
    detail: str | None
    at: str


@dataclass(frozen=True)
class RunArtifact:
    id: int
    run_id: str
    label: str
    kind: str
    sha256: str
    created_at: str


@dataclass(frozen=True)
class RunBudget:
    run_id: str
    kind: str
    limit_amount: int
    consumed: int
    captured_at: str


@dataclass(frozen=True)
class RunDetail:
    run: RunRecord
    transitions: tuple[RunTransition, ...]
    artifacts: tuple[RunArtifact, ...]
    budgets: tuple[RunBudget, ...]


class ControllerInstance:
    """Holds the single-instance lock for one control database."""

    def __init__(
        self,
        database_path: str | os.PathLike[str],
        *,
        checkout_root: str | os.PathLike[str],
    ) -> None:
        self.database_path = resolve_database_path(database_path, checkout_root)
        self.lock_path = self.database_path.with_name(self.database_path.name + ".lock")
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> "ControllerInstance":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(descriptor)
            raise ControllerInstanceLocked(
                f"another controller instance holds {self.lock_path}"
            ) from exc
        self._fd = descriptor
        return self

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> "ControllerInstance":
        return self.acquire()

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.release()


class ControlStore:
    """Single-writer control state store; one connection, explicit transactions."""

    def __init__(
        self,
        database_path: str | os.PathLike[str],
        *,
        checkout_root: str | os.PathLike[str],
        migrations: tuple[tuple[int, tuple[str, ...]], ...] = MIGRATIONS,
        timeout_seconds: float = 5.0,
        policy_root: str | os.PathLike[str] | None = None,
    ) -> None:
        self.path = resolve_database_path(database_path, checkout_root)
        self.intents_path = self.path.with_name(
            self.path.name + WORKTREE_INTENT_JOURNAL_SUFFIX
        )
        self.checkout_root = Path(checkout_root).resolve()
        # The L2 policy gate reads checkout_root. policy_root exists for callers
        # whose checkout is a throwaway worktree while the policy tree lives
        # elsewhere; _accepted_policy refuses a detached root whenever the
        # checkout carries its own bundle, so a clean policy tree cannot mask a
        # tampered checkout.
        self.policy_root = (
            self.checkout_root if policy_root is None else Path(policy_root).resolve()
        )
        self._migrations = tuple(migrations)
        self._conn = sqlite3.connect(
            str(self.path), timeout=timeout_seconds, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute(f"PRAGMA busy_timeout = {int(timeout_seconds * 1000)}")
        self._conn.execute("PRAGMA journal_mode = WAL")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "ControlStore":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    # -- schema ---------------------------------------------------------

    def schema_version(self) -> int:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
        ).fetchone()
        if row is None:
            return 0
        row = self._conn.execute("SELECT MAX(version) AS version FROM schema_migrations").fetchone()
        return int(row["version"] or 0)

    def migrate(self) -> int:
        latest = max(version for version, _ in self._migrations)
        self._conn.execute("BEGIN IMMEDIATE")
        committed = False
        try:
            current = self.schema_version()
            if current > latest:
                raise UnsupportedSchemaVersion(
                    f"database schema v{current} is newer than code schema v{latest}"
                )
            for version, statements in sorted(self._migrations):
                if version <= current:
                    continue
                for statement in statements:
                    self._conn.execute(statement)
                self._conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, to_iso(utc_now())),
                )
            self._conn.execute("COMMIT")
            committed = True
        except sqlite3.Error as exc:
            raise SchemaMigrationError(
                f"migration failed and was rolled back: {exc}"
            ) from exc
        finally:
            if not committed:
                self._rollback_quietly()
        return latest

    def _rollback_quietly(self) -> None:
        try:
            self._conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    # -- transaction helpers --------------------------------------------

    @contextmanager
    def _transaction(
        self, *, commit_error: Exception | None = None
    ) -> Iterator[sqlite3.Connection]:
        """Run one immediate transaction.

        A COMMIT failure is different from a failure inside the body: the
        write may have reached the database even though the call raised, so
        callers that must fail closed pass commit_error to distinguish it.
        """
        self._conn.execute("BEGIN IMMEDIATE")
        committed = False
        try:
            yield self._conn
            try:
                self._conn.execute("COMMIT")
            except sqlite3.Error as exc:
                if commit_error is not None:
                    raise commit_error from exc
                raise
            committed = True
        finally:
            if not committed:
                self._rollback_quietly()

    def _append_event(
        self, conn: sqlite3.Connection, kind: str, subject: str, payload: Mapping[str, Any]
    ) -> int:
        cursor = conn.execute(
            "INSERT INTO events (at, kind, subject, payload_json) VALUES (?, ?, ?, ?)",
            (to_iso(utc_now()), kind, subject, canonical_payload(payload)),
        )
        return int(cursor.lastrowid)

    def _row(self, sql: str, params: tuple[Any, ...]) -> sqlite3.Row:
        row = self._conn.execute(sql, params).fetchone()
        if row is None:
            table = sql.split("FROM ")[-1].split(" WHERE")[0].strip()
            raise UnknownRecord(f"no record for {table}")
        return row

    def _claim_from_row(self, row: sqlite3.Row) -> ClaimRecord:
        return ClaimRecord(
            id=row["id"],
            work_item_id=row["work_item_id"],
            run_id=row["run_id"],
            base_sha=row["base_sha"],
            branch=row["branch"],
            worktree=row["worktree"],
            state=row["state"],
            lease_expires_at=row["lease_expires_at"],
        )

    def _operation_from_row(self, row: sqlite3.Row) -> OperationRecord:
        return OperationRecord(
            key=row["key"],
            kind=row["kind"],
            payload_hash=row["payload_hash"],
            status=row["status"],
            result=row["result_json"],
        )

    def _run_from_row(self, row: sqlite3.Row) -> RunRecord:
        return RunRecord(
            id=str(row["id"]),
            requirement_id=str(row["requirement_id"]),
            requirement_version=int(row["requirement_version"]),
            envelope_id=str(row["envelope_id"]),
            envelope_version=int(row["envelope_version"]),
            graph_id=str(row["graph_id"]),
            graph_version=int(row["graph_version"]),
            work_item_id=str(row["work_item_id"]),
            issue_ref=row["issue_ref"],
            claim_id=row["claim_id"],
            base_sha=str(row["base_sha"]),
            agent_role=str(row["agent_role"]),
            engine_name=str(row["engine_name"]),
            engine_version=str(row["engine_version"]),
            model_identity=str(row["model_identity"]),
            role_package_version=str(row["role_package_version"]),
            toolset_version=str(row["toolset_version"]),
            prompt_digest=str(row["prompt_digest"]),
            allowed_permissions=tuple(
                json.loads(str(row["allowed_permissions_json"]))
            ),
            status=str(row["status"]),
            head_sha=row["head_sha"],
            started_at=str(row["started_at"]),
            finished_at=row["finished_at"],
            l2_policy_digest=(
                row["l2_policy_digest"] if "l2_policy_digest" in row.keys() else None
            ),
        )

    def _transition_from_row(self, row: sqlite3.Row) -> RunTransition:
        return RunTransition(
            id=int(row["id"]),
            run_id=str(row["run_id"]),
            seq=int(row["seq"]),
            state=str(row["state"]),
            detail=row["detail"],
            at=str(row["at"]),
        )

    def _artifact_from_row(self, row: sqlite3.Row) -> RunArtifact:
        return RunArtifact(
            id=int(row["id"]),
            run_id=str(row["run_id"]),
            label=str(row["label"]),
            kind=str(row["kind"]),
            sha256=str(row["sha256"]),
            created_at=str(row["created_at"]),
        )

    def _closure_event_from_row(self, row: sqlite3.Row) -> ClosureEvent:
        return ClosureEvent(
            id=int(row["id"]),
            work_item_id=str(row["work_item_id"]),
            disposition=str(row["disposition"]),
            closure_authority=str(row["closure_authority"]),
            policy=str(row["policy"]),
            evidence_digest=str(row["evidence_digest"]),
            created_at=str(row["created_at"]),
        )

    # -- requirements, envelopes, work graph ---------------------------

    def record_requirement(
        self, requirement_id: str, *, title: str, contract_digest: str, version: int = 1
    ) -> None:
        reject_secret_shapes("requirement_id", requirement_id)
        require_text("title", title)
        require_text("contract_digest", contract_digest)
        require_int("version", version, minimum=1)
        with self._transaction() as conn:
            try:
                conn.execute(
                    "INSERT INTO requirements (id, version, title, contract_digest, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (requirement_id, version, title, contract_digest, to_iso(utc_now())),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateRecord(f"requirement {requirement_id} already exists") from exc
            self._append_event(
                conn,
                "requirement.recorded",
                f"requirement:{requirement_id}",
                {"version": version, "contract_digest": contract_digest},
            )

    def register_envelope(
        self,
        envelope_id: str,
        *,
        requirement_id: str,
        version: int = 1,
        risk_ceiling: str,
        max_work_items: int,
        allowed_issue_classes: Sequence[str],
        closure_authority: str,
        closure_policies: Sequence[str] = (),
        budget: Mapping[str, Any] | None = None,
    ) -> None:
        reject_secret_shapes("envelope_id", envelope_id)
        reject_secret_shapes("requirement_id", requirement_id)
        require_int("version", version, minimum=1)
        require_int("max_work_items", max_work_items)
        if risk_ceiling not in RISK_LEVELS:
            raise ControlPlaneError("risk_ceiling must be one of R0, R1, R2, R3")
        classes = validate_issue_classes(allowed_issue_classes)
        if closure_authority not in CLOSURE_AUTHORITIES:
            raise ControlPlaneError("closure_authority must be human or agent")
        policies = validate_closure_policies(closure_authority, closure_policies)
        if budget is not None:
            if not isinstance(budget, Mapping):
                raise ControlPlaneError("budget must map a counter kind to its limit")
            for kind, limit in budget.items():
                reject_secret_shapes("budget kind", kind)
                require_int("budget limit", limit)
        with self._transaction() as conn:
            self._row(
                "SELECT id FROM requirements WHERE id = ?", (requirement_id,)
            )
            try:
                conn.execute(
                    "INSERT INTO envelopes (id, requirement_id, version, risk_ceiling,"
                    " max_work_items, budget_json, allowed_issue_classes_json,"
                    " closure_authority, closure_policies_json, frozen, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                    (
                        envelope_id,
                        requirement_id,
                        version,
                        risk_ceiling,
                        max_work_items,
                        canonical_payload(dict(budget or {})),
                        json.dumps(classes),
                        closure_authority,
                        json.dumps(policies),
                        to_iso(utc_now()),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateRecord(f"envelope {envelope_id} already exists") from exc
            self._append_event(
                conn,
                "envelope.registered",
                f"envelope:{envelope_id}",
                {"requirement_id": requirement_id, "risk_ceiling": risk_ceiling},
            )

    def freeze_envelope(self, envelope_id: str) -> None:
        require_text("envelope_id", envelope_id)
        with self._transaction() as conn:
            row = self._row("SELECT frozen FROM envelopes WHERE id = ?", (envelope_id,))
            if int(row["frozen"]) == 1:
                raise ImmutableEnvelope(f"envelope {envelope_id} is already frozen")
            conn.execute(
                "UPDATE envelopes SET frozen = 1, frozen_at = ? WHERE id = ?",
                (to_iso(utc_now()), envelope_id),
            )
            self._append_event(conn, "envelope.frozen", f"envelope:{envelope_id}", {})

    def update_envelope_risk_ceiling(self, envelope_id: str, *, risk_ceiling: str) -> None:
        require_text("envelope_id", envelope_id)
        if risk_ceiling not in RISK_LEVELS:
            raise ControlPlaneError("risk_ceiling must be one of R0, R1, R2, R3")
        with self._transaction() as conn:
            row = self._row("SELECT frozen FROM envelopes WHERE id = ?", (envelope_id,))
            if int(row["frozen"]) == 1:
                raise ImmutableEnvelope(f"envelope {envelope_id} is frozen")
            try:
                conn.execute(
                    "UPDATE envelopes SET risk_ceiling = ? WHERE id = ?",
                    (risk_ceiling, envelope_id),
                )
            except sqlite3.IntegrityError as exc:
                raise ImmutableEnvelope(f"envelope {envelope_id} is frozen") from exc
            self._append_event(
                conn,
                "envelope.updated",
                f"envelope:{envelope_id}",
                {"risk_ceiling": risk_ceiling},
            )

    def create_work_graph(
        self, graph_id: str, *, requirement_id: str, envelope_id: str, version: int = 1
    ) -> None:
        reject_secret_shapes("graph_id", graph_id)
        reject_secret_shapes("requirement_id", requirement_id)
        reject_secret_shapes("envelope_id", envelope_id)
        require_int("version", version, minimum=1)
        with self._transaction() as conn:
            envelope = self._row(
                "SELECT requirement_id, frozen FROM envelopes WHERE id = ?", (envelope_id,)
            )
            if envelope["requirement_id"] != requirement_id:
                raise ControlPlaneError("the envelope belongs to a different requirement")
            if int(envelope["frozen"]) != 1:
                raise EnvelopeNotFrozen(f"envelope {envelope_id} must be frozen first")
            self._row("SELECT id FROM requirements WHERE id = ?", (requirement_id,))
            try:
                conn.execute(
                    "INSERT INTO work_graphs (id, requirement_id, envelope_id, version, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (graph_id, requirement_id, envelope_id, version, to_iso(utc_now())),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateRecord(f"work graph {graph_id} already exists") from exc
            self._append_event(
                conn,
                "work_graph.created",
                f"work_graph:{graph_id}",
                {"requirement_id": requirement_id, "envelope_id": envelope_id},
            )

    def add_work_item(
        self,
        item_id: str,
        *,
        graph_id: str,
        title: str,
        issue_class: str,
        closure_authority: str | None = None,
        closure_policy: str | None = None,
    ) -> None:
        require_text("item_id", item_id)
        require_text("graph_id", graph_id)
        require_text("title", title)
        require_text("issue_class", issue_class)
        with self._transaction() as conn:
            envelope = self._row(
                "SELECT e.allowed_issue_classes_json, e.closure_authority,"
                " e.closure_policies_json"
                " FROM work_graphs g JOIN envelopes e ON e.id = g.envelope_id"
                " WHERE g.id = ?",
                (graph_id,),
            )
            allowed_classes = json.loads(str(envelope["allowed_issue_classes_json"]))
            if issue_class not in allowed_classes:
                raise ControlPlaneError(
                    f"work item issue class {issue_class} is not authorized by the envelope"
                )
            envelope_authority = str(envelope["closure_authority"])
            authority = envelope_authority if closure_authority is None else closure_authority
            if authority not in CLOSURE_AUTHORITIES:
                raise ControlPlaneError("closure_authority must be human or agent")
            if authority == CLOSURE_AUTHORITY_AGENT:
                if envelope_authority != CLOSURE_AUTHORITY_AGENT:
                    raise ControlPlaneError(
                        "the envelope does not delegate agent closure authority"
                    )
                authorized_policies = json.loads(str(envelope["closure_policies_json"]))
                if closure_policy not in authorized_policies:
                    raise ControlPlaneError(
                        "an agent-owned work item needs a closure policy"
                        " pre-authorized by the envelope"
                    )
            elif closure_policy is not None:
                raise ControlPlaneError(
                    "a human-owned work item cannot carry a closure policy"
                )
            capacity = conn.execute(
                "SELECT e.max_work_items AS max_work_items, COUNT(w.id) AS used"
                " FROM envelopes e"
                " LEFT JOIN work_graphs g ON g.envelope_id = e.id"
                " LEFT JOIN work_items w ON w.graph_id = g.id"
                " WHERE e.id = (SELECT envelope_id FROM work_graphs WHERE id = ?)"
                " GROUP BY e.max_work_items",
                (graph_id,),
            ).fetchone()
            if capacity is not None and int(capacity["used"]) >= int(capacity["max_work_items"]):
                raise EnvelopeCapacityExceeded(
                    f"envelope reached its capacity of {capacity['max_work_items']} work items"
                )
            try:
                conn.execute(
                    "INSERT INTO work_items"
                    " (id, graph_id, title, issue_class, closure_authority, closure_policy,"
                    " state, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, 'PLANNED', ?)",
                    (
                        item_id,
                        graph_id,
                        title,
                        issue_class,
                        authority,
                        closure_policy,
                        to_iso(utc_now()),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateRecord(f"work item {item_id} already exists") from exc
            self._append_event(
                conn,
                "work_item.added",
                f"work_item:{item_id}",
                {"graph_id": graph_id, "state": "PLANNED"},
            )

    def work_item_state(self, item_id: str) -> str:
        row = self._conn.execute("SELECT state FROM work_items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise UnknownRecord(f"work item {item_id} does not exist")
        return str(row["state"])

    def work_item_policy(self, item_id: str) -> WorkItemPolicy:
        row = self._conn.execute(
            "SELECT issue_class, closure_authority, closure_policy, state"
            " FROM work_items WHERE id = ?",
            (item_id,),
        ).fetchone()
        if row is None:
            raise UnknownRecord(f"work item {item_id} does not exist")
        policy = row["closure_policy"]
        return WorkItemPolicy(
            work_item_id=item_id,
            issue_class=str(row["issue_class"]),
            closure_authority=str(row["closure_authority"]),
            closure_policy=None if policy is None else str(policy),
            state=str(row["state"]),
        )

    def transition_work_item(
        self, item_id: str, new_state: str, *, expected_state: str | None = None
    ) -> str:
        require_text("item_id", item_id)
        if new_state not in WORK_ITEM_STATES:
            raise InvalidWorkItemTransition(f"unknown work item state {new_state}")
        if new_state == "CLOSED":
            raise InvalidWorkItemTransition(
                f"work item {item_id} cannot enter CLOSED through the generic"
                " transition; use the controlled closure path so a ClosureEvent"
                " and its evidence are recorded"
            )
        with self._transaction() as conn:
            row = self._row("SELECT state FROM work_items WHERE id = ?", (item_id,))
            current = str(row["state"])
            if expected_state is not None and current != expected_state:
                raise InvalidWorkItemTransition(
                    f"work item {item_id} is {current}, expected {expected_state}"
                )
            if new_state not in WORK_ITEM_TRANSITIONS[current]:
                raise InvalidWorkItemTransition(
                    f"work item {item_id} cannot move from {current} to {new_state}"
                )
            conn.execute(
                "UPDATE work_items SET state = ?, updated_at = ? WHERE id = ?",
                (new_state, to_iso(utc_now()), item_id),
            )
            self._append_event(
                conn,
                "work_item.transitioned",
                f"work_item:{item_id}",
                {"from": current, "to": new_state},
            )
            return new_state

    # -- claims and leases ---------------------------------------------

    def _create_claim(
        self,
        conn: sqlite3.Connection,
        work_item_id: str,
        *,
        run_id: str,
        base_sha: str,
        branch: str,
        worktree: str,
        lease_seconds: int,
        allowed_states: tuple[str, ...],
        preserve_state: bool = False,
        emit_events: bool = True,
    ) -> ClaimRecord:
        item = self._row("SELECT state FROM work_items WHERE id = ?", (work_item_id,))
        state = str(item["state"])
        if state not in allowed_states:
            raise ClaimConflict(f"work item {work_item_id} is {state} and cannot be claimed")
        active = conn.execute(
            "SELECT id FROM claims WHERE work_item_id = ? AND state = 'active'",
            (work_item_id,),
        ).fetchone()
        if active is not None:
            raise ClaimConflict(f"work item {work_item_id} already has an active claim")
        claim_id = uuid.uuid4().hex
        expires = to_iso(utc_now() + timedelta(seconds=lease_seconds))
        conn.execute(
            "INSERT INTO claims (id, work_item_id, run_id, base_sha, branch, worktree,"
            " state, lease_expires_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)",
            (
                claim_id,
                work_item_id,
                run_id,
                base_sha,
                branch,
                worktree,
                expires,
                to_iso(utc_now()),
            ),
        )
        if not preserve_state or state == "READY":
            conn.execute(
                "UPDATE work_items SET state = 'CLAIMED', updated_at = ? WHERE id = ?",
                (to_iso(utc_now()), work_item_id),
            )
        if emit_events:
            self._append_event(
                conn,
                "work_item.claimed",
                f"work_item:{work_item_id}",
                {"claim_id": claim_id, "run_id": run_id, "base_sha": base_sha},
            )
        return ClaimRecord(
            id=claim_id,
            work_item_id=work_item_id,
            run_id=run_id,
            base_sha=base_sha,
            branch=branch,
            worktree=worktree,
            state="active",
            lease_expires_at=expires,
        )

    def claim(
        self,
        work_item_id: str,
        *,
        run_id: str,
        base_sha: str,
        branch: str,
        worktree: str,
        lease_seconds: int,
    ) -> ClaimRecord:
        require_text("run_id", run_id)
        require_text("base_sha", base_sha)
        require_text("branch", branch)
        require_text("worktree", worktree)
        require_int("lease_seconds", lease_seconds)
        with self._transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM claims WHERE work_item_id = ? AND run_id = ?",
                (work_item_id, run_id),
            ).fetchone()
            if existing is not None:
                if existing["state"] != "active":
                    raise ClaimConflict(
                        f"run {run_id} no longer holds an active claim on {work_item_id}"
                    )
                return self._claim_from_row(existing)
            return self._create_claim(
                conn,
                work_item_id,
                run_id=run_id,
                base_sha=base_sha,
                branch=branch,
                worktree=worktree,
                lease_seconds=lease_seconds,
                allowed_states=("READY",),
            )

    def get_claim(self, claim_id: str) -> ClaimRecord:
        row = self._conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
        if row is None:
            raise ClaimNotFound(f"claim {claim_id} does not exist")
        return self._claim_from_row(row)

    def heartbeat(self, claim_id: str, *, lease_seconds: int) -> str:
        require_int("lease_seconds", lease_seconds, minimum=1)
        expires: str | None = None
        with self._transaction() as conn:
            row = self._row("SELECT * FROM claims WHERE id = ?", (claim_id,))
            state = str(row["state"])
            if state != "active":
                raise ClaimExpired(f"claim {claim_id} is {state}; it cannot be extended")
            if utc_now() >= from_iso(str(row["lease_expires_at"])):
                conn.execute("UPDATE claims SET state = 'expired' WHERE id = ?", (claim_id,))
                self._append_event(
                    conn, "claim.expired", f"claim:{claim_id}", {"reason": "heartbeat"}
                )
            else:
                current = from_iso(str(row["lease_expires_at"]))
                proposed = utc_now() + timedelta(seconds=lease_seconds)
                expires = to_iso(max(current, proposed))
                conn.execute(
                    "UPDATE claims SET lease_expires_at = ? WHERE id = ?", (expires, claim_id)
                )
                self._append_event(
                    conn, "claim.heartbeat", f"claim:{claim_id}", {"lease_expires_at": expires}
                )
        if expires is None:
            raise ClaimExpired(f"claim {claim_id} lease expired")
        return expires

    def take_over(
        self,
        claim_id: str,
        *,
        run_id: str,
        base_sha: str,
        branch: str,
        worktree: str,
        lease_seconds: int,
    ) -> ClaimRecord:
        require_text("run_id", run_id)
        require_text("base_sha", base_sha)
        require_text("branch", branch)
        require_text("worktree", worktree)
        require_int("lease_seconds", lease_seconds)
        with self._transaction() as conn:
            row = self._row("SELECT * FROM claims WHERE id = ?", (claim_id,))
            if row["run_id"] == run_id:
                raise ClaimConflict("a takeover needs a different run identity")
            state = str(row["state"])
            if state == "released":
                raise ClaimConflict(f"claim {claim_id} was released, not expired")
            if state == "active":
                if utc_now() < from_iso(str(row["lease_expires_at"])):
                    raise LeaseNotExpired(f"claim {claim_id} lease has not expired")
                conn.execute("UPDATE claims SET state = 'expired' WHERE id = ?", (claim_id,))
            claim = self._create_claim(
                conn,
                str(row["work_item_id"]),
                run_id=run_id,
                base_sha=base_sha,
                branch=branch,
                worktree=worktree,
                lease_seconds=lease_seconds,
                allowed_states=TAKEOVER_STATES,
                preserve_state=True,
                emit_events=False,
            )
            self._append_event(
                conn,
                "claim.taken_over",
                f"claim:{claim.id}",
                {"previous_claim_id": claim_id, "previous_state": state},
            )
            return claim

    # -- budgets --------------------------------------------------------

    def increment_budget(
        self,
        envelope_id: str,
        *,
        run_id: str,
        kind: str,
        amount: int,
    ) -> int:
        require_text("envelope_id", envelope_id)
        require_text("run_id", run_id)
        reject_secret_shapes("kind", kind)
        require_int("amount", amount, minimum=1)
        with self._transaction() as conn:
            envelope = self._row(
                "SELECT frozen, budget_json FROM envelopes WHERE id = ?", (envelope_id,)
            )
            if int(envelope["frozen"]) != 1:
                raise EnvelopeNotFrozen(
                    f"envelope {envelope_id} must be frozen before its budget is spent"
                )
            authorized = json.loads(str(envelope["budget_json"]))
            if kind not in authorized:
                raise BudgetLimitMismatch(
                    f"envelope {envelope_id} authorizes no {kind} budget"
                )
            limit = int(authorized[kind])
            row = conn.execute(
                "SELECT used, limit_amount FROM budgets"
                " WHERE envelope_id = ? AND run_id = ? AND kind = ?",
                (envelope_id, run_id, kind),
            ).fetchone()
            if row is not None and int(row["limit_amount"]) != limit:
                raise BudgetLimitMismatch(
                    f"budget limit for {kind} is {row['limit_amount']}, not {limit}"
                )
            used = int(row["used"]) if row is not None else 0
            updated = used + amount
            if updated > limit:
                raise BudgetExhausted(
                    f"budget for {kind} would reach {updated} above limit {limit}"
                )
            if row is None:
                conn.execute(
                    "INSERT INTO budgets"
                    " (envelope_id, run_id, kind, used, limit_amount, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (envelope_id, run_id, kind, updated, limit, to_iso(utc_now())),
                )
            else:
                conn.execute(
                    "UPDATE budgets SET used = ?, updated_at = ?"
                    " WHERE envelope_id = ? AND run_id = ? AND kind = ?",
                    (updated, to_iso(utc_now()), envelope_id, run_id, kind),
                )
            self._append_event(
                conn,
                "budget.incremented",
                f"budget:{envelope_id}:{run_id}:{kind}",
                {"used": updated, "limit": limit},
            )
            return updated

    def budget_used(self, envelope_id: str, *, run_id: str, kind: str) -> int:
        row = self._conn.execute(
            "SELECT used FROM budgets WHERE envelope_id = ? AND run_id = ? AND kind = ?",
            (envelope_id, run_id, kind),
        ).fetchone()
        return int(row["used"]) if row is not None else 0

    # -- closure policy -------------------------------------------------

    def active_claim(self, work_item_id: str) -> ClaimRecord | None:
        require_text("work_item_id", work_item_id)
        row = self._conn.execute(
            "SELECT * FROM claims WHERE work_item_id = ? AND state = 'active'",
            (work_item_id,),
        ).fetchone()
        return None if row is None else self._claim_from_row(row)

    def release_claim(self, claim_id: str, *, run_id: str, reason: str) -> ClaimRecord:
        """Release an active claim as one auditable transaction.

        Only the current lease owner may release it: the run id must match and
        the lease must still be unexpired.  A repeated release by the same run
        is idempotent and appends no second event, which keeps a
        close-then-release controller retry safe after the close already
        finalized the claim.  An expired lease needs the explicit controller or
        human cleanup path instead.
        """
        require_text("claim_id", claim_id)
        require_text("run_id", run_id)
        require_text("reason", reason)
        with self._transaction() as conn:
            row = self._row("SELECT * FROM claims WHERE id = ?", (claim_id,))
            state = str(row["state"])
            owner = str(row["run_id"])
            if state == "released":
                if owner != run_id:
                    raise ClaimConflict(
                        f"claim {claim_id} was released by run {owner}, not {run_id}"
                    )
                return self._claim_from_row(row)
            if state == "expired":
                raise ClaimExpired(f"claim {claim_id} is expired; it cannot be released")
            if state != "active":
                raise ClaimConflict(f"claim {claim_id} is {state}, not active")
            if owner != run_id:
                raise ClaimConflict(
                    f"claim {claim_id} belongs to run {owner}, not {run_id}"
                )
            # A lapsed lease is no longer a valid ownership token even when the
            # state column still says active: the old run must not be able to
            # release a claim whose lease it let expire.  Timeout is a real
            # ownership loss, not a retry; only the explicit takeover/cleanup
            # paths below may resolve the stale row.
            if utc_now() >= from_iso(str(row["lease_expires_at"])):
                raise ClaimExpired(
                    f"claim {claim_id} lease expired at {row['lease_expires_at']};"
                    " only a controller or human takeover or cleanup may release it"
                )
            conn.execute("UPDATE claims SET state = 'released' WHERE id = ?", (claim_id,))
            self._append_event(
                conn,
                "claim.released",
                f"claim:{claim_id}",
                {"run_id": run_id, "reason": reason},
            )
            return replace(self._claim_from_row(row), state="released")

    def _cleanup_expired_claim(
        self,
        claim_id: str,
        *,
        requester: ClosureRequester,
        reason: str,
    ) -> ClaimRecord:
        """Expire a stale active claim whose lease already lapsed.

        This is the explicit controller/human maintenance path for a claim
        that can no longer be released: its run lost ownership when the lease
        expired, so release_claim denies it.  Cleanup only retires the stale
        row (and appends one claim.expired event); it starts no successor
        claim, so a later run can still take the claim over explicitly.
        Repeated cleanup is idempotent.
        """
        require_text("claim_id", claim_id)
        require_text("reason", reason)
        if not isinstance(requester, ClosureRequester):
            raise ControlPlaneError("claim cleanup needs an explicit requester")
        if requester.kind not in AUTHORIZED_CLOSURE_REQUESTER_KINDS:
            raise ClosureDenied(
                "only a controller or human may clean up an expired claim"
            )
        with self._transaction() as conn:
            row = self._row("SELECT * FROM claims WHERE id = ?", (claim_id,))
            state = str(row["state"])
            if state == "expired":
                return self._claim_from_row(row)
            if state != "active":
                raise ClaimConflict(f"claim {claim_id} is {state}, not active")
            if utc_now() < from_iso(str(row["lease_expires_at"])):
                raise LeaseNotExpired(f"claim {claim_id} lease has not expired")
            conn.execute("UPDATE claims SET state = 'expired' WHERE id = ?", (claim_id,))
            self._append_event(
                conn,
                "claim.expired",
                f"claim:{claim_id}",
                {
                    "reason": reason,
                    "requested_by": requester.identifier,
                    "requester_kind": requester.kind,
                },
            )
            return replace(self._claim_from_row(row), state="expired")

    def _closure_operation_replay(
        self,
        operation_key: str,
        *,
        work_item_id: str,
        expected_digest: str,
    ) -> OperationRecord | None:
        """Return a terminal closure operation only while its replay is current.

        Mirrors the close replay guard: a succeeded/reconciled operation is
        handed back only if the closure it produced is still the latest
        lifecycle event.  After a reopen the old key conflicts instead of
        replaying a superseded success.  A pending or unknown operation returns
        None so the caller keeps the usual closable-state gate and
        begin_operation conflict handling.
        """
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM operations WHERE key = ?", (operation_key,)
            ).fetchone()
            if row is None:
                return None
            record = self._operation_from_row(row)
            if (
                record.kind != CLOSURE_OPERATION_KIND
                or record.payload_hash != expected_digest
            ):
                raise OperationConflict(
                    f"operation {operation_key} exists with a different kind or payload"
                )
            if record.status not in ("succeeded", "reconciled"):
                return None
            event_id = self._local_consumption_event_id(
                conn,
                record,
                work_item_id=work_item_id,
                event_kind=CLOSURE_EVENT_KIND,
            )
            if event_id is not None:
                event_row = conn.execute(
                    "SELECT * FROM closure_events WHERE id = ?", (event_id,)
                ).fetchone()
                if event_row is None:
                    raise OperationConflict(
                        f"operation {operation_key} points at a missing closure event"
                    )
                self._replay_closure_event(
                    conn,
                    event_id,
                    work_item_id=work_item_id,
                    disposition=str(event_row["disposition"]),
                    policy=str(event_row["policy"]),
                    evidence_digest=str(event_row["evidence_digest"]),
                    operation_key=operation_key,
                )
            return record

    def _reconciled_outcome(self, record: OperationRecord) -> str:
        if record.result is None:
            raise ClosureDenied("reconciled operation has no recorded outcome")
        try:
            payload = json.loads(record.result)
        except json.JSONDecodeError as exc:
            raise ClosureDenied("reconciled operation result is not valid JSON") from exc
        outcome = payload.get("outcome")
        if outcome not in OPERATION_OUTCOMES:
            raise ClosureDenied(f"reconciled operation has unknown outcome {outcome!r}")
        return str(outcome)

    def _check_closure_operation(
        self,
        record: OperationRecord,
        *,
        work_item_id: str,
        expected_digest: str,
    ) -> None:
        if record.kind not in CLOSURE_OPERATION_KINDS:
            raise OperationConflict(
                f"operation {record.key} is {record.kind}, not a closure operation"
            )
        prefix = closure_operation_prefix(work_item_id)
        if operation_key_token(prefix, record.key) is None:
            raise OperationConflict(
                f"operation {record.key} does not belong to work item {work_item_id}"
            )
        if record.payload_hash != expected_digest:
            raise OperationConflict(
                f"operation {record.key} payload is not bound to work item"
                f" {work_item_id} and its registered policy"
            )
        if record.status == "unknown":
            raise OperationNotReconciled(
                f"operation {record.key} has an unknown outcome and must be reconciled"
            )
        if record.status == "pending":
            raise OperationConflict(f"operation {record.key} is still pending")
        if record.status == "reconciled" and self._reconciled_outcome(record) != "succeeded":
            raise ClosureDenied(
                f"operation {record.key} reconciled without a successful closure"
            )

    def _consumed_operation_result(
        self,
        record: OperationRecord | None,
        local_result: Mapping[str, Any],
        *,
        external_kind: str,
    ) -> str:
        """Keep an external adapter's recorded response when consuming its operation.

        A github-* operation may carry the remote evidence the adapter observed
        (issue number, queried state, response digest).  The local transition
        adds its own correlation fields but must not overwrite that evidence,
        so the original result is nested under external_result.
        """
        payload: dict[str, Any] = dict(local_result)
        if (
            record is not None
            and record.kind == external_kind
            and record.result is not None
        ):
            try:
                external = json.loads(record.result)
            except json.JSONDecodeError as exc:
                raise ClosureDenied(
                    f"operation {record.key} recorded an unreadable external result"
                ) from exc
            if not isinstance(external, dict):
                raise ClosureDenied(
                    f"operation {record.key} recorded a non-object external result"
                )
            payload["external_result"] = external
        return canonical_payload(payload)

    def _latest_lifecycle_event(
        self, conn: sqlite3.Connection, work_item_id: str
    ) -> dict[str, Any] | None:
        """Return the newest close/reopen audit event for a work item."""
        row = conn.execute(
            "SELECT id, kind, payload_json FROM events WHERE subject = ?"
            " AND kind IN ('work_item.closed', 'work_item.reopened')"
            " ORDER BY id DESC LIMIT 1",
            (f"work_item:{work_item_id}",),
        ).fetchone()
        if row is None:
            return None
        return {
            "id": int(row["id"]),
            "kind": str(row["kind"]),
            "payload": json.loads(row["payload_json"]),
        }

    def _replay_closure_event(
        self,
        conn: sqlite3.Connection,
        event_id: int,
        *,
        work_item_id: str,
        disposition: str,
        policy: str,
        evidence_digest: str,
        operation_key: str,
    ) -> ClosureEvent:
        """Replay a close only while it still describes the current state.

        A later reverse lifecycle event (or any other transition) makes the
        old operation key stale, so it must not report success.
        """
        row = conn.execute(
            "SELECT * FROM closure_events WHERE id = ?", (event_id,)
        ).fetchone()
        if row is None:
            raise OperationConflict(
                f"operation {operation_key} points at a missing closure event"
            )
        event = self._closure_event_from_row(row)
        if (
            event.work_item_id != work_item_id
            or event.disposition != disposition
            or event.policy != policy
            or event.evidence_digest != evidence_digest
        ):
            raise OperationConflict(
                f"operation {operation_key} was already used for a different closure"
            )
        current = conn.execute(
            "SELECT state FROM work_items WHERE id = ?", (work_item_id,)
        ).fetchone()
        if current is None or str(current["state"]) != "CLOSED":
            raise OperationConflict(
                f"operation {operation_key} is stale; work item {work_item_id}"
                " changed state after that closure"
            )
        latest = conn.execute(
            "SELECT MAX(id) AS id FROM closure_events WHERE work_item_id = ?",
            (work_item_id,),
        ).fetchone()
        if latest is None or latest["id"] is None or int(latest["id"]) != event.id:
            raise OperationConflict(
                f"operation {operation_key} no longer proves the latest closure"
            )
        lifecycle = self._latest_lifecycle_event(conn, work_item_id)
        if (
            lifecycle is None
            or lifecycle["kind"] != "work_item.closed"
            or lifecycle["payload"].get("closure_event_id") != event.id
            or lifecycle["payload"].get("operation_key") != operation_key
        ):
            raise OperationConflict(
                f"operation {operation_key} was superseded by a later lifecycle"
                " event or names another operation key"
            )
        return event

    def _close_preauthorized_work_item(
        self,
        work_item_id: str,
        *,
        disposition: str,
        policy: str,
        evidence_digest: str,
        requester: ClosureRequester,
        evidence: Mapping[str, Any] | None = None,
        operation_key: str | None = None,
        claim_id: str | None = None,
    ) -> ClosureEvent:
        """Internal write boundary: authorize, reconcile and close atomically.

        Public callers use closures.close_preauthorized; keeping this entry
        private prevents a caller from bypassing the requester, operation and
        claim checks by calling the store directly.  The close and its stable
        operation key are recorded in the same transaction; retrying the same
        key returns the original ClosureEvent and appends nothing.
        """
        require_text("work_item_id", work_item_id)
        if not isinstance(requester, ClosureRequester):
            raise ControlPlaneError(
                "a closure needs an explicit controller or human requester"
            )
        if requester.kind not in AUTHORIZED_CLOSURE_REQUESTER_KINDS:
            raise ClosureDenied(
                "the creator identity alone cannot close or reopen a work item"
            )
        require_text("disposition", disposition)
        require_text("policy", policy)
        if not isinstance(evidence_digest, str) or not evidence_digest.strip():
            raise ClosureDenied("closure requires a non-empty evidence digest")
        evidence_payload = closure_evidence_payload(evidence)
        if disposition != "completed":
            raise ClosureDenied(f"disposition {disposition} is not a completion")
        if not isinstance(operation_key, str) or not operation_key.strip():
            raise ClosureDenied("a closure requires a stable operation key")
        prefix = closure_operation_prefix(work_item_id)
        expected_digest = closure_operation_digest(
            work_item_id, policy, evidence_payload
        )
        if operation_key_token(prefix, operation_key) is None:
            raise OperationConflict(f"operation key must be {prefix}<token>")
        if claim_id is not None:
            require_text("claim_id", claim_id)
        with self._transaction() as conn:
            row = self._row(
                "SELECT state, issue_class, closure_authority, closure_policy"
                " FROM work_items WHERE id = ?",
                (work_item_id,),
            )
            state = str(row["state"])
            issue_class = str(row["issue_class"])
            closure_authority = str(row["closure_authority"])
            registered_policy = row["closure_policy"]
            if closure_authority != CLOSURE_AUTHORITY_AGENT:
                raise ClosureDenied(
                    f"work item {work_item_id} is owned by {closure_authority}"
                    " and cannot be closed by an agent"
                )
            if registered_policy is None or str(registered_policy) not in CLOSURE_POLICIES:
                raise ClosureDenied(
                    f"work item {work_item_id} has no pre-authorized closure policy"
                )
            if issue_class not in PREAUTHORIZED_ISSUE_CLASSES:
                raise ClosureDenied(
                    f"issue class {issue_class} is not pre-authorized for automatic closure"
                )
            if policy != str(registered_policy):
                raise ClosureDenied(
                    f"closure policy {policy} does not match the registered policy"
                )
            requested_row = conn.execute(
                "SELECT * FROM operations WHERE key = ?", (operation_key,)
            ).fetchone()
            requested = (
                None if requested_row is None else self._operation_from_row(requested_row)
            )
            if requested is not None:
                self._check_closure_operation(
                    requested,
                    work_item_id=work_item_id,
                    expected_digest=expected_digest,
                )
                if requested.status in ("reconciled", "succeeded"):
                    replay_event_id = self._local_consumption_event_id(
                        conn,
                        requested,
                        work_item_id=work_item_id,
                        event_kind=CLOSURE_EVENT_KIND,
                    )
                    if replay_event_id is not None:
                        return self._replay_closure_event(
                            conn,
                            replay_event_id,
                            work_item_id=work_item_id,
                            disposition=disposition,
                            policy=policy,
                            evidence_digest=evidence_digest,
                            operation_key=operation_key,
                        )
                    if requested.kind == LOCAL_CLOSE_OPERATION_KIND:
                        raise OperationConflict(
                            f"local operation {operation_key} has no recorded"
                            " closure event and cannot be replayed"
                        )
                    # A github-* operation that the adapter completed (succeeded)
                    # or an unknown one queried and reconciled to succeeded may
                    # now be consumed by this local transition.  The local method
                    # never invents an external success.

            # The closure event records evidence_digest, while the operation
            # payload digest binds the normalized evidence (including
            # receipt_digest).  Require them to name the same receipt before
            # any write, so a successful external operation for receipt A
            # cannot be consumed by a closure that records digest B.
            if evidence_digest != evidence_payload["receipt_digest"]:
                raise ClosureDenied(
                    "closure evidence_digest must equal evidence.receipt_digest"
                    " so the closure event and its operation payload bind the"
                    " same receipt"
                )

            if state not in CLOSABLE_STATES:
                raise ClosureDenied(
                    f"work item {work_item_id} is {state} and cannot be closed"
                )
            operation_rows = conn.execute(
                "SELECT * FROM operations WHERE substr(key, 1, ?) = ? ORDER BY key",
                (len(prefix), prefix),
            ).fetchall()
            for operation_row in operation_rows:
                record = self._operation_from_row(operation_row)
                if record.key == operation_key:
                    continue
                if record.kind not in CLOSURE_OPERATION_KINDS:
                    continue
                if operation_key_token(prefix, record.key) is None:
                    continue
                # Classify by terminal and consumption state before comparing
                # payloads.  A closure that an operation already consumed is
                # history, and a reconciled failure is a closed dead end; a
                # re-close after reopen legitimately carries a new head SHA and
                # receipt, so those records must not veto it on payload alone.
                if record.status == "unknown":
                    raise OperationNotReconciled(
                        f"operation {record.key} has an unknown outcome and must be reconciled"
                    )
                if record.status == "pending":
                    raise OperationConflict(f"operation {record.key} is still pending")
                if (
                    record.status == "reconciled"
                    and self._reconciled_outcome(record) == "failed"
                ):
                    # A terminal failed attempt is history; it must not block
                    # an independent operation that succeeded.
                    continue
                if record.status in ("reconciled", "succeeded"):
                    if (
                        self._local_consumption_event_id(
                            conn,
                            record,
                            event_kind=CLOSURE_EVENT_KIND,
                        )
                        is not None
                    ):
                        # The closure event this operation proved already exists,
                        # so the operation was consumed; it cannot claim the new
                        # closure and its older evidence must not block it.
                        continue
                    if record.payload_hash != expected_digest:
                        raise OperationConflict(
                            f"operation {record.key} payload is not bound to work item"
                            f" {work_item_id} and its registered policy"
                        )
                    raise OperationConflict(
                        f"operation {record.key} already recorded a successful"
                        f" external closure for work item {work_item_id}; reuse"
                        " that operation key instead of a new one"
                    )
            active = conn.execute(
                "SELECT * FROM claims WHERE work_item_id = ? AND state = 'active'",
                (work_item_id,),
            ).fetchone()
            if active is not None:
                if utc_now() >= from_iso(str(active["lease_expires_at"])):
                    raise ClaimConflict(
                        f"claim {active['id']} on work item {work_item_id} has an"
                        " expired lease and cannot close it"
                    )
                if claim_id is None:
                    raise ClaimConflict(
                        f"work item {work_item_id} still has an active claim"
                        f" {active['id']}; finish or release it before closing"
                    )
                if claim_id != str(active["id"]):
                    raise ClaimConflict(
                        f"claim {claim_id} is not the active claim on {work_item_id}"
                    )
                conn.execute(
                    "UPDATE claims SET state = 'released' WHERE id = ?", (claim_id,)
                )
                self._append_event(
                    conn,
                    "claim.released",
                    f"claim:{claim_id}",
                    {"run_id": str(active["run_id"]), "reason": "work-item-closed"},
                )
            elif claim_id is not None:
                claim_row = conn.execute(
                    "SELECT * FROM claims WHERE id = ?", (claim_id,)
                ).fetchone()
                if claim_row is None:
                    raise ClaimNotFound(f"claim {claim_id} does not exist")
                if str(claim_row["work_item_id"]) != work_item_id:
                    raise ClaimConflict(
                        f"claim {claim_id} does not belong to work item {work_item_id}"
                    )
            now = to_iso(utc_now())
            if requested is None:
                conn.execute(
                    "INSERT INTO operations (key, kind, payload_hash, status,"
                    " result_json, created_at, updated_at)"
                    " VALUES (?, ?, ?, 'pending', NULL, ?, ?)",
                    (
                        operation_key,
                        LOCAL_CLOSE_OPERATION_KIND,
                        expected_digest,
                        now,
                        now,
                    ),
                )
                self._append_event(
                    conn,
                    "operation.started",
                    f"operation:{operation_key}",
                    {"kind": LOCAL_CLOSE_OPERATION_KIND},
                )
            cursor = conn.execute(
                "INSERT INTO closure_events (work_item_id, disposition, closure_authority,"
                " policy, evidence_digest, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    work_item_id,
                    disposition,
                    closure_authority,
                    policy,
                    evidence_digest,
                    now,
                ),
            )
            conn.execute(
                "UPDATE work_items SET state = 'CLOSED', disposition = ?, updated_at = ?"
                " WHERE id = ?",
                (disposition, now, work_item_id),
            )
            event = ClosureEvent(
                id=int(cursor.lastrowid),
                work_item_id=work_item_id,
                disposition=disposition,
                closure_authority=closure_authority,
                policy=policy,
                evidence_digest=evidence_digest,
                created_at=now,
            )
            conn.execute(
                "UPDATE operations SET status = 'succeeded', result_json = ?,"
                " updated_at = ? WHERE key = ?",
                (
                    self._consumed_operation_result(
                        requested,
                        {
                            "outcome": "succeeded",
                            "work_item_id": work_item_id,
                            "policy": policy,
                            "local_consumption": {
                                "version": LOCAL_CONSUMPTION_VERSION,
                                "event_id": event.id,
                                "event_kind": CLOSURE_EVENT_KIND,
                                "operation_key": operation_key,
                            },
                        },
                        external_kind=CLOSURE_OPERATION_KIND,
                    ),
                    now,
                    operation_key,
                ),
            )
            self._append_event(
                conn,
                "operation.closed",
                f"operation:{operation_key}",
                {"closure_event_id": event.id, "work_item_id": work_item_id},
            )
            self._append_event(
                conn,
                "work_item.closed",
                f"work_item:{work_item_id}",
                {
                    "closure_event_id": event.id,
                    "policy": policy,
                    "operation_key": operation_key,
                    "requested_by": requester.identifier,
                    "requester_kind": requester.kind,
                    "evidence": evidence_payload,
                },
            )
            return event

    def _local_consumption_event_id(
        self,
        conn: sqlite3.Connection,
        record: OperationRecord,
        *,
        event_kind: str,
        work_item_id: str | None = None,
    ) -> int | None:
        """Return the verified local event that consumed an operation, if any.

        Only the versioned ``local_consumption`` envelope written by this
        store's close/reopen transaction counts.  Ids an external adapter puts
        at the top level of its raw result (for example a closure_event_id
        copied from a remote response) are unverified and never mark an
        operation consumed.
        """
        if record.result is None:
            return None
        try:
            payload = json.loads(record.result)
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict):
            return None
        marker = payload.get(LOCAL_CONSUMPTION_FIELD)
        if not isinstance(marker, dict) or set(marker) != set(LOCAL_CONSUMPTION_FIELDS):
            return None
        version = marker.get("version")
        if (
            isinstance(version, bool)
            or not isinstance(version, int)
            or version != LOCAL_CONSUMPTION_VERSION
        ):
            return None
        if marker.get("event_kind") != event_kind:
            return None
        if marker.get("operation_key") != record.key:
            return None
        event_id = marker.get("event_id")
        if isinstance(event_id, bool) or not isinstance(event_id, int) or event_id < 1:
            return None
        if not self._local_consumption_event_exists(
            conn,
            event_id,
            event_kind=event_kind,
            operation_key=record.key,
            expected_work_item_id=work_item_id,
        ):
            return None
        return event_id

    def _local_consumption_event_exists(
        self,
        conn: sqlite3.Connection,
        event_id: int,
        *,
        event_kind: str,
        operation_key: str,
        expected_work_item_id: str | None,
    ) -> bool:
        """Verify a marker names a real event of this Work Item and operation."""
        if event_kind == CLOSURE_EVENT_KIND:
            closure_row = conn.execute(
                "SELECT work_item_id FROM closure_events WHERE id = ?", (event_id,)
            ).fetchone()
            if closure_row is None:
                return False
            event_work_item_id = str(closure_row["work_item_id"])
            if (
                expected_work_item_id is not None
                and event_work_item_id != expected_work_item_id
            ):
                return False
            audit_rows = conn.execute(
                "SELECT payload_json FROM events WHERE subject = ?"
                " AND kind = 'work_item.closed' ORDER BY id",
                (f"work_item:{event_work_item_id}",),
            ).fetchall()
            for audit_row in audit_rows:
                try:
                    audit_payload = json.loads(audit_row["payload_json"])
                except json.JSONDecodeError:
                    continue
                if not isinstance(audit_payload, dict):
                    continue
                if (
                    audit_payload.get("closure_event_id") == event_id
                    and audit_payload.get("operation_key") == operation_key
                ):
                    return True
            return False
        if event_kind == REOPEN_EVENT_KIND:
            event_row = conn.execute(
                "SELECT kind, subject, payload_json FROM events WHERE id = ?",
                (event_id,),
            ).fetchone()
            if event_row is None:
                return False
            subject = str(event_row["subject"])
            if (
                str(event_row["kind"]) != "work_item.reopened"
                or not subject.startswith("work_item:")
                or subject == "work_item:"
            ):
                return False
            if (
                expected_work_item_id is not None
                and subject != f"work_item:{expected_work_item_id}"
            ):
                return False
            try:
                reopen_payload = json.loads(event_row["payload_json"])
            except json.JSONDecodeError:
                return False
            return (
                isinstance(reopen_payload, dict)
                and reopen_payload.get("operation_key") == operation_key
            )
        return False

    def _replay_reopen_event(
        self,
        conn: sqlite3.Connection,
        event_id: int,
        *,
        item_id: str,
        reason: str,
        evidence_digest: str,
        operation_key: str,
    ) -> None:
        event_row = conn.execute(
            "SELECT * FROM events WHERE id = ?", (event_id,)
        ).fetchone()
        if event_row is None:
            raise OperationConflict(
                f"operation {operation_key} points at a missing reopen event"
            )
        payload = json.loads(event_row["payload_json"])
        if (
            str(event_row["kind"]) != "work_item.reopened"
            or str(event_row["subject"]) != f"work_item:{item_id}"
            or payload.get("operation_key") != operation_key
            or payload.get("reason") != reason
            or payload.get("evidence_digest") != evidence_digest
        ):
            raise OperationConflict(
                f"operation {operation_key} was already used for a different reopen"
            )
        current = conn.execute(
            "SELECT state FROM work_items WHERE id = ?", (item_id,)
        ).fetchone()
        if current is None or str(current["state"]) != "READY":
            raise OperationConflict(
                f"operation {operation_key} is stale; work item {item_id}"
                " changed state after that reopen"
            )
        lifecycle = self._latest_lifecycle_event(conn, item_id)
        if (
            lifecycle is None
            or lifecycle["kind"] != "work_item.reopened"
            or lifecycle["id"] != event_id
        ):
            raise OperationConflict(
                f"operation {operation_key} was superseded by a later lifecycle event"
            )
        placeholders = ", ".join("?" for _ in WORK_ITEM_STATE_EVENT_KINDS)
        later_state_event = conn.execute(
            "SELECT id, kind FROM events WHERE subject = ? AND id > ?"
            f" AND kind IN ({placeholders}) ORDER BY id LIMIT 1",
            (f"work_item:{item_id}", event_id, *WORK_ITEM_STATE_EVENT_KINDS),
        ).fetchone()
        if later_state_event is not None:
            raise OperationConflict(
                f"operation {operation_key} is stale; work item {item_id}"
                f" changed state after that reopen ({later_state_event['kind']}"
                f" #{later_state_event['id']})"
            )

    def _reopen_closed_work_item(
        self,
        item_id: str,
        *,
        reason: str,
        evidence_digest: str,
        requester: ClosureRequester,
        operation_key: str | None = None,
    ) -> str:
        """Internal write boundary for an append-only reopen.

        The public wrapper passes a validated ClosureRequester and a stable
        operation key.  The key, the ReopenEvent and the operation result are
        recorded atomically; retrying the same key returns READY and appends
        nothing.
        """
        require_text("item_id", item_id)
        if not isinstance(requester, ClosureRequester):
            raise ControlPlaneError(
                "a reopen needs an explicit controller or human requester"
            )
        if requester.kind not in AUTHORIZED_CLOSURE_REQUESTER_KINDS:
            raise ClosureDenied(
                "the creator identity alone cannot close or reopen a work item"
            )
        require_text("reason", reason)
        require_text("evidence_digest", evidence_digest)
        if reason not in REOPEN_POLICIES:
            raise ClosureDenied(f"unknown reopen policy: {reason}")
        if not isinstance(operation_key, str) or not operation_key.strip():
            raise ClosureDenied("a reopen requires a stable operation key")
        prefix = reopen_operation_prefix(item_id)
        if operation_key_token(prefix, operation_key) is None:
            raise OperationConflict(f"operation key must be {prefix}<token>")
        expected_digest = reopen_operation_digest(item_id, reason, evidence_digest)
        with self._transaction() as conn:
            row = self._row("SELECT state FROM work_items WHERE id = ?", (item_id,))
            state = str(row["state"])
            requested_row = conn.execute(
                "SELECT * FROM operations WHERE key = ?", (operation_key,)
            ).fetchone()
            requested = (
                None if requested_row is None else self._operation_from_row(requested_row)
            )
            if requested is not None:
                if requested.kind not in REOPEN_OPERATION_KINDS:
                    raise OperationConflict(
                        f"operation {operation_key} is {requested.kind}, not a reopen operation"
                    )
                if requested.payload_hash != expected_digest:
                    raise OperationConflict(
                        f"operation {operation_key} payload is not bound to work item"
                        f" {item_id} and its reopen reason"
                    )
                if requested.status == "unknown":
                    raise OperationNotReconciled(
                        f"operation {operation_key} has an unknown outcome and must be reconciled"
                    )
                if requested.status == "pending":
                    raise OperationConflict(
                        f"operation {operation_key} is still pending"
                    )
                if (
                    requested.status == "reconciled"
                    and self._reconciled_outcome(requested) != "succeeded"
                ):
                    raise ClosureDenied(
                        f"operation {operation_key} reconciled without a successful reopen"
                    )
                if requested.status in ("reconciled", "succeeded"):
                    replay_event_id = self._local_consumption_event_id(
                        conn,
                        requested,
                        work_item_id=item_id,
                        event_kind=REOPEN_EVENT_KIND,
                    )
                    if replay_event_id is not None:
                        self._replay_reopen_event(
                            conn,
                            replay_event_id,
                            item_id=item_id,
                            reason=reason,
                            evidence_digest=evidence_digest,
                            operation_key=operation_key,
                        )
                        return "READY"
                    if requested.kind == LOCAL_REOPEN_OPERATION_KIND:
                        raise OperationConflict(
                            f"local operation {operation_key} has no recorded"
                            " reopen event and cannot be replayed"
                        )
            if state != "CLOSED":
                raise InvalidWorkItemTransition(
                    f"work item {item_id} is {state} and cannot be reopened"
                )
            # Scan the whole reopen namespace, not only the caller's key: an
            # external reopen recorded under another key may already have
            # written (or may still be writing) the remote issue, so a local
            # reopen under a fresh key would duplicate it.
            reopen_rows = conn.execute(
                "SELECT * FROM operations WHERE substr(key, 1, ?) = ? ORDER BY key",
                (len(prefix), prefix),
            ).fetchall()
            for reopen_row in reopen_rows:
                record = self._operation_from_row(reopen_row)
                if record.key == operation_key:
                    continue
                if record.kind not in REOPEN_OPERATION_KINDS:
                    continue
                if operation_key_token(prefix, record.key) is None:
                    continue
                if record.status == "unknown":
                    raise OperationNotReconciled(
                        f"operation {record.key} has an unknown outcome and must be reconciled"
                    )
                if record.status == "pending":
                    raise OperationConflict(f"operation {record.key} is still pending")
                if (
                    record.status == "reconciled"
                    and self._reconciled_outcome(record) == "failed"
                ):
                    # A terminal failed attempt never reopened anything.
                    continue
                if record.status in ("reconciled", "succeeded"):
                    if (
                        self._local_consumption_event_id(
                            conn,
                            record,
                            event_kind=REOPEN_EVENT_KIND,
                        )
                        is not None
                    ):
                        # This operation already produced its ReopenEvent, so it
                        # is consumed and cannot own the new reopen.
                        continue
                    if record.payload_hash != expected_digest:
                        raise OperationConflict(
                            f"operation {record.key} payload is not bound to work item"
                            f" {item_id} and its reopen reason"
                        )
                    raise OperationConflict(
                        f"operation {record.key} already recorded a successful"
                        f" external reopen for work item {item_id}; reuse that"
                        " operation key instead of a new one"
                    )
            active = conn.execute(
                "SELECT id FROM claims WHERE work_item_id = ? AND state = 'active'",
                (item_id,),
            ).fetchone()
            if active is not None:
                raise InvalidWorkItemTransition(
                    f"work item {item_id} still has an active claim"
                    f" {active['id']}; release it before reopening"
                )
            latest = conn.execute(
                "SELECT id FROM closure_events WHERE work_item_id = ?"
                " ORDER BY id DESC LIMIT 1",
                (item_id,),
            ).fetchone()
            if latest is None:
                raise ClosureDenied(f"work item {item_id} has no closure event to reopen")
            closure_event_id = int(latest["id"])
            lifecycle = self._latest_lifecycle_event(conn, item_id)
            if (
                lifecycle is None
                or lifecycle["kind"] != "work_item.closed"
                or lifecycle["payload"].get("closure_event_id") != closure_event_id
            ):
                # A CLOSED row that a raw UPDATE or the generic transition
                # produced has no matching work_item.closed provenance, so it
                # must not be reopened under the authority of some earlier
                # closure event.
                raise ClosureDenied(
                    f"work item {item_id} is CLOSED without a matching controlled"
                    " closure event"
                )
            now = to_iso(utc_now())
            if requested is None:
                conn.execute(
                    "INSERT INTO operations (key, kind, payload_hash, status,"
                    " result_json, created_at, updated_at)"
                    " VALUES (?, ?, ?, 'pending', NULL, ?, ?)",
                    (
                        operation_key,
                        LOCAL_REOPEN_OPERATION_KIND,
                        expected_digest,
                        now,
                        now,
                    ),
                )
                self._append_event(
                    conn,
                    "operation.started",
                    f"operation:{operation_key}",
                    {"kind": LOCAL_REOPEN_OPERATION_KIND},
                )
            conn.execute(
                "UPDATE work_items SET state = 'READY', disposition = NULL, updated_at = ?"
                " WHERE id = ?",
                (now, item_id),
            )
            reopen_event_id = self._append_event(
                conn,
                "work_item.reopened",
                f"work_item:{item_id}",
                {
                    "reason": reason,
                    "evidence_digest": evidence_digest,
                    "requested_by": requester.identifier,
                    "requester_kind": requester.kind,
                    "closure_event_id": closure_event_id,
                    "operation_key": operation_key,
                },
            )
            conn.execute(
                "UPDATE operations SET status = 'succeeded', result_json = ?,"
                " updated_at = ? WHERE key = ?",
                (
                    self._consumed_operation_result(
                        requested,
                        {
                            "outcome": "succeeded",
                            "work_item_id": item_id,
                            "reason": reason,
                            "local_consumption": {
                                "version": LOCAL_CONSUMPTION_VERSION,
                                "event_id": reopen_event_id,
                                "event_kind": REOPEN_EVENT_KIND,
                                "operation_key": operation_key,
                            },
                        },
                        external_kind=REOPEN_OPERATION_KIND,
                    ),
                    now,
                    operation_key,
                ),
            )
            self._append_event(
                conn,
                "operation.succeeded",
                f"operation:{operation_key}",
                {"reopen_event_id": reopen_event_id},
            )
            return "READY"

    # -- operations -----------------------------------------------------

    def begin_operation(
        self, key: str, *, kind: str, payload: Mapping[str, Any]
    ) -> OperationRecord:
        require_text("key", key)
        require_text("kind", kind)
        _require_public_operation_kind(kind)
        digest = payload_digest(payload)
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM operations WHERE key = ?", (key,)).fetchone()
            if row is not None:
                if row["kind"] != kind or row["payload_hash"] != digest:
                    raise OperationConflict(
                        f"operation {key} exists with a different kind or payload"
                    )
                return self._operation_from_row(row)
            conn.execute(
                "INSERT INTO operations (key, kind, payload_hash, status, result_json,"
                " created_at, updated_at) VALUES (?, ?, ?, 'pending', NULL, ?, ?)",
                (key, kind, digest, to_iso(utc_now()), to_iso(utc_now())),
            )
            self._append_event(
                conn, "operation.started", f"operation:{key}", {"kind": kind}
            )
            return OperationRecord(
                key=key, kind=kind, payload_hash=digest, status="pending", result=None
            )

    def operations_with_prefix(self, prefix: str) -> list[OperationRecord]:
        """Return every operation whose key starts with the literal prefix."""
        require_text("prefix", prefix)
        rows = self._conn.execute(
            "SELECT * FROM operations WHERE substr(key, 1, ?) = ? ORDER BY key",
            (len(prefix), prefix),
        ).fetchall()
        return [self._operation_from_row(row) for row in rows]

    def get_operation(self, key: str) -> OperationRecord:
        row = self._conn.execute("SELECT * FROM operations WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise UnknownRecord(f"operation {key} does not exist")
        return self._operation_from_row(row)

    def mark_operation_unknown(
        self, key: str, *, kind: str | None = None
    ) -> OperationRecord:
        require_text("key", key)
        if kind is not None:
            _require_public_operation_kind(kind)
        with self._transaction() as conn:
            row = self._row("SELECT * FROM operations WHERE key = ?", (key,))
            _require_public_operation_kind(str(row["kind"]))
            if kind is not None and str(row["kind"]) != kind:
                raise OperationConflict(
                    f"operation {key} is {row['kind']}, not {kind}"
                )
            if row["status"] != "pending":
                raise OperationConflict(f"operation {key} is {row['status']}, not pending")
            conn.execute(
                "UPDATE operations SET status = 'unknown', updated_at = ? WHERE key = ?",
                (to_iso(utc_now()), key),
            )
            self._append_event(
                conn, "operation.unknown", f"operation:{key}", {"reason": "outcome_unknown"}
            )
            return OperationRecord(
                key=key,
                kind=str(row["kind"]),
                payload_hash=str(row["payload_hash"]),
                status="unknown",
                result=None,
            )

    def reconcile_operation(
        self, key: str, *, outcome: str, kind: str | None = None
    ) -> OperationRecord:
        require_text("key", key)
        if kind is not None:
            _require_public_operation_kind(kind)
        if outcome not in OPERATION_OUTCOMES:
            raise ControlPlaneError("outcome must be succeeded or failed")
        with self._transaction() as conn:
            row = self._row("SELECT * FROM operations WHERE key = ?", (key,))
            _require_public_operation_kind(str(row["kind"]))
            if kind is not None and str(row["kind"]) != kind:
                raise OperationConflict(
                    f"operation {key} is {row['kind']}, not {kind}"
                )
            if row["status"] != "unknown":
                raise OperationConflict(
                    f"operation {key} is {row['status']} and needs no reconciliation"
                )
            result = canonical_payload({"outcome": outcome})
            conn.execute(
                "UPDATE operations SET status = 'reconciled', result_json = ?, updated_at = ?"
                " WHERE key = ?",
                (result, to_iso(utc_now()), key),
            )
            self._append_event(
                conn,
                "operation.reconciled",
                f"operation:{key}",
                {"outcome": outcome},
            )
            return OperationRecord(
                key=key,
                kind=str(row["kind"]),
                payload_hash=str(row["payload_hash"]),
                status="reconciled",
                result=result,
            )

    def complete_operation(
        self, key: str, *, result: Mapping[str, Any] | None = None
    ) -> OperationRecord:
        require_text("key", key)
        with self._transaction() as conn:
            row = self._row("SELECT * FROM operations WHERE key = ?", (key,))
            _require_public_operation_kind(str(row["kind"]))
            status = str(row["status"])
            if status == "unknown":
                raise OperationNotReconciled(
                    f"operation {key} has an unknown outcome and must be reconciled first"
                )
            if status != "pending":
                raise OperationConflict(f"operation {key} is {status}, not pending")
            encoded = canonical_payload(dict(result)) if result is not None else None
            conn.execute(
                "UPDATE operations SET status = 'succeeded', result_json = ?, updated_at = ?"
                " WHERE key = ?",
                (encoded, to_iso(utc_now()), key),
            )
            self._append_event(
                conn, "operation.succeeded", f"operation:{key}", {"has_result": result is not None}
            )
            return OperationRecord(
                key=key,
                kind=str(row["kind"]),
                payload_hash=str(row["payload_hash"]),
                status="succeeded",
                result=encoded,
            )

    # -- worktree lifecycle ---------------------------------------------

    # -- worktree intent journal -----------------------------------------
    #
    # Schema v1 stays exactly as it shipped: a durable worktree intent is not an
    # event and not a table.  It is one JSON file per claim and kind in a
    # sidecar directory beside the database, written atomically before any Git
    # change and closed after the single accepted fact is appended.  A
    # directory-level flock serializes readers and writers across processes;
    # the ControlStore single-writer transaction still orders every mutation.

    def _intent_journal(self) -> Path:
        return self.intents_path

    def _intent_directory(self) -> Path:
        """Create the journal (and its closed records) if it does not exist."""
        journal = self._intent_journal()
        try:
            (journal / "closed").mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise WorktreeConflict(
                f"cannot create the worktree intent journal at {journal}: {exc}"
            ) from exc
        return journal

    @contextmanager
    def _intent_lock(self, *, exclusive: bool) -> Iterator[Path]:
        """Hold the directory-level journal lock, releasing it on exit."""
        if exclusive:
            journal = self._intent_directory()
        else:
            journal = self._intent_journal()
            if not journal.is_dir():
                # No journal yet means no durable intent: nothing to lock.
                yield journal
                return
        try:
            descriptor = os.open(journal, os.O_RDONLY)
        except OSError as exc:
            raise WorktreeConflict(
                f"cannot open the worktree intent journal at {journal}: {exc}"
            ) from exc
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            yield journal
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    @staticmethod
    def _intent_sequence(path: Path) -> int:
        prefix = path.name.split("-", 1)[0]
        return int(prefix) if prefix.isdigit() else 0

    @staticmethod
    def _read_intent_file(path: Path) -> dict[str, Any]:
        """Parse one intent file; an unreadable intent fails closed."""
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise WorktreeConflict(
                f"worktree intent {path.name} is unreadable: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise WorktreeConflict(f"worktree intent {path.name} is not an object")
        for field in (
            "intent_id",
            "claim_id",
            "kind",
            "target_path",
            "base_sha",
            "created_at",
            "state",
        ):
            if not isinstance(payload.get(field), str):
                raise WorktreeConflict(f"worktree intent {path.name} has no {field}")
        payload["_path"] = str(path)
        payload["_sequence"] = ControlStore._intent_sequence(path)
        return payload

    def _read_intent_files(self, journal: Path) -> list[dict[str, Any]]:
        """Read every intent file, including both halves of a staged close."""
        records: list[dict[str, Any]] = []
        for directory in (journal, journal / "closed"):
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.json")):
                records.append(self._read_intent_file(path))
        return sorted(
            records,
            key=lambda row: (int(row["_sequence"]), str(row["intent_id"])),
        )

    def _read_intent_journal(self, journal: Path) -> list[dict[str, Any]]:
        """Read every intent, letting a pending twin win over a staged close.

        A closed record and a pending record with the same intent id only
        coexist while the close is unconfirmed: the fact COMMIT has not made
        the closed record authoritative, or a crash left the pending file
        behind.  Recovery retires the pending twin once the event exists, so a
        surviving pending twin means the intent is still pending.
        """
        records: dict[str, dict[str, Any]] = {}
        for payload in self._read_intent_files(journal):
            intent_id = str(payload["intent_id"])
            if intent_id not in records or str(payload["state"]) == "pending":
                records[intent_id] = payload
        return sorted(
            records.values(),
            key=lambda row: (int(row["_sequence"]), str(row["intent_id"])),
        )

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @classmethod
    def _write_intent_file(cls, path: Path, payload: Mapping[str, Any]) -> None:
        """Write one intent durably: temp file, fsync, rename, directory fsync."""
        encoded = json.dumps(
            {key: value for key, value in payload.items() if not key.startswith("_")},
            sort_keys=True,
            indent=2,
        ) + "\n"
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
            )
            try:
                os.write(descriptor, encoded.encode("utf-8"))
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.replace(temporary, path)
            cls._fsync_directory(path.parent)
        except OSError as exc:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise WorktreeConflict(
                f"cannot write the worktree intent {path.name}: {exc}"
            ) from exc

    def _insert_intent(
        self,
        *,
        claim_id: str,
        work_item_id: str,
        kind: str,
        path: str,
        branch: str | None,
        base_sha: str,
    ) -> dict[str, Any]:
        """Write a new pending intent; the caller holds the exclusive lock."""
        journal = self._intent_directory()
        sequence = 0
        for directory in (journal, journal / "closed"):
            if not directory.is_dir():
                continue
            for existing in directory.glob("*.json"):
                sequence = max(sequence, self._intent_sequence(existing))
        intent_id = uuid.uuid4().hex
        payload = {
            "intent_id": intent_id,
            "claim_id": claim_id,
            "work_item_id": work_item_id,
            "kind": kind,
            "target_path": path,
            "branch": branch,
            "base_sha": base_sha,
            "created_at": to_iso(utc_now()),
            "state": "pending",
            "close_reason": None,
            "closed_at": None,
            "failure_reason": None,
            "failure_at": None,
        }
        target = journal / f"{sequence + 1:012d}-{intent_id}.json"
        self._write_intent_file(target, payload)
        payload["_path"] = str(target)
        payload["_sequence"] = sequence + 1
        return payload

    def _close_intent(
        self,
        claim_id: str,
        kind: str,
        *,
        state: str,
        reason: str,
        allow_closed: bool = False,
    ) -> dict[str, Any]:
        """Move the pending intent of one claim and kind to a terminal state."""
        if kind not in WORKTREE_INTENT_KINDS:
            raise ControlPlaneError(f"unknown worktree intent kind: {kind}")
        if state not in ("closed", "failed"):
            raise ControlPlaneError(f"unknown worktree intent outcome: {state}")
        require_text("close reason", reason)
        with self._intent_lock(exclusive=True) as journal:
            records = [
                row
                for row in self._read_intent_journal(journal)
                if str(row["claim_id"]) == claim_id and str(row["kind"]) == kind
            ]
            pending = [row for row in records if str(row["state"]) == "pending"]
            if not pending:
                if allow_closed and any(
                    str(row["state"]) == state for row in records
                ):
                    return records[-1]
                raise WorktreeConflict(
                    f"claim {claim_id} has no pending {kind} intent to close"
                )
            record = pending[-1]
            updated = {
                **record,
                "state": state,
                "close_reason": reason,
                "closed_at": to_iso(utc_now()),
            }
            closed_path = journal / "closed" / Path(str(record["_path"])).name
            self._write_intent_file(closed_path, updated)
            try:
                Path(str(record["_path"])).unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise WorktreeConflict(
                    "cannot retire the pending worktree intent"
                    f" {record['_path']}: {exc}"
                ) from exc
            self._fsync_directory(journal)
            updated["_path"] = str(closed_path)
            return updated

    def _stage_intent_close(
        self,
        claim_id: str,
        kind: str,
        *,
        intent_id: str,
        reason: str,
        event_id: int,
        event_kind: str,
    ) -> dict[str, Any]:
        """Write the closed intent record but keep its pending twin.

        The record is staged before the fact COMMIT: it names the event id and
        the exact pending intent the transaction is about to close.  Only after
        that COMMIT succeeds does the caller retire the pending file, so an
        interrupted transaction can never remove the recovery intent before
        its fact is durable.
        """
        if kind not in WORKTREE_INTENT_KINDS:
            raise ControlPlaneError(f"unknown worktree intent kind: {kind}")
        require_text("intent id", intent_id)
        require_text("close reason", reason)
        if not isinstance(event_id, int) or event_id <= 0:
            raise ControlPlaneError("a staged close needs a positive event id")
        require_text("event kind", event_kind)
        with self._intent_lock(exclusive=True) as journal:
            pending = [
                row
                for row in self._read_intent_journal(journal)
                if str(row["claim_id"]) == claim_id
                and str(row["kind"]) == kind
                and str(row["state"]) == "pending"
                and str(row["intent_id"]) == intent_id
            ]
            if not pending:
                raise WorktreeConflict(
                    f"claim {claim_id} has no pending {kind} intent"
                    f" {intent_id} to close"
                )
            record = pending[-1]
            updated = {
                **record,
                "state": "closed",
                "close_reason": reason,
                "closed_at": to_iso(utc_now()),
                "event_id": event_id,
                "event_kind": event_kind,
            }
            closed_path = journal / "closed" / Path(str(record["_path"])).name
            self._write_intent_file(closed_path, updated)
            updated["_path"] = str(closed_path)
            return updated

    @classmethod
    def _retire_pending_file(
        cls, journal: Path, record: Mapping[str, Any]
    ) -> None:
        """Remove the pending half of a confirmed close; best effort."""
        pending = journal / Path(str(record["_path"])).name
        try:
            pending.unlink()
        except FileNotFoundError:
            return
        except OSError:
            # The event is already durable.  A leftover pending twin is
            # harmless: recovery retires it once it sees the event.
            return
        cls._fsync_directory(journal)

    def _retire_pending_intent(self, record: Mapping[str, Any]) -> None:
        """Retire the pending intent after its fact COMMIT succeeded.

        The fact is already durable, so journal housekeeping must never raise:
        a leftover pending twin is harmless recovery evidence that an explicit
        recovery pass retires once it can.  Raising here would make a committed
        fact look uncommitted to the caller.
        """
        try:
            with self._intent_lock(exclusive=True) as journal:
                self._retire_pending_file(journal, record)
        except (OSError, WorktreeConflict):
            # Keep the pending twin; recovery will retry the retirement.
            return

    def _staged_event_exists(
        self, record: Mapping[str, Any], claim_id: str | None = None
    ) -> bool:
        """Whether the exact event named by a staged close is durable.

        Matching the event id alone is not enough: the id could belong to
        another claim, to another intent, or to a raw event that never closed
        this intent.  The event kind, subject, claim, intent id and worktree
        path must all agree, and a creation close must also agree on branch and
        base SHA.
        """
        kind = str(record.get("kind"))
        expected_kind = WORKTREE_CLOSING_EVENT_KINDS.get(kind)
        if expected_kind is None:
            return False
        event_id = record.get("event_id")
        if not isinstance(event_id, int) or event_id <= 0:
            return False
        if str(record.get("event_kind")) != expected_kind:
            return False
        owner = claim_id if claim_id is not None else record.get("claim_id")
        if not isinstance(owner, str) or not owner:
            return False
        intent_id = record.get("intent_id")
        if not isinstance(intent_id, str) or not intent_id:
            return False
        row = self._conn.execute(
            "SELECT kind, subject, payload_json FROM events WHERE id = ?",
            (event_id,),
        ).fetchone()
        if row is None:
            return False
        if str(row["kind"]) != expected_kind:
            return False
        if str(row["subject"]) != f"claim:{owner}":
            return False
        payload = json.loads(str(row["payload_json"]))
        if not isinstance(payload, dict):
            return False
        if str(payload.get("claim_id")) != owner:
            return False
        if str(payload.get("intent_id")) != intent_id:
            return False
        if str(payload.get("path")) != str(record.get("target_path")):
            return False
        if kind == "create":
            if str(payload.get("branch")) != str(record.get("branch")):
                return False
            if str(payload.get("base_sha")) != str(record.get("base_sha")):
                return False
        return True

    def _recover_intent_closures(self, claim_id: str) -> None:
        """Finish closes whose fact event is durable; never guess.

        A closed record is authoritative only when the exact event id it names
        exists.  If the event is absent the close was interrupted before its
        COMMIT, so the pending twin stays and the intent is still pending; the
        staged record is kept and overwritten by the next attempt.
        """
        journal = self._intent_journal()
        if not journal.is_dir():
            return
        with self._intent_lock(exclusive=True) as journal:
            groups: dict[str, list[dict[str, Any]]] = {}
            for row in self._read_intent_files(journal):
                if str(row["claim_id"]) != claim_id:
                    continue
                groups.setdefault(str(row["intent_id"]), []).append(row)
            for rows in groups.values():
                pending = [row for row in rows if str(row["state"]) == "pending"]
                terminal = [row for row in rows if str(row["state"]) != "pending"]
                if not pending or not terminal:
                    continue
                record = terminal[-1]
                state = str(record["state"])
                if state == "failed":
                    # A failed intent is terminal without an event.
                    self._retire_pending_file(journal, pending[-1])
                elif state == "closed" and self._staged_event_exists(
                    record, claim_id
                ):
                    self._retire_pending_file(journal, pending[-1])

    def _note_intent_failure(
        self, claim_id: str, *, kind: str, reason: str
    ) -> dict[str, Any]:
        """Keep a pending intent and rewrite it with the failure reason."""
        require_text("failure reason", reason)
        with self._intent_lock(exclusive=True) as journal:
            pending = [
                row
                for row in self._read_intent_journal(journal)
                if str(row["claim_id"]) == claim_id
                and str(row["kind"]) == kind
                and str(row["state"]) == "pending"
            ]
            if not pending:
                raise WorktreeConflict(f"claim {claim_id} has no pending {kind} intent")
            record = pending[-1]
            updated = {
                **record,
                "failure_reason": reason,
                "failure_at": to_iso(utc_now()),
            }
            self._write_intent_file(Path(str(record["_path"])), updated)
            return updated

    def _effective_intent_records(
        self, journal: Path, claim_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return the recoverable intents without changing the journal.

        A staged close is authoritative in memory only when the exact event it
        names is durable.  While that event is absent the close may belong to a
        rolled-back COMMIT, so the pending twin stays authoritative.  A
        terminal `failed` record needs no event and is authoritative on its
        own.  A legacy closed record without an event stays visible so the
        caller still fails closed on it.
        """
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in self._read_intent_files(journal):
            if claim_id is not None and str(row["claim_id"]) != claim_id:
                continue
            grouped.setdefault(str(row["intent_id"]), []).append(row)
        effective: list[dict[str, Any]] = []
        for rows in grouped.values():
            pending = [row for row in rows if str(row["state"]) == "pending"]
            terminal = [row for row in rows if str(row["state"]) != "pending"]
            chosen: dict[str, Any] | None = None
            if terminal:
                record = terminal[-1]
                state = str(record["state"])
                if state == "failed" or (
                    state == "closed" and self._staged_event_exists(record, claim_id)
                ):
                    chosen = record
            if chosen is None:
                chosen = pending[-1] if pending else terminal[-1]
            effective.append(chosen)
        return sorted(
            effective,
            key=lambda row: (int(row["_sequence"]), str(row["intent_id"])),
        )

    def _worktree_intents(self, claim_id: str) -> list[dict[str, Any]]:
        with self._intent_lock(exclusive=False) as journal:
            return self._effective_intent_records(journal, claim_id)

    def _closing_intent(self, claim_id: str, kind: str) -> dict[str, Any]:
        """Return the pending intent a new fact must close exactly."""
        pending = [
            row
            for row in self._worktree_intents(claim_id)
            if str(row["kind"]) == kind and str(row["state"]) == "pending"
        ]
        if not pending:
            raise WorktreeConflict(
                f"claim {claim_id} has no pending {kind} intent to close"
            )
        return pending[-1]

    def _worktree_rows(
        self, conn: sqlite3.Connection, claim_id: str
    ) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT id, kind, at, payload_json FROM events"
            " WHERE subject = ? AND kind IN (?, ?, ?) ORDER BY id",
            (f"claim:{claim_id}", *WORKTREE_EVENT_KINDS),
        ).fetchall()

    @staticmethod
    def _closed_intent(
        intents: list[dict[str, Any]],
        *,
        kind: str,
        path: str,
        branch: str | None,
        base_sha: str,
        event_id: int,
        event_kind: str,
        event_intent_id: str | None,
    ) -> dict[str, Any] | None:
        """Return the closed durable intent that backs a recorded fact, if any.

        A recorded fact must back a *closed* intent that names exactly this
        event.  Records without a staged event id predate the invariant and
        are never accepted as proof: the fact must close the intent it was
        committed with, not merely any older record for the same path.
        """
        for intent in intents:
            if str(intent["kind"]) != kind:
                continue
            if str(intent["state"]) != "closed":
                continue
            if str(intent["target_path"]) != path:
                continue
            if branch is not None and str(intent["branch"]) != branch:
                continue
            if str(intent["base_sha"]) != base_sha:
                continue
            recorded_event = intent.get("event_id")
            if not isinstance(recorded_event, int) or recorded_event != event_id:
                continue
            recorded_kind = intent.get("event_kind")
            if not isinstance(recorded_kind, str) or recorded_kind != event_kind:
                continue
            if event_intent_id is None:
                continue
            if str(intent["intent_id"]) != event_intent_id:
                continue
            return intent
        return None

    def _worktree_facts(
        self, conn: sqlite3.Connection, claim_id: str
    ) -> WorktreeFacts:
        claim = conn.execute(
            "SELECT id, worktree, branch, base_sha FROM claims WHERE id = ?",
            (claim_id,),
        ).fetchone()
        if claim is None:
            raise ClaimNotFound(f"claim {claim_id} does not exist")
        intents = self._worktree_intents(claim_id)
        pending_create = False
        pending_remove = False
        for intent in intents:
            if str(intent["state"]) != "pending":
                continue
            intent_kind = str(intent["kind"])
            if str(intent["target_path"]) != str(claim["worktree"]):
                raise WorktreeConflict(
                    f"the pending {intent_kind} intent names a different worktree path"
                )
            if str(intent["base_sha"]) != str(claim["base_sha"]):
                raise WorktreeConflict(
                    f"the pending {intent_kind} intent names a different base SHA"
                )
            if intent_kind == "create":
                if pending_create:
                    raise WorktreeConflict(
                        f"claim {claim_id} recorded more than one pending creation intent"
                    )
                if str(intent["branch"]) != str(claim["branch"]):
                    raise WorktreeConflict(
                        "the pending creation names a different branch"
                    )
                pending_create = True
            elif intent_kind == "remove":
                if pending_remove:
                    raise WorktreeConflict(
                        f"claim {claim_id} recorded more than one pending removal intent"
                    )
                pending_remove = True
        # A closed intent is completion evidence only when the exact event it
        # names is durable and belongs to it.  Any other closed record (for
        # example one written before event ids were staged) means the intent
        # is still open: keep it, and fail closed instead of accepting it.
        for intent in intents:
            if str(intent["state"]) != "closed":
                continue
            if str(intent["kind"]) not in WORKTREE_INTENT_KINDS:
                continue
            if not self._staged_event_exists(intent, claim_id):
                raise WorktreeConflict(
                    f"claim {claim_id} has a closed {intent['kind']} intent"
                    " without its durable event; refusing to treat it as complete"
                )
        path: str | None = None
        branch: str | None = None
        base_sha: str | None = None
        head_sha: str | None = None
        evidence_digest: str | None = None
        created = False
        removed = False
        for row in self._worktree_rows(conn, claim_id):
            kind = str(row["kind"])
            payload = json.loads(str(row["payload_json"]))
            event_at = str(row["at"])
            if not isinstance(payload, dict):
                raise WorktreeConflict("worktree event payload is not an object")
            if kind == "worktree.created":
                if created:
                    raise WorktreeConflict(
                        f"claim {claim_id} recorded more than one worktree creation"
                    )
                if removed:
                    raise WorktreeConflict(
                        f"claim {claim_id} recorded a creation after a removal"
                    )
                path_value = str(payload.get("path"))
                branch_value = str(payload.get("branch"))
                base_value = str(payload.get("base_sha"))
                require_text("path", path_value)
                require_text("branch", branch_value)
                require_sha("base_sha", base_value)
                # A creation fact must close a durable intent recorded before
                # Git ran.  Without this check a caller could append an
                # accepted creation without ever recording the recoverable
                # intent the lifecycle claims to guarantee.
                if (
                    self._closed_intent(
                        intents,
                        kind="create",
                        path=path_value,
                        branch=branch_value,
                        base_sha=base_value,
                        event_id=int(row["id"]),
                        event_kind="worktree.created",
                        event_intent_id=payload.get("intent_id"),
                    )
                    is None
                ):
                    raise WorktreeConflict(
                        f"claim {claim_id} recorded a creation without a pending"
                        " creation intent"
                    )
                if str(payload.get("claim_id")) != claim_id:
                    raise WorktreeConflict(
                        "the creation event names a different claim"
                    )
                if str(claim["worktree"]) != path_value:
                    raise WorktreeConflict(
                        "the creation event names a different worktree path"
                    )
                if str(claim["branch"]) != branch_value:
                    raise WorktreeConflict(
                        "the creation event names a different branch"
                    )
                if str(claim["base_sha"]) != base_value:
                    raise WorktreeConflict(
                        "the creation event names a different base SHA"
                    )
                recorded_digest = payload.get("evidence_digest")
                if recorded_digest is not None:
                    require_digest("evidence_digest", recorded_digest)
                    evidence_digest = str(recorded_digest)
                path = path_value
                branch = branch_value
                base_sha = base_value
                head_sha = base_value
                created = True
            elif kind == "worktree.head_recorded":
                if not created or removed:
                    raise WorktreeConflict(
                        f"claim {claim_id} recorded a head before creation or after removal"
                    )
                for intent in intents:
                    if (
                        str(intent["kind"]) == "remove"
                        and str(intent["state"]) == "pending"
                        and str(intent["created_at"]) < event_at
                    ):
                        raise WorktreeConflict(
                            f"claim {claim_id} recorded a head after a pending removal"
                        )
                previous = str(payload["previous_head"])
                head = str(payload["head"])
                require_sha("previous_head", previous)
                require_sha("head", head)
                if str(payload.get("claim_id")) != claim_id:
                    raise WorktreeConflict(
                        "the head event names a different claim"
                    )
                if head_sha != previous:
                    raise WorktreeConflict(
                        f"claim {claim_id} recorded a head that does not continue the chain"
                    )
                if head == previous:
                    raise WorktreeConflict("a recorded head must advance")
                recorded_digest = payload.get("evidence_digest")
                if recorded_digest is None:
                    # A head advance without a digest breaks the content chain:
                    # fail closed instead of reusing the earlier snapshot.
                    evidence_digest = None
                else:
                    require_digest("evidence_digest", recorded_digest)
                    evidence_digest = str(recorded_digest)
                head_sha = head
            elif kind == "worktree.removed":
                if not created or removed:
                    raise WorktreeConflict(
                        f"claim {claim_id} recorded an invalid worktree removal"
                    )
                if str(payload.get("claim_id")) != claim_id:
                    raise WorktreeConflict(
                        "the removal event names a different claim"
                    )
                if str(payload.get("path")) != path:
                    raise WorktreeConflict(
                        "the removal event names a different worktree path"
                    )
                if (
                    self._closed_intent(
                        intents,
                        kind="remove",
                        path=str(payload.get("path")),
                        branch=None,
                        base_sha=str(claim["base_sha"]),
                        event_id=int(row["id"]),
                        event_kind="worktree.removed",
                        event_intent_id=payload.get("intent_id"),
                    )
                    is None
                ):
                    raise WorktreeConflict(
                        f"claim {claim_id} recorded a removal without a pending intent"
                    )
                removed = True
        return WorktreeFacts(
            claim_id=claim_id,
            path=path,
            branch=branch,
            base_sha=base_sha,
            head_sha=head_sha,
            removed=removed,
            pending_create=pending_create,
            pending_remove=pending_remove,
            evidence_digest=evidence_digest,
        )

    def worktree_facts(self, claim_id: str) -> WorktreeFacts:
        """Return the recorded worktree facts; a missing claim fails closed."""
        require_text("claim_id", claim_id)
        return self._worktree_facts(self._conn, claim_id)

    def _require_live_claim(self, conn: sqlite3.Connection, claim_id: str) -> sqlite3.Row:
        """Return the claim row, requiring an active state and a live lease."""
        claim = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
        if claim is None:
            raise ClaimConflict(f"claim {claim_id} does not exist")
        state = str(claim["state"])
        if state != "active":
            raise ClaimConflict(
                f"claim {claim_id} is {state}; a worktree needs an active claim"
            )
        expires = str(claim["lease_expires_at"])
        if utc_now() >= from_iso(expires):
            raise ClaimConflict(
                f"claim {claim_id} lease expired at {expires};"
                " an expired claim cannot record a worktree fact"
            )
        return claim
    def record_worktree_created(
        self,
        claim_id: str,
        *,
        path: str,
        branch: str,
        base_sha: str,
        evidence_digest: str | None = None,
    ) -> WorktreeFacts:
        """Stage the creation intent close and record one accepted creation.

        The intent closes in three steps: the closed record naming this exact
        event is written first, then the worktree.created event is committed,
        and only then is the pending intent retired.  A crash or a failed
        COMMIT therefore always leaves the pending intent recoverable.
        """
        require_text("claim_id", claim_id)
        require_text("path", path)
        require_text("branch", branch)
        require_sha("base_sha", base_sha)
        if evidence_digest is not None:
            require_digest("evidence_digest", evidence_digest)
        uncertain = WorktreeFactCommitUncertain(
            f"the creation fact for claim {claim_id} may not have been committed"
        )
        staged: dict[str, Any] | None = None
        with self._transaction(commit_error=uncertain) as conn:
            claim = self._require_live_claim(conn, claim_id)
            if str(claim["worktree"]) != path:
                raise WorktreeConflict(
                    "the worktree path differs from the path recorded on the claim"
                )
            if str(claim["branch"]) != branch:
                raise WorktreeConflict(
                    "the branch differs from the branch recorded on the claim"
                )
            if base_sha != str(claim["base_sha"]):
                raise WorktreeConflict(
                    "the base SHA differs from the base SHA recorded on the claim"
                )
            facts = self._worktree_facts(conn, claim_id)
            if facts.path is not None:
                raise WorktreeConflict(
                    f"claim {claim_id} already recorded a worktree"
                )
            if not facts.pending_create:
                raise WorktreeConflict(
                    f"claim {claim_id} has no pending creation intent; record a"
                    " creation intent before accepting a creation"
                )
            intent = self._closing_intent(claim_id, "create")
            event_id = self._append_event(
                conn,
                "worktree.created",
                f"claim:{claim_id}",
                {
                    "claim_id": claim_id,
                    "intent_id": str(intent["intent_id"]),
                    "path": path,
                    "branch": branch,
                    "base_sha": base_sha,
                    **(
                        {"evidence_digest": evidence_digest}
                        if evidence_digest is not None
                        else {}
                    ),
                },
            )
            # The journal is a file and cannot join the database transaction,
            # so the close names both the event and the exact intent it
            # belongs to; the pending intent survives until COMMIT proves the
            # event durable.
            staged = self._stage_intent_close(
                claim_id,
                "create",
                intent_id=str(intent["intent_id"]),
                reason="created",
                event_id=event_id,
                event_kind="worktree.created",
            )
            result = WorktreeFacts(
                claim_id=claim_id,
                path=path,
                branch=branch,
                base_sha=base_sha,
                head_sha=base_sha,
                removed=False,
                evidence_digest=evidence_digest,
            )
        assert staged is not None
        try:
            self._retire_pending_intent(staged)
        except (OSError, WorktreeConflict):
            # The COMMIT is the authoritative outcome; a retirement failure
            # must never surface as a failed creation.  The pending twin is
            # kept for the explicit recovery path.
            pass
        return result

    def record_worktree_create_pending(
        self, claim_id: str, *, path: str, branch: str, base_sha: str
    ) -> WorktreeFacts:
        """Record the durable intent to create a worktree before Git runs.

        The intent is not an accepted fact, so it lives in the sidecar journal
        beside the database instead of the append-only events stream.
        """
        require_text("claim_id", claim_id)
        require_text("path", path)
        require_text("branch", branch)
        require_sha("base_sha", base_sha)
        with self._transaction() as conn:
            claim = self._require_live_claim(conn, claim_id)
            if str(claim["worktree"]) != path:
                raise WorktreeConflict(
                    "the worktree path differs from the path recorded on the claim"
                )
            if str(claim["branch"]) != branch:
                raise WorktreeConflict(
                    "the branch differs from the branch recorded on the claim"
                )
            if base_sha != str(claim["base_sha"]):
                raise WorktreeConflict(
                    "the base SHA differs from the base SHA recorded on the claim"
                )
            facts = self._worktree_facts(conn, claim_id)
            if facts.path is not None or facts.pending_create:
                raise WorktreeConflict(
                    f"claim {claim_id} already recorded a worktree or a creation intent"
                )
            with self._intent_lock(exclusive=True) as journal:
                if any(
                    str(row["claim_id"]) == claim_id
                    and str(row["kind"]) == "create"
                    and str(row["state"]) == "pending"
                    for row in self._read_intent_journal(journal)
                ):
                    raise WorktreeConflict(
                        f"claim {claim_id} already recorded a creation intent"
                    )
                self._insert_intent(
                    claim_id=claim_id,
                    work_item_id=str(claim["work_item_id"]),
                    kind="create",
                    path=path,
                    branch=branch,
                    base_sha=base_sha,
                )
            return WorktreeFacts(
                claim_id=claim_id,
                path=None,
                branch=None,
                base_sha=None,
                head_sha=None,
                removed=False,
                pending_create=True,
            )

    def record_worktree_create_abandoned(
        self, claim_id: str, *, reason: str = "abandoned"
    ) -> WorktreeFacts:
        """Fail the pending creation intent that left no recorded worktree."""
        require_text("claim_id", claim_id)
        require_text("abandon reason", reason)
        with self._transaction() as conn:
            facts = self._worktree_facts(conn, claim_id)
            if not facts.pending_create or facts.path is not None:
                raise WorktreeConflict(
                    f"claim {claim_id} has no pending creation to abandon"
                )
            self._close_intent(claim_id, "create", state="failed", reason=reason)
            return self._worktree_facts(conn, claim_id)

    def note_worktree_intent_failure(
        self, claim_id: str, *, kind: str, reason: str
    ) -> WorktreeFacts:
        """Keep a pending intent and record why its filesystem step failed."""
        require_text("claim_id", claim_id)
        require_text("failure reason", reason)
        if kind not in WORKTREE_INTENT_KINDS:
            raise ControlPlaneError(f"unknown worktree intent kind: {kind}")
        with self._transaction() as conn:
            self._note_intent_failure(claim_id, kind=kind, reason=reason)
            return self._worktree_facts(conn, claim_id)

    def record_worktree_remove_pending(self, claim_id: str) -> WorktreeFacts:
        """Record the durable intent to remove a recorded worktree before Git runs."""
        require_text("claim_id", claim_id)
        with self._transaction() as conn:
            claim = conn.execute(
                "SELECT work_item_id FROM claims WHERE id = ?", (claim_id,)
            ).fetchone()
            if claim is None:
                raise ClaimNotFound(f"claim {claim_id} does not exist")
            facts = self._worktree_facts(conn, claim_id)
            if facts.path is None or facts.removed:
                raise WorktreeConflict(
                    f"claim {claim_id} has no live worktree to remove"
                )
            if facts.pending_remove:
                raise WorktreeConflict(
                    f"claim {claim_id} already recorded a removal intent"
                )
            with self._intent_lock(exclusive=True) as journal:
                if any(
                    str(row["claim_id"]) == claim_id
                    and str(row["kind"]) == "remove"
                    and str(row["state"]) == "pending"
                    for row in self._read_intent_journal(journal)
                ):
                    raise WorktreeConflict(
                        f"claim {claim_id} already recorded a removal intent"
                    )
                self._insert_intent(
                    claim_id=claim_id,
                    work_item_id=str(claim["work_item_id"]),
                    kind="remove",
                    path=str(facts.path),
                    branch=facts.branch,
                    base_sha=str(facts.base_sha),
                )
            return self._worktree_facts(conn, claim_id)

    def record_worktree_remove_cancelled(
        self, claim_id: str, *, reason: str = "cancelled"
    ) -> WorktreeFacts:
        """Fail the pending removal intent that kept the recorded worktree."""
        require_text("claim_id", claim_id)
        require_text("cancel reason", reason)
        with self._transaction() as conn:
            facts = self._worktree_facts(conn, claim_id)
            if not facts.pending_remove or facts.removed:
                raise WorktreeConflict(
                    f"claim {claim_id} has no pending removal to cancel"
                )
            self._close_intent(claim_id, "remove", state="failed", reason=reason)
            return self._worktree_facts(conn, claim_id)

    def record_worktree_head(
        self,
        claim_id: str,
        *,
        previous_head: str,
        head: str,
        evidence_digest: str | None = None,
    ) -> WorktreeFacts:
        """Record that a recorded worktree advanced from previous_head to head.

        The claim must still be active and inside its lease: a lost claim can
        never keep advancing the authoritative head fact.
        """
        require_text("claim_id", claim_id)
        require_sha("previous_head", previous_head)
        require_sha("head", head)
        if evidence_digest is not None:
            require_digest("evidence_digest", evidence_digest)
        with self._transaction() as conn:
            self._require_live_claim(conn, claim_id)
            facts = self._worktree_facts(conn, claim_id)
            if facts.path is None:
                raise WorktreeConflict(f"claim {claim_id} has no recorded worktree")
            if facts.removed:
                raise WorktreeConflict(f"claim {claim_id} recorded its worktree removed")
            if facts.pending_remove:
                raise WorktreeConflict(
                    f"claim {claim_id} has a pending removal; cancel it before"
                    " advancing the head"
                )
            if facts.head_sha != previous_head:
                raise WorktreeDrifted(
                    f"claim {claim_id} records head {facts.head_sha}, not {previous_head}"
                )
            if head == previous_head:
                raise WorktreeConflict("a recorded head must advance")
            self._append_event(
                conn,
                "worktree.head_recorded",
                f"claim:{claim_id}",
                {
                    "claim_id": claim_id,
                    "previous_head": previous_head,
                    "head": head,
                    **(
                        {"evidence_digest": evidence_digest}
                        if evidence_digest is not None
                        else {}
                    ),
                },
            )
            return WorktreeFacts(
                claim_id=claim_id,
                path=facts.path,
                branch=facts.branch,
                base_sha=facts.base_sha,
                head_sha=head,
                removed=False,
                evidence_digest=(
                    evidence_digest
                    if evidence_digest is not None
                    else facts.evidence_digest
                ),
            )

    def record_worktree_removed(self, claim_id: str, *, path: str) -> WorktreeFacts:
        """Stage the removal intent close and record one accepted removal."""
        require_text("claim_id", claim_id)
        require_text("path", path)
        uncertain = WorktreeFactCommitUncertain(
            f"the removal fact for claim {claim_id} may not have been committed"
        )
        staged: dict[str, Any] | None = None
        with self._transaction(commit_error=uncertain) as conn:
            facts = self._worktree_facts(conn, claim_id)
            if facts.path is None:
                raise WorktreeConflict(f"claim {claim_id} has no recorded worktree")
            if facts.removed:
                raise WorktreeConflict(f"claim {claim_id} already recorded a removal")
            if facts.path != path:
                raise WorktreeConflict(
                    "the removed path differs from the recorded worktree path"
                )
            if not facts.pending_remove:
                raise WorktreeConflict(
                    "a removal needs a pending removal intent first"
                )
            intent = self._closing_intent(claim_id, "remove")
            event_id = self._append_event(
                conn,
                "worktree.removed",
                f"claim:{claim_id}",
                {
                    "claim_id": claim_id,
                    "intent_id": str(intent["intent_id"]),
                    "path": path,
                },
            )
            staged = self._stage_intent_close(
                claim_id,
                "remove",
                intent_id=str(intent["intent_id"]),
                reason="removed",
                event_id=event_id,
                event_kind="worktree.removed",
            )
            result = WorktreeFacts(
                claim_id=claim_id,
                path=facts.path,
                branch=facts.branch,
                base_sha=facts.base_sha,
                head_sha=facts.head_sha,
                removed=True,
            )
        assert staged is not None
        try:
            self._retire_pending_intent(staged)
        except (OSError, WorktreeConflict):
            # The COMMIT is the authoritative outcome; a retirement failure
            # must never surface as a failed removal.  The pending twin is
            # kept for the explicit recovery path.
            pass
        return result

    def worktree_intents(self, claim_id: str) -> list[dict[str, Any]]:
        """Return the durable intents recorded for one claim, oldest first."""
        require_text("claim_id", claim_id)
        return [
            {
                "intent_id": str(row["intent_id"]),
                "claim_id": str(row["claim_id"]),
                "work_item_id": str(row["work_item_id"]),
                "kind": str(row["kind"]),
                "target_path": str(row["target_path"]),
                "branch": row["branch"],
                "base_sha": str(row["base_sha"]),
                "created_at": str(row["created_at"]),
                "state": str(row["state"]),
                "close_reason": row.get("close_reason"),
                "closed_at": row.get("closed_at"),
                "failure_reason": row.get("failure_reason"),
                "failure_at": row.get("failure_at"),
            }
            for row in self._worktree_intents(claim_id)
        ]

    def recover_worktree_intents(self, claim_id: str) -> list[dict[str, Any]]:
        """Explicitly retire pending twins whose close is already durable.

        Reads never mutate the journal: a caller that wants to reclaim the
        leftover evidence calls this recovery pass and then observes the
        resulting intent list.
        """
        require_text("claim_id", claim_id)
        self._recover_intent_closures(claim_id)
        return self.worktree_intents(claim_id)
    # -- runs -----------------------------------------------------------

    def _runs_record_policy_digest(self) -> bool:
        """Whether this database's runs table carries the schema 3 digest column."""
        rows = self._conn.execute("PRAGMA table_info(runs)").fetchall()
        return any(str(row["name"]) == "l2_policy_digest" for row in rows)

    def _accepted_policy(self) -> PolicySnapshot:
        """Read the L2 policy that governs this store, refusing a masked checkout.

        A detached policy root is only allowed for a checkout that carries no L2
        policy evidence at all (empty throwaway directories and test fixtures).
        Any L2 file, bundle or lock left in the checkout means a caller-supplied
        clean tree could mask tampered content, so the detachment is refused.
        """
        if self.policy_root == self.checkout_root:
            return read_policy_snapshot(self.checkout_root)
        evidence = [
            path
            for path in (*POLICY_L2_PATHS, POLICY_BUNDLE_REL, POLICY_LOCK_REL)
            if (self.checkout_root / path).exists()
        ]
        if evidence:
            raise PolicyGateRejected(
                "a detached policy root cannot govern a checkout that still carries L2"
                f" policy evidence: checkout={self.checkout_root}"
                f" policy_root={self.policy_root} evidence={', '.join(evidence)}"
            )
        return read_policy_snapshot(self.policy_root)

    def _policy_source(self) -> str:
        """How the accepted policy relates to the checkout (audit label)."""
        if self.policy_root == self.checkout_root:
            return "checkout"
        return "detached"

    def start_run(
        self,
        run_id: str,
        *,
        work_item_id: str,
        claim_id: str | None = None,
        issue_ref: str | None = None,
        agent_role: str,
        engine_name: str,
        engine_version: str,
        model_identity: str,
        role_package_version: str,
        toolset_version: str,
        prompt_digest: str,
        allowed_permissions: Iterable[str],
        base_sha: str,
    ) -> RunRecord:
        """Record a run bound to the versions and claim stored in the database."""
        reject_secret_shapes("run_id", run_id)
        reject_secret_shapes("work_item_id", work_item_id)
        reject_secret_shapes("agent_role", agent_role)
        reject_secret_shapes("engine_name", engine_name)
        reject_secret_shapes("engine_version", engine_version)
        require_text("model_identity", model_identity)
        require_text("role_package_version", role_package_version)
        require_text("toolset_version", toolset_version)
        reject_secret_shapes("model_identity", model_identity)
        reject_secret_shapes("role_package_version", role_package_version)
        reject_secret_shapes("toolset_version", toolset_version)
        if issue_ref is not None:
            reject_secret_shapes("issue_ref", issue_ref)
        if claim_id is not None:
            require_text("claim_id", claim_id)
        require_digest("prompt_digest", prompt_digest)
        require_sha("base_sha", base_sha)
        permissions = validate_run_permissions(allowed_permissions)
        with self._transaction() as conn:
            facts = conn.execute(
                "SELECT w.graph_id, g.requirement_id, g.envelope_id,"
                " g.version AS graph_version, r.version AS requirement_version,"
                " e.version AS envelope_version"
                " FROM work_items w"
                " JOIN work_graphs g ON g.id = w.graph_id"
                " JOIN requirements r ON r.id = g.requirement_id"
                " JOIN envelopes e ON e.id = g.envelope_id"
                " WHERE w.id = ?",
                (work_item_id,),
            ).fetchone()
            if facts is None:
                raise UnknownRecord(f"work item {work_item_id} does not exist")
            # The versions and identities below are copied from the database,
            # but a v1 row can predate the registration guards. Re-check every
            # copied identity field so legacy data fails closed instead of
            # persisting a secret shape into the new run record.
            for label in ("requirement_id", "envelope_id", "graph_id"):
                reject_secret_shapes(label, str(facts[label]))
            if claim_id is not None:
                claim = conn.execute(
                    "SELECT * FROM claims WHERE id = ?", (claim_id,)
                ).fetchone()
                if claim is None:
                    raise ClaimNotFound(f"claim {claim_id} does not exist")
                if claim["state"] != "active":
                    raise ClaimConflict(
                        f"claim {claim_id} is {claim['state']}, not active"
                    )
                if claim["work_item_id"] != work_item_id:
                    raise ClaimConflict(
                        f"claim {claim_id} belongs to another work item"
                    )
                if claim["run_id"] != run_id:
                    raise ClaimConflict(
                        f"claim {claim_id} belongs to another run identity"
                    )
                if claim["base_sha"] != base_sha:
                    raise ClaimConflict(
                        "the run base SHA differs from the base SHA on the claim"
                    )
            if conn.execute(
                "SELECT id FROM runs WHERE id = ?", (run_id,)
            ).fetchone() is not None:
                raise DuplicateRecord(f"run {run_id} already exists")
            # D-100 enforcement: prove the checkout satisfies the sealed (or
            # registered pending) L2 policy before any row is written. The
            # snapshot is recomputed inside the transaction, so a tree edited
            # between admission and the write still fails closed with zero rows.
            policy = self._accepted_policy()
            started_at = to_iso(utc_now())
            values = (
                run_id,
                str(facts["requirement_id"]),
                int(facts["requirement_version"]),
                str(facts["envelope_id"]),
                int(facts["envelope_version"]),
                str(facts["graph_id"]),
                int(facts["graph_version"]),
                work_item_id,
                issue_ref,
                claim_id,
                base_sha,
                agent_role,
                engine_name,
                engine_version,
                model_identity,
                role_package_version,
                toolset_version,
                prompt_digest,
                json.dumps(permissions),
                started_at,
            )
            prefix = (
                "INSERT INTO runs (id, requirement_id, requirement_version,"
                " envelope_id, envelope_version, graph_id, graph_version,"
                " work_item_id, issue_ref, claim_id, base_sha, agent_role,"
                " engine_name, engine_version, model_identity,"
                " role_package_version, toolset_version, prompt_digest,"
                " allowed_permissions_json, status, head_sha, started_at,"
                " finished_at"
            )
            placeholders = (
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
                " ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', NULL, ?, NULL"
            )
            try:
                if self._runs_record_policy_digest():
                    conn.execute(
                        prefix + ", l2_policy_digest)" + placeholders + ", ?)",
                        values + (policy.accepted_digest,),
                    )
                else:
                    # A store seeded from an older migration set can still run
                    # the gate, but only schema 3 records the accepted digest.
                    conn.execute(prefix + ")" + placeholders + ")", values)
            except sqlite3.IntegrityError as exc:
                raise DuplicateRecord(f"run {run_id} already exists") from exc
            except sqlite3.IntegrityError as exc:
                raise DuplicateRecord(f"run {run_id} already exists") from exc
            conn.execute(
                "INSERT INTO run_transitions (run_id, seq, state, detail, at)"
                " VALUES (?, 1, 'started', NULL, ?)",
                (run_id, started_at),
            )
            self._append_event(
                conn,
                "run.started",
                f"run:{run_id}",
                {
                    "work_item_id": work_item_id,
                    "claim_id": claim_id,
                    "base_sha": base_sha,
                    "engine_name": engine_name,
                    "engine_version": engine_version,
                    "l2_policy_digest": policy.accepted_digest,
                    "l2_policy_accepted_by": policy.accepted_by,
                    "l2_policy_source": self._policy_source(),
                },
            )
        return self.run_record(run_id).run

    def record_run_transition(
        self, run_id: str, *, state: str, detail: str | None = None
    ) -> RunTransition:
        require_text("run_id", run_id)
        if state not in RUN_PHASES:
            raise InvalidRunTransition(f"unknown run phase {state}")
        if detail is not None:
            reject_secret_shapes("detail", detail)
        with self._transaction() as conn:
            row = self._row("SELECT status FROM runs WHERE id = ?", (run_id,))
            status = str(row["status"])
            if status != "running":
                raise InvalidRunTransition(
                    f"run {run_id} is {status} and accepts no new transition"
                )
            previous = conn.execute(
                "SELECT state FROM run_transitions WHERE run_id = ?"
                " ORDER BY seq DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            order = {name: index for index, name in enumerate(RUN_PHASES)}
            if previous is not None and order[state] <= order[str(previous["state"])]:
                raise InvalidRunTransition(
                    f"phase {state} does not advance beyond {previous['state']}"
                )
            seq = int(
                conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 AS next"
                    " FROM run_transitions WHERE run_id = ?",
                    (run_id,),
                ).fetchone()["next"]
            )
            at = to_iso(utc_now())
            cursor = conn.execute(
                "INSERT INTO run_transitions (run_id, seq, state, detail, at)"
                " VALUES (?, ?, ?, ?, ?)",
                (run_id, seq, state, detail, at),
            )
            self._append_event(
                conn,
                "run.transitioned",
                f"run:{run_id}",
                {"seq": seq, "state": state},
            )
            return RunTransition(
                id=int(cursor.lastrowid),
                run_id=run_id,
                seq=seq,
                state=state,
                detail=detail,
                at=at,
            )

    def finish_run(
        self, run_id: str, *, status: str, head_sha: str | None = None
    ) -> RunRecord:
        require_text("run_id", run_id)
        if status not in RUN_TERMINAL_STATES:
            raise InvalidRunTransition(f"unknown terminal run status {status}")
        if status == "succeeded":
            require_sha("head_sha", head_sha)
        elif head_sha is not None:
            require_sha("head_sha", head_sha)
        with self._transaction() as conn:
            row = self._row(
                "SELECT status, finished_at FROM runs WHERE id = ?", (run_id,)
            )
            current = str(row["status"])
            if current != "running":
                raise InvalidRunTransition(
                    f"run {run_id} is already {current} and cannot finish again"
                )
            finished_at = to_iso(utc_now())
            self._capture_run_budgets(conn, run_id, finished_at)
            self._append_event(
                conn,
                "run.finished",
                f"run:{run_id}",
                {"status": status, "head_sha": head_sha},
            )
            conn.execute(
                "UPDATE runs SET status = ?, head_sha = ?, finished_at = ?"
                " WHERE id = ? AND status = 'running'",
                (status, head_sha, finished_at, run_id),
            )
        return self.run_record(run_id).run

    def record_run_artifact(
        self, run_id: str, *, label: str, kind: str, sha256: str
    ) -> RunArtifact:
        require_text("run_id", run_id)
        reject_secret_shapes("label", label)
        if kind not in RUN_ARTIFACT_KINDS:
            raise ControlPlaneError(f"unknown run artifact kind: {kind}")
        require_digest("sha256", sha256)
        with self._transaction() as conn:
            run_row = self._row("SELECT status FROM runs WHERE id = ?", (run_id,))
            # An already recorded artifact is a fact of its own: replay it by
            # identity before checking execution authority.  A takeover cancels
            # the run and expires its claim, but retrying the recovery path with
            # the same artifact must still return the recorded row.  Only new
            # facts need a live claim and a running run.
            existing = conn.execute(
                "SELECT * FROM run_artifacts"
                " WHERE run_id = ? AND label = ? AND sha256 = ?",
                (run_id, label, sha256),
            ).fetchone()
            if existing is not None:
                recorded_kind = str(existing["kind"])
                if recorded_kind != kind:
                    raise ControlPlaneError(
                        f"artifact {label} with sha256 {sha256} is already"
                        f" recorded as {recorded_kind}, not {kind}"
                    )
                return self._artifact_from_row(existing)
            status = str(run_row["status"])
            if status != "running":
                raise InvalidRunTransition(
                    f"run {run_id} is {status}; its artifacts are frozen"
                )
            created_at = to_iso(utc_now())
            cursor = conn.execute(
                "INSERT INTO run_artifacts (run_id, label, kind, sha256, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (run_id, label, kind, sha256, created_at),
            )
            self._append_event(
                conn,
                "run.artifact_recorded",
                f"run:{run_id}",
                {"label": label, "kind": kind, "sha256": sha256},
            )
            return RunArtifact(
                id=int(cursor.lastrowid),
                run_id=run_id,
                label=label,
                kind=kind,
                sha256=sha256,
                created_at=created_at,
            )

    def run_record(self, run_id: str) -> RunDetail:
        require_text("run_id", run_id)
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise UnknownRecord(f"run {run_id} does not exist")
            transitions = tuple(
                self._transition_from_row(item)
                for item in conn.execute(
                    "SELECT * FROM run_transitions WHERE run_id = ? ORDER BY seq",
                    (run_id,),
                ).fetchall()
            )
            artifacts = tuple(
                self._artifact_from_row(item)
                for item in conn.execute(
                    "SELECT * FROM run_artifacts WHERE run_id = ? ORDER BY id",
                    (run_id,),
                ).fetchall()
            )
            budgets = tuple(
                self._budget_from_row(item)
                for item in conn.execute(
                    "SELECT * FROM run_budgets WHERE run_id = ? ORDER BY kind",
                    (run_id,),
                ).fetchall()
            )
            return RunDetail(
                run=self._run_from_row(row),
                transitions=transitions,
                artifacts=artifacts,
                budgets=budgets,
            )

    def _capture_run_budgets(
        self, conn: sqlite3.Connection, run_id: str, captured_at: str
    ) -> None:
        """Freeze the authorized limits and consumed counters at the terminal state."""
        run = conn.execute(
            "SELECT envelope_id FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        if run is None:
            raise UnknownRecord(f"run {run_id} does not exist")
        envelope = conn.execute(
            "SELECT budget_json FROM envelopes WHERE id = ?",
            (str(run["envelope_id"]),),
        ).fetchone()
        if envelope is None:
            raise UnknownRecord(f"envelope {run['envelope_id']} does not exist")
        authorized = json.loads(str(envelope["budget_json"]))
        if not isinstance(authorized, dict):
            raise ControlPlaneError("the envelope budget is not an object")
        for kind in sorted(str(name) for name in authorized):
            # A legacy envelope may predate the budget-kind guard: refuse to
            # copy a secret shape into the append-only snapshot.
            reject_secret_shapes("budget kind", kind)
            used = conn.execute(
                "SELECT used FROM budgets"
                " WHERE envelope_id = ? AND run_id = ? AND kind = ?",
                (str(run["envelope_id"]), run_id, kind),
            ).fetchone()
            conn.execute(
                "INSERT INTO run_budgets"
                " (run_id, kind, limit_amount, consumed, captured_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    run_id,
                    kind,
                    int(authorized[kind]),
                    int(used["used"]) if used is not None else 0,
                    captured_at,
                ),
            )

    def _budget_from_row(self, row: sqlite3.Row) -> RunBudget:
        return RunBudget(
            run_id=str(row["run_id"]),
            kind=str(row["kind"]),
            limit_amount=int(row["limit_amount"]),
            consumed=int(row["consumed"]),
            captured_at=str(row["captured_at"]),
        )

    def runs_for_work_item(self, work_item_id: str) -> tuple[RunRecord, ...]:
        require_text("work_item_id", work_item_id)
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE work_item_id = ? ORDER BY started_at, id",
            (work_item_id,),
        ).fetchall()
        return tuple(self._run_from_row(row) for row in rows)

    # -- audit ----------------------------------------------------------

    def event_count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS total FROM events").fetchone()
        return int(row["total"])

    def events(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM events ORDER BY id").fetchall()
        return [
            {
                "id": int(row["id"]),
                "at": row["at"],
                "kind": row["kind"],
                "subject": row["subject"],
                "payload": json.loads(row["payload_json"]),
            }
            for row in rows
        ]

    def closure_events(self) -> list[ClosureEvent]:
        rows = self._conn.execute("SELECT * FROM closure_events ORDER BY id").fetchall()
        return [self._closure_event_from_row(row) for row in rows]

    # -- acceptance handoff (E1 evidence 12) ---------------------------

    def record_verification_fact(
        self,
        work_item_id: str,
        *,
        run_id: str,
        head_sha: str,
        outcome: str,
        receipt_digest: str,
    ) -> HandoffFact:
        """Append one verification fact bound to the run's persisted head SHA."""
        return self._record_handoff_fact(
            VERIFICATION_EVENT_KIND,
            work_item_id,
            run_id=run_id,
            head_sha=head_sha,
            status=outcome,
            statuses=HANDOFF_VERIFICATION_OUTCOMES,
            status_label="verification outcome",
            digest_label="receipt_digest",
            digest=receipt_digest,
        )

    def record_review_fact(
        self,
        work_item_id: str,
        *,
        run_id: str,
        head_sha: str,
        status: str,
        report_digest: str,
    ) -> HandoffFact:
        """Append one Review fact bound to the run's persisted head SHA."""
        return self._record_handoff_fact(
            REVIEW_EVENT_KIND,
            work_item_id,
            run_id=run_id,
            head_sha=head_sha,
            status=status,
            statuses=HANDOFF_REVIEW_STATUSES,
            status_label="review status",
            digest_label="report_digest",
            digest=report_digest,
        )

    def record_acceptance_packet_fact(
        self,
        work_item_id: str,
        *,
        run_id: str,
        head_sha: str,
        status: str,
        packet_digest: str,
    ) -> HandoffFact:
        """Append one Acceptance Packet fact bound to the run's persisted SHA."""
        return self._record_handoff_fact(
            ACCEPTANCE_PACKET_EVENT_KIND,
            work_item_id,
            run_id=run_id,
            head_sha=head_sha,
            status=status,
            statuses=HANDOFF_PACKET_STATUSES,
            status_label="acceptance packet status",
            digest_label="packet_digest",
            digest=packet_digest,
        )

    def _record_handoff_fact(
        self,
        kind: str,
        work_item_id: str,
        *,
        run_id: str,
        head_sha: str,
        status: str,
        statuses: tuple[str, ...],
        status_label: str,
        digest_label: str,
        digest: str,
    ) -> HandoffFact:
        """Validate persisted run facts, then append one immutable fact event."""
        require_text("work_item_id", work_item_id)
        require_text("run_id", run_id)
        validated_sha = validate_hex("head_sha", head_sha, 40)
        validated_digest = validate_hex(digest_label, digest, 64)
        if status not in statuses:
            raise ControlPlaneError(f"unknown {status_label}: {status}")
        with self._transaction() as conn:
            self._require_work_item(conn, work_item_id)
            self._require_succeeded_run(conn, run_id, work_item_id, validated_sha)
            artifact_kind, artifact_label = HANDOFF_FACT_ARTIFACTS[kind]
            artifact_problem = self._handoff_artifact_problem(
                conn, run_id, artifact_kind, artifact_label, validated_digest
            )
            if artifact_problem is not None:
                raise HandoffConflict("fact refused: " + artifact_problem)
            recorded_at = to_iso(utc_now())
            event_id = self._append_event(
                conn,
                kind,
                f"work_item:{work_item_id}",
                {
                    "kind": kind,
                    "run_id": run_id,
                    "head_sha": validated_sha,
                    "status": status,
                    "digest": validated_digest,
                    "recorded_at": recorded_at,
                },
            )
        return HandoffFact(
            kind=kind,
            event_id=event_id,
            work_item_id=work_item_id,
            run_id=run_id,
            head_sha=validated_sha,
            status=status,
            digest=validated_digest,
            recorded_at=recorded_at,
        )

    def _require_work_item(self, conn: sqlite3.Connection, work_item_id: str) -> str:
        row = conn.execute(
            "SELECT state FROM work_items WHERE id = ?", (work_item_id,)
        ).fetchone()
        if row is None:
            raise UnknownRecord(f"work item {work_item_id} does not exist")
        return str(row["state"])

    def _require_succeeded_run(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        work_item_id: str,
        head_sha: str,
    ) -> None:
        row = conn.execute(
            "SELECT work_item_id, status, head_sha FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise UnknownRecord(f"run {run_id} does not exist")
        if str(row["work_item_id"]) != work_item_id:
            raise HandoffConflict(f"run {run_id} belongs to another work item")
        status = str(row["status"])
        if status != "succeeded":
            raise HandoffConflict(f"run {run_id} is {status}, not succeeded")
        if str(row["head_sha"]) != head_sha:
            raise HandoffConflict(f"run {run_id} finished at a different head SHA")

    def _fact_run_problem(
        self,
        conn: sqlite3.Connection,
        payload: Mapping[str, Any],
        work_item_id: str,
        head_sha: str,
        label: str,
    ) -> str | None:
        run_id = payload.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            return f"the recorded {label} fact is not bound to a run"
        row = conn.execute(
            "SELECT work_item_id, status, head_sha FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            return f"the recorded {label} fact names a missing run"
        if str(row["work_item_id"]) != work_item_id:
            return f"the recorded {label} run belongs to another work item"
        status = str(row["status"])
        if status != "succeeded":
            return f"the recorded {label} run is {status}, not succeeded"
        if str(row["head_sha"]) != head_sha:
            return f"the recorded {label} run finished at another head SHA"
        return None

    def _handoff_artifact_problem(
        self,
        conn: sqlite3.Connection,
        run_id: Any,
        artifact_kind: str,
        artifact_label: str,
        digest: Any,
    ) -> str | None:
        """Return why a recorded fact lacks its run artifact binding, or None."""
        if not isinstance(run_id, str) or not run_id:
            return "is not bound to a run"
        if not isinstance(digest, str) or not _DIGEST_PATTERN.match(digest):
            return f"has no 64-hex {artifact_label} digest"
        row = conn.execute(
            "SELECT kind FROM run_artifacts"
            " WHERE run_id = ? AND label = ? AND sha256 = ?",
            (run_id, artifact_label, digest),
        ).fetchone()
        if row is None:
            return (
                f"has no run artifact {artifact_label!r} with the same digest"
            )
        if str(row["kind"]) != artifact_kind:
            return (
                f"names run artifact {artifact_label!r} of kind {row['kind']},"
                f" not {artifact_kind}"
            )
        return None

    def _handoff_fact_problems(
        self,
        conn: sqlite3.Connection,
        work_item_id: str,
        head_sha: str,
        packet_digest: str,
        *,
        before_event_id: int | None = None,
    ) -> list[str]:
        """Return every reason the persisted facts cannot authorize a marker.

        The caller-supplied HandoffChecks are only a precheck. This reads the
        append-only verification, Review and Acceptance Packet facts, the run
        rows they point at, and the run artifact each fact must be bound to; a
        caller cannot talk its way past it, and a fact written by an older API
        without the artifact binding fails closed.
        """
        reasons: list[str] = []
        expectations = (
            ("verification", VERIFICATION_EVENT_KIND, "passed", None),
            ("review", REVIEW_EVENT_KIND, "accepted", None),
            ("acceptance packet", ACCEPTANCE_PACKET_EVENT_KIND, "accepted", packet_digest),
        )
        for label, kind, expected_status, expected_digest in expectations:
            if before_event_id is None:
                row = conn.execute(
                    "SELECT payload_json FROM events WHERE kind = ? AND subject = ?"
                    " ORDER BY id DESC LIMIT 1",
                    (kind, f"work_item:{work_item_id}"),
                ).fetchone()
            else:
                # A marker is judged against the facts that existed when it was
                # written.  Facts appended later describe a later candidate and
                # cannot retroactively invalidate an append-only marker; a
                # lifecycle event or a dead claim retires it instead.
                row = conn.execute(
                    "SELECT payload_json FROM events WHERE kind = ? AND subject = ?"
                    " AND id < ? ORDER BY id DESC LIMIT 1",
                    (kind, f"work_item:{work_item_id}", before_event_id),
                ).fetchone()
            if row is None:
                reasons.append(f"the work item has no recorded {label} fact")
                continue
            payload = json.loads(row["payload_json"])
            if payload.get("head_sha") != head_sha:
                reasons.append(f"the recorded {label} fact is bound to another head SHA")
                continue
            if payload.get("status") != expected_status:
                reasons.append(
                    f"the recorded {label} fact is {payload.get('status')},"
                    f" not {expected_status}"
                )
                continue
            if expected_digest is not None and payload.get("digest") != expected_digest:
                reasons.append(
                    f"the recorded {label} fact is bound to another packet digest"
                )
                continue
            run_problem = self._fact_run_problem(
                conn, payload, work_item_id, head_sha, label
            )
            if run_problem is not None:
                reasons.append(run_problem)
                continue
            artifact_kind, artifact_label = HANDOFF_FACT_ARTIFACTS[kind]
            artifact_problem = self._handoff_artifact_problem(
                conn,
                payload.get("run_id"),
                artifact_kind,
                artifact_label,
                payload.get("digest"),
            )
            if artifact_problem is not None:
                reasons.append(f"the recorded {label} fact {artifact_problem}")
        return reasons

    def _require_handoff_facts(
        self,
        conn: sqlite3.Connection,
        work_item_id: str,
        head_sha: str,
        packet_digest: str,
    ) -> None:
        """Fail closed unless persisted facts bind this head to all four gates."""
        reasons = self._handoff_fact_problems(
            conn, work_item_id, head_sha, packet_digest
        )
        if reasons:
            raise HandoffConflict("handoff refused: " + "; ".join(reasons))

    def _active_claim_row(
        self, conn: sqlite3.Connection, work_item_id: str
    ) -> sqlite3.Row | None:
        """Return the live claim that owns this work item, if any."""
        return conn.execute(
            "SELECT * FROM claims WHERE work_item_id = ? AND state = 'active'"
            " ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (work_item_id,),
        ).fetchone()

    def _latest_claim_row(
        self, conn: sqlite3.Connection, work_item_id: str
    ) -> sqlite3.Row | None:
        """Return the newest claim ever recorded for this work item."""
        return conn.execute(
            "SELECT * FROM claims WHERE work_item_id = ?"
            " ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (work_item_id,),
        ).fetchone()

    def _handoff_claim_problem(
        self, conn: sqlite3.Connection, payload: Mapping[str, Any]
    ) -> str | None:
        """Return why a marker's claim no longer authorizes it, or None."""
        claim_id = payload.get("claim_id")
        if claim_id is None:
            return None
        if not isinstance(claim_id, str) or not claim_id:
            return "the handoff marker names an invalid claim"
        row = conn.execute(
            "SELECT state, lease_expires_at FROM claims WHERE id = ?", (claim_id,)
        ).fetchone()
        if row is None:
            return f"the handoff marker is bound to a missing claim {claim_id}"
        state = str(row["state"])
        if state != "active":
            return f"the handoff marker claim {claim_id} is {state}"
        if utc_now() >= from_iso(str(row["lease_expires_at"])):
            return f"the handoff marker claim {claim_id} lease expired"
        return None

    def _handoff_invalidated(
        self,
        conn: sqlite3.Connection,
        work_item_id: str,
        rows: list[sqlite3.Row],
    ) -> bool:
        """A later work-item lifecycle event retires the newest handoff marker."""
        last_id = int(rows[-1]["id"])
        placeholders = ", ".join("?" for _ in WORK_ITEM_STATE_EVENT_KINDS)
        row = conn.execute(
            "SELECT id FROM events WHERE subject = ? AND id > ?"
            f" AND kind IN ({placeholders}) ORDER BY id DESC LIMIT 1",
            (f"work_item:{work_item_id}", last_id, *WORK_ITEM_STATE_EVENT_KINDS),
        ).fetchone()
        return row is not None

    def mark_ready_for_acceptance(
        self,
        work_item_id: str,
        *,
        pr_url: str,
        head_sha: str,
        packet_digest: str,
    ) -> HandoffRecord:
        """Record the READY_FOR_ACCEPTANCE marker for one work item.

        The marker states that a draft pull request head and the matching
        acceptance packet are ready for human acceptance. It grants no merge,
        deploy, credential or order capability.

        This is the single public write entry. Before appending anything it
        re-reads the persisted verification, Review and Acceptance Packet facts
        and the succeeded run rows they point at, so the caller-supplied status
        strings are never sufficient. The marker is versioned: a lifecycle
        event after the previous marker retires it and a new marker supersedes
        it. Repeated identical facts without an intervening lifecycle event
        replay the same record; different facts without a lifecycle event fail
        closed instead of rewriting history.
        """
        require_text("work_item_id", work_item_id)
        validated_url = validate_pr_url(pr_url)
        validated_sha = validate_hex("head_sha", head_sha, 40)
        validated_digest = validate_hex("packet_digest", packet_digest, 64)
        with self._transaction() as conn:
            state = self._require_work_item(conn, work_item_id)
            if state not in HANDOFF_STATES:
                raise HandoffConflict(
                    f"work item {work_item_id} is {state}; the acceptance marker"
                    f" requires one of {', '.join(HANDOFF_STATES)}"
                )
            self._require_handoff_facts(
                conn, work_item_id, validated_sha, validated_digest
            )
            claim = self._active_claim_row(conn, work_item_id)
            if claim is None:
                lapsed = self._latest_claim_row(conn, work_item_id)
                if lapsed is not None:
                    raise HandoffConflict(
                        f"claim {lapsed['id']} is {lapsed['state']}; the acceptance"
                        " marker needs a live claim"
                    )
            claim_id: str | None = None
            if claim is not None:
                if utc_now() >= from_iso(str(claim["lease_expires_at"])):
                    raise HandoffConflict(
                        f"claim {claim['id']} lease expired; the acceptance marker"
                        " needs a live claim"
                    )
                claim_id = str(claim["id"])
            existing = read_handoff_rows(conn, work_item_id)
            stale = bool(existing) and (
                self._handoff_invalidated(conn, work_item_id, existing)
                or self._handoff_claim_problem(
                    conn, json.loads(existing[-1]["payload_json"])
                )
                is not None
            )
            if existing and not stale:
                previous = build_handoff_record(work_item_id, existing[-1])
                if (
                    previous.pr_url == validated_url
                    and previous.head_sha == validated_sha
                    and previous.packet_digest == validated_digest
                ):
                    return previous
                raise HandoffConflict(
                    f"work item {work_item_id} is already marked ready for"
                    " acceptance with a different pull request head or packet"
                )
            version = len(existing) + 1
            marked_at = to_iso(utc_now())
            payload: dict[str, Any] = {
                "marker": READY_FOR_ACCEPTANCE,
                "pr_url": validated_url,
                "head_sha": validated_sha,
                "packet_digest": validated_digest,
                "marked_at": marked_at,
                "version": version,
            }
            if claim_id is not None:
                payload["claim_id"] = claim_id
            if existing:
                payload["supersedes"] = str(int(existing[-1]["id"]))
            self._append_event(
                conn, HANDOFF_EVENT_KIND, f"work_item:{work_item_id}", payload
            )
        return HandoffRecord(
            work_item_id=work_item_id,
            pr_url=validated_url,
            head_sha=validated_sha,
            packet_digest=validated_digest,
            marked_at=marked_at,
            version=version,
            supersedes=payload.get("supersedes"),
        )

    def handoff_record(self, work_item_id: str) -> HandoffRecord | None:
        """Return the newest still-valid READY_FOR_ACCEPTANCE marker, or None."""
        require_text("work_item_id", work_item_id)
        self._row("SELECT id FROM work_items WHERE id = ?", (work_item_id,))
        rows = read_handoff_rows(self._conn, work_item_id)
        if not rows:
            return None
        if self._handoff_invalidated(self._conn, work_item_id, rows):
            return None
        payload = json.loads(rows[-1]["payload_json"])
        if self._handoff_claim_problem(self._conn, payload) is not None:
            return None
        record = build_handoff_record(work_item_id, rows[-1])
        if self._handoff_fact_problems(
            self._conn,
            work_item_id,
            record.head_sha,
            record.packet_digest,
            before_event_id=int(rows[-1]["id"]),
        ):
            return None
        return record


__all__ = [
    "AUTHORIZED_CLOSURE_REQUESTER_KINDS",
    "CLOSURE_OPERATION_KIND",
    "CLOSURE_OPERATION_KINDS",
    "LOCAL_CLOSE_OPERATION_KIND",
    "LOCAL_REOPEN_OPERATION_KIND",
    "OPERATION_TOKEN_PATTERN",
    "REOPEN_OPERATION_KIND",
    "REOPEN_OPERATION_KINDS",
    "ClaimRecord",
    "ClosureEvent",
    "ClosureRequester",
    "WorkItemPolicy",
    "ControlStore",
    "ControllerInstance",
    "WORKTREE_EVENT_KINDS",
    "WORKTREE_INTENT_KINDS",
    "OperationRecord",
    "RUN_ARTIFACT_KINDS",
    "RUN_PERMISSIONS",
    "RUN_PHASES",
    "RUN_STATUSES",
    "RUN_TERMINAL_STATES",
    "RunArtifact",
    "RunDetail",
    "RunRecord",
    "RunTransition",
    "REQUESTER_KINDS",
    "ACCEPTANCE_PACKET_EVENT_KIND",
    "HANDOFF_EVENT_KIND",
    "HANDOFF_FACT_ARTIFACTS",
    "HANDOFF_FACT_EVENT_KINDS",
    "HANDOFF_PACKET_STATUSES",
    "HANDOFF_REVIEW_STATUSES",
    "HANDOFF_STATES",
    "HANDOFF_VERIFICATION_OUTCOMES",
    "HandoffFact",
    "HandoffRecord",
    "READY_FOR_ACCEPTANCE",
    "REVIEW_EVENT_KIND",
    "VERIFICATION_EVENT_KIND",
    "SCHEMA_VERSION",
    "WorktreeFacts",
    "WORK_ITEM_STATES",
    "WORK_ITEM_TRANSITIONS",
    "canonical_payload",
    "closure_evidence_payload",
    "closure_operation_digest",
    "closure_operation_payload",
    "closure_operation_prefix",
    "operation_key_token",
    "payload_digest",
    "reopen_operation_digest",
    "reopen_operation_payload",
    "reopen_operation_prefix",
    "resolve_database_path",
]

# -- acceptance handoff (E1 evidence 12) ---------------------------------

READY_FOR_ACCEPTANCE = "READY_FOR_ACCEPTANCE"
HANDOFF_EVENT_KIND = "work_item.ready_for_acceptance"
VERIFICATION_EVENT_KIND = "work_item.verification_recorded"
REVIEW_EVENT_KIND = "work_item.review_recorded"
ACCEPTANCE_PACKET_EVENT_KIND = "work_item.acceptance_packet_recorded"
HANDOFF_FACT_EVENT_KINDS = (
    VERIFICATION_EVENT_KIND,
    REVIEW_EVENT_KIND,
    ACCEPTANCE_PACKET_EVENT_KIND,
)
HANDOFF_STATES = ("VALIDATING", "RESOLVED")
HANDOFF_VERIFICATION_OUTCOMES = ("passed", "failed", "unavailable")
HANDOFF_REVIEW_STATUSES = ("accepted", "rejected", "unavailable", "invalid")
HANDOFF_PACKET_STATUSES = ("accepted", "rejected")

# Every recorded handoff fact must also exist as a run artifact with the fixed
# kind and label below and the same sha256 digest.  Older facts written without
# that artifact binding stay readable as events but never authorize a marker.
HANDOFF_FACT_ARTIFACTS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        VERIFICATION_EVENT_KIND: ("receipt", "verification-receipt"),
        REVIEW_EVENT_KIND: ("report", "review-report"),
        ACCEPTANCE_PACKET_EVENT_KIND: ("report", "acceptance-packet"),
    }
)

_PR_URL_PATTERN = re.compile(
    r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*$"
)
_HEX_PATTERN = re.compile(r"^[0-9a-f]+$")


@dataclass(frozen=True)
class HandoffFact:
    """One append-only handoff evidence fact bound to a persisted run head."""

    kind: str
    event_id: int
    work_item_id: str
    run_id: str
    head_sha: str
    status: str
    digest: str
    recorded_at: str


@dataclass(frozen=True)
class HandoffRecord:
    """One recorded READY_FOR_ACCEPTANCE handoff marker."""

    work_item_id: str
    pr_url: str
    head_sha: str
    packet_digest: str
    marked_at: str
    version: int = 1
    supersedes: str | None = None


def validate_pr_url(value: Any) -> str:
    """Return a canonical GitHub pull request URL or raise."""
    if not isinstance(value, str) or not _PR_URL_PATTERN.match(value):
        raise ControlPlaneError(
            "the handoff pull request must be an https://github.com/<owner>/<repo>/pull/<n> URL"
        )
    return value


def validate_hex(label: str, value: Any, length: int) -> str:
    """Return a lowercase hex string of exactly length, or raise."""
    if (
        not isinstance(value, str)
        or len(value) != length
        or not _HEX_PATTERN.match(value)
    ):
        raise ControlPlaneError(
            f"{label} must be exactly {length} lowercase hexadecimal characters"
        )
    return value


def read_handoff_rows(
    conn: sqlite3.Connection, work_item_id: str
) -> list[sqlite3.Row]:
    """Return the append-only handoff events for one work item."""
    return conn.execute(
        "SELECT id, at, payload_json FROM events WHERE kind = ? AND subject = ?"
        " ORDER BY id",
        (HANDOFF_EVENT_KIND, f"work_item:{work_item_id}"),
    ).fetchall()


def build_handoff_record(work_item_id: str, row: sqlite3.Row) -> HandoffRecord:
    """Rebuild the marker from its immutable event payload."""
    payload = json.loads(row["payload_json"])
    version = payload.get("version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ControlPlaneError("the handoff marker has an invalid version")
    supersedes = payload.get("supersedes")
    if supersedes is not None and not isinstance(supersedes, str):
        raise ControlPlaneError("the handoff marker has an invalid supersedes link")
    return HandoffRecord(
        work_item_id=work_item_id,
        pr_url=str(payload["pr_url"]),
        head_sha=str(payload["head_sha"]),
        packet_digest=str(payload["packet_digest"]),
        marked_at=str(payload["marked_at"]),
        version=version,
        supersedes=supersedes,
    )
