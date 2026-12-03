"""Execution-engine contract for the local controller (E1 evidence 4, Issue #42).

An engine turns a bounded request (work item, base SHA, worktree, timeout,
permissions) into one outcome plus artifacts. The contract makes "the engine
performed the change" auditable: the orchestrator records the engine identity,
the request digest and every artifact in the control plane, and a different
engine can take over the same work item without changing the record shape.
Artifacts are recorded by SHA-256 only; the contract carries no secrets.
"""

from __future__ import annotations

import hashlib
import math
import re
import threading

from ..control_plane import (
    RUN_ARTIFACT_KINDS,
    RUN_PERMISSIONS,
    RUN_TERMINAL_STATES,
    ControlPlaneError,
)

#: Engine outcomes are exactly the terminal run statuses of the control plane.
ENGINE_OUTCOMES = RUN_TERMINAL_STATES

_MAX_DETAIL = 4096


class EngineError(ControlPlaneError):
    """Base class for deterministic engine failures.

    An engine that fails after producing artifacts attaches them here so the
    orchestrator can preserve evidence instead of losing it with the exception.
    """

    def __init__(self, message: str, artifacts: tuple[EngineArtifact, ...] = ()) -> None:
        super().__init__(message)
        self.artifacts = artifacts


class EngineTimeout(EngineError):
    """The engine exceeded the timeout allowed by the request."""


class EngineCancelled(EngineError):
    """The caller cancelled the engine through a cancel token."""


class EngineCrashed(EngineError):
    """The engine failed in a way it did not classify."""


class InvalidEngineResult(EngineError):
    """An engine returned a result that violates the contract."""


class CancelToken:
    """Cooperative cancellation flag shared between caller and engine."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()


_MAX_IDENTITY = 200


def _require_identity(label: str, value: object) -> str:
    """A versioned identity string: non-blank and bounded."""
    if not isinstance(value, str) or not value.strip():
        raise InvalidEngineResult(f"{label} must be a non-empty string")
    if len(value) > _MAX_IDENTITY:
        raise InvalidEngineResult(
            f"{label} must be at most {_MAX_IDENTITY} characters"
        )
    return value


def _require_hex(label: str, value: object, length: int) -> str:
    if not isinstance(value, str) or len(value) != length:
        raise InvalidEngineResult(f"{label} must be {length} lowercase hex characters")
    if re.fullmatch(r"[0-9a-f]+", value) is None:
        raise InvalidEngineResult(f"{label} must be {length} lowercase hex characters")
    return value


class EngineArtifact:
    """One artifact produced by an engine, addressed by content hash."""

    __slots__ = ("label", "kind", "data")

    def __init__(self, *, label: str, kind: str, data: bytes) -> None:
        if not isinstance(label, str) or not label.strip():
            raise InvalidEngineResult("artifact label must be a non-empty string")
        if kind not in RUN_ARTIFACT_KINDS:
            raise InvalidEngineResult(f"artifact kind {kind!r} is not supported")
        if not isinstance(data, bytes):
            raise InvalidEngineResult("artifact data must be bytes")
        self.label = label
        self.kind = kind
        self.data = data

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    def __eq__(self, other: object) -> bool:
        return isinstance(other, EngineArtifact) and (
            self.label, self.kind, self.data
        ) == (other.label, other.kind, other.data)

    def __hash__(self) -> int:
        return hash((self.label, self.kind, self.sha256))


class EngineRequest:
    """Everything an engine is allowed to know about the work item.

    Besides the work item, base SHA, worktree, timeout and permissions it carries
    the run identity the caller already bound to its claim, and the versioned
    execution identity the control plane records for the run: `model_identity`,
    `role_package_version` and `toolset_version`. The orchestrator never
    invents a run id: it starts exactly `run_id`, so the row and the claim name
    the same execution, and it copies the identities into `start_run`.
    """

    __slots__ = (
        "run_id",
        "work_item_id",
        "base_sha",
        "worktree",
        "timeout_seconds",
        "permissions",
        "model_identity",
        "role_package_version",
        "toolset_version",
        "prompt_digest",
    )

    def __init__(
        self,
        *,
        run_id: str,
        work_item_id: str,
        base_sha: str,
        worktree: str,
        timeout_seconds: float,
        permissions: tuple[str, ...],
        model_identity: str,
        role_package_version: str,
        toolset_version: str,
        prompt_digest: str,
    ) -> None:
        if not isinstance(work_item_id, str) or not work_item_id.strip():
            raise InvalidEngineResult("work_item_id must be a non-empty string")
        _require_hex("base_sha", base_sha, 40)
        if not isinstance(worktree, str) or not worktree.strip():
            raise InvalidEngineResult("worktree must be a non-empty path string")
        if isinstance(timeout_seconds, bool) or not isinstance(
            timeout_seconds, (int, float)
        ):
            raise InvalidEngineResult("timeout_seconds must be a number")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise InvalidEngineResult("timeout_seconds must be finite and positive")
        if not isinstance(permissions, tuple) or not permissions:
            raise InvalidEngineResult("permissions must be a non-empty tuple")
        if len(set(permissions)) != len(permissions):
            raise InvalidEngineResult("permissions must not repeat")
        for permission in permissions:
            if permission not in RUN_PERMISSIONS:
                raise InvalidEngineResult(f"permission {permission!r} is not supported")
        if "none" in permissions and len(permissions) > 1:
            raise InvalidEngineResult(
                "the 'none' permission cannot be combined with another permission"
            )
        _require_identity("run_id", run_id)
        _require_identity("model_identity", model_identity)
        _require_identity("role_package_version", role_package_version)
        _require_identity("toolset_version", toolset_version)
        _require_hex("prompt_digest", prompt_digest, 64)
        self.run_id = run_id
        self.work_item_id = work_item_id
        self.base_sha = base_sha
        self.worktree = worktree
        self.timeout_seconds = float(timeout_seconds)
        self.permissions = permissions
        self.model_identity = model_identity
        self.role_package_version = role_package_version
        self.toolset_version = toolset_version
        self.prompt_digest = prompt_digest


class EngineResult:
    """The classified outcome of one engine execution."""

    __slots__ = ("outcome", "head_sha", "artifacts", "detail")

    def __init__(
        self,
        *,
        outcome: str,
        head_sha: str | None = None,
        artifacts: tuple[EngineArtifact, ...] = (),
        detail: str = "",
    ) -> None:
        if outcome not in ENGINE_OUTCOMES:
            raise InvalidEngineResult(f"outcome {outcome!r} is not supported")
        if head_sha is not None:
            _require_hex("head_sha", head_sha, 40)
        if outcome == "succeeded" and head_sha is None:
            raise InvalidEngineResult("a succeeded result must report head_sha")
        if not isinstance(artifacts, tuple) or not all(
            isinstance(item, EngineArtifact) for item in artifacts
        ):
            raise InvalidEngineResult("artifacts must be a tuple of EngineArtifact")
        if not isinstance(detail, str):
            raise InvalidEngineResult("detail must be a string")
        self.outcome = outcome
        self.head_sha = head_sha
        self.artifacts = artifacts
        self.detail = detail[:_MAX_DETAIL]


class Engine:
    """Structural protocol every execution engine implements."""

    engine_name: str
    engine_version: str

    def execute(
        self, request: EngineRequest, *, cancel: CancelToken | None = None
    ) -> EngineResult:  # pragma: no cover - protocol definition only
        raise NotImplementedError
