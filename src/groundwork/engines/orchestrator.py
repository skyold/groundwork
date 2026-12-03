"""Engine orchestration on top of the control-plane run record (E1 evidence 4).

The orchestrator is the only place where an engine touches the control plane:
it starts a run bound to the work item, claim and base SHA, records the
`implementing` phase, executes the engine, records every artifact by content
hash and finishes the run with the classified outcome and head SHA.

It never records `succeeded` unless the engine returned a succeeded result with
a head SHA, and it never rewrites an earlier run: a takeover starts a new run
that points at the previous one. The takeover source is internal metadata that
only `take_over` may supply after it verified the previous run, and it is
validated before the first database write. An exception the engine did not
classify as an `EngineError` finishes the run as `crashed` and is re-raised, so
a programming error is never swallowed into a success and never leaves a run
"running".

A run also has to fit inside the remaining claim lease. The orchestrator asks
for at least the run timeout plus a recovery margin; a shorter lease would let
a successor take the claim over while the engine is still writing the same
worktree, so the run is refused before `start_run` writes anything. The check
uses an injectable clock so the boundary is deterministic in tests.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from ..control_plane import (
    ClaimConflict,
    ClaimExpired,
    ClaimRecord,
    ControlPlaneError,
    ControlStore,
    RunDetail,
    UnknownRecord,
)
from .contract import (
    CancelToken,
    Engine,
    EngineArtifact,
    EngineCancelled,
    EngineError,
    EngineRequest,
    EngineResult,
    EngineTimeout,
    InvalidEngineResult,
)


#: The run timeout must leave room for the engine to stop and restore the
#: worktree after a timeout before the claim can be taken over.
LEASE_RECOVERY_MARGIN_SECONDS = 30.0


def _lease_deadline(lease_expires_at: str) -> datetime | None:
    """Parse a stored lease timestamp; an unparseable lease is not trusted."""
    try:
        expires = datetime.fromisoformat(lease_expires_at)
    except (TypeError, ValueError):
        return None
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires


def _takeover_artifacts(takeover_from: str | None) -> list[EngineArtifact]:
    """Shape the internal takeover metadata before any database write."""
    if takeover_from is None:
        return []
    if not isinstance(takeover_from, str) or not takeover_from.strip():
        raise ControlPlaneError(
            "a takeover source must be the non-empty id of the previous run"
        )
    return [
        EngineArtifact(
            label="takeover.from", kind="other", data=takeover_from.encode("utf-8")
        )
    ]


class EngineOrchestrator:
    """Runs engines and records their attempts in the control plane."""

    def __init__(
        self,
        store: ControlStore,
        *,
        agent_role: str = "implementation",
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(store, ControlStore):
            raise TypeError("store must be a ControlStore")
        if not isinstance(agent_role, str) or not agent_role.strip():
            raise ValueError("agent_role must be a non-empty string")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self._store = store
        self._agent_role = agent_role
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _now(self) -> datetime:
        now = self._clock()
        if not isinstance(now, datetime):
            raise TypeError("clock must return a datetime")
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now

    def execute(
        self,
        request: EngineRequest,
        engine: Engine,
        *,
        claim_id: str | None = None,
        issue_ref: str | None = None,
        cancel: CancelToken | None = None,
    ) -> RunDetail:
        """A development run: it writes only for the run its active claim names.

        The takeover source is deliberately not part of this public signature;
        only `take_over` may name one, after it has verified the previous run.
        """
        if not isinstance(request, EngineRequest):
            raise TypeError("request must be an EngineRequest")
        if not isinstance(claim_id, str) or not claim_id.strip():
            raise ControlPlaneError(
                "a development run requires an active claim;"
                " use execute_read_only for a run that does not write"
            )
        self._assert_authorized_worktree(claim_id, request)
        return self._run(
            request,
            engine,
            claim_id=claim_id,
            issue_ref=issue_ref,
            cancel=cancel,
        )

    def execute_read_only(
        self,
        request: EngineRequest,
        engine: Engine,
        *,
        issue_ref: str | None = None,
        cancel: CancelToken | None = None,
    ) -> RunDetail:
        """A run without a claim: it may not ask for worktree writes."""
        if not isinstance(request, EngineRequest):
            raise TypeError("request must be an EngineRequest")
        if "write_worktree" in request.permissions:
            raise ControlPlaneError(
                "a read-only run must not request the 'write_worktree' permission"
            )
        return self._run(
            request,
            engine,
            claim_id=None,
            issue_ref=issue_ref,
            cancel=cancel,
        )

    def _run(
        self,
        request: EngineRequest,
        engine: Engine,
        *,
        claim_id: str | None,
        issue_ref: str | None,
        cancel: CancelToken | None,
        takeover_from: str | None = None,
    ) -> RunDetail:
        # Validate and shape every recorded value before start_run: a bad value
        # must fail with no run row, not leave a run permanently "running".
        engine_name, engine_version = _engine_identity(engine)
        artifacts = _takeover_artifacts(takeover_from)
        run_id = request.run_id
        self._store.start_run(
            run_id,
            work_item_id=request.work_item_id,
            claim_id=claim_id,
            issue_ref=issue_ref,
            agent_role=self._agent_role,
            engine_name=engine_name,
            engine_version=engine_version,
            model_identity=request.model_identity,
            role_package_version=request.role_package_version,
            toolset_version=request.toolset_version,
            prompt_digest=request.prompt_digest,
            allowed_permissions=request.permissions,
            base_sha=request.base_sha,
        )
        finished = False
        try:
            self._store.record_run_transition(run_id, state="implementing")
            outcome, head_sha, result_artifacts, detail = _execute_engine(
                engine, request, cancel
            )
            artifacts.extend(result_artifacts)
            if detail:
                artifacts.append(
                    EngineArtifact(
                        label="engine.detail", kind="report",
                        data=detail.encode("utf-8"),
                    )
                )
            for artifact in artifacts:
                self._store.record_run_artifact(
                    run_id,
                    label=artifact.label,
                    kind=artifact.kind,
                    sha256=artifact.sha256,
                )
            self._store.finish_run(run_id, status=outcome, head_sha=head_sha)
            finished = True
        finally:
            if not finished:
                # An engine bug: record a truthful terminal state, then re-raise.
                self._store.finish_run(run_id, status="crashed")
        return self._store.run_record(run_id)

    def _assert_authorized_worktree(
        self, claim_id: str, request: EngineRequest
    ) -> None:
        """A run may only write in the worktree its active claim was granted."""
        claim = self._store.get_claim(claim_id)
        if claim.state != "active":
            raise ClaimConflict(f"claim {claim_id} is {claim.state}, not active")
        if claim.run_id != request.run_id:
            raise ClaimConflict(
                f"claim {claim_id} belongs to run {claim.run_id},"
                f" not the requested run {request.run_id}"
            )
        if claim.work_item_id != request.work_item_id:
            raise ClaimConflict(f"claim {claim_id} belongs to another work item")
        self._store.work_item_state(request.work_item_id)
        if claim.base_sha != request.base_sha:
            raise ClaimConflict(
                "the request base SHA differs from the base SHA on the claim"
            )
        self._assert_lease_covers(claim, request)
        recorded = Path(claim.worktree).resolve()
        requested = Path(request.worktree).resolve()
        if recorded != requested:
            raise ControlPlaneError(
                f"the claim authorizes the worktree {recorded}, not {requested}"
            )

    def _assert_lease_covers(
        self, claim: ClaimRecord, request: EngineRequest
    ) -> None:
        """A run must finish before a successor may take the claim over."""
        now = self._now()
        expires = _lease_deadline(claim.lease_expires_at)
        required = request.timeout_seconds + LEASE_RECOVERY_MARGIN_SECONDS
        if expires is None or expires <= now:
            raise ClaimExpired(f"claim {claim.id} lease expired")
        remaining = (expires - now).total_seconds()
        if remaining < required:
            raise ClaimExpired(
                f"claim {claim.id} has {remaining:g}s of lease left but run"
                f" {request.run_id} needs {required:g}s (a"
                f" {request.timeout_seconds:g}s timeout plus the"
                f" {LEASE_RECOVERY_MARGIN_SECONDS:g}s recovery margin); the engine"
                " would still be writing when a successor could take over"
            )

    def take_over(
        self,
        previous_run_id: str,
        request: EngineRequest,
        engine: Engine,
        *,
        claim_id: str | None = None,
        issue_ref: str | None = None,
        cancel: CancelToken | None = None,
    ) -> RunDetail:
        if not isinstance(previous_run_id, str) or not previous_run_id.strip():
            raise ControlPlaneError(
                "a takeover requires the non-empty id of the previous run"
            )
        if not isinstance(claim_id, str) or not claim_id.strip():
            raise ControlPlaneError(
                "a takeover requires an active claim;"
                " use execute_read_only for a run that does not write"
            )
        try:
            previous = self._store.run_record(previous_run_id).run
        except UnknownRecord as exc:
            raise ControlPlaneError(f"run {previous_run_id} does not exist") from exc
        if previous.work_item_id != request.work_item_id:
            raise ControlPlaneError(
                "a takeover must target the same work item as the previous run"
            )
        if previous.status == "running":
            raise ControlPlaneError(
                "a takeover requires a finished previous run;"
                f" run {previous_run_id} is still running"
            )
        if previous.base_sha != request.base_sha:
            raise ControlPlaneError("a takeover must use the base SHA of the previous run")
        self._assert_authorized_worktree(claim_id, request)
        return self._run(
            request,
            engine,
            claim_id=claim_id,
            issue_ref=issue_ref,
            cancel=cancel,
            takeover_from=previous_run_id,
        )


def _engine_identity(engine: Engine) -> tuple[str, str]:
    name = getattr(engine, "engine_name", None)
    version = getattr(engine, "engine_version", None)
    if not isinstance(name, str) or not name.strip():
        raise InvalidEngineResult("engine_name must be a non-empty string")
    if not isinstance(version, str) or not version.strip():
        raise InvalidEngineResult("engine_version must be a non-empty string")
    return name, version


def _execute_engine(
    engine: Engine, request: EngineRequest, cancel: CancelToken | None
) -> tuple[str, str | None, tuple[EngineArtifact, ...], str]:
    """Return (outcome, head_sha, artifacts, detail); failure never becomes success."""
    def failed(
        status: str, exc: EngineError
    ) -> tuple[str, str | None, tuple[EngineArtifact, ...], str]:
        return status, None, tuple(exc.artifacts), str(exc)

    try:
        result = engine.execute(request, cancel=cancel)
    except EngineTimeout as exc:
        return failed("timed_out", exc)
    except EngineCancelled as exc:
        return failed("cancelled", exc)
    except EngineError as exc:
        return failed("crashed", exc)
    if not isinstance(result, EngineResult):
        return "crashed", None, (), "the engine did not return an EngineResult"
    return result.outcome, result.head_sha, result.artifacts, result.detail
