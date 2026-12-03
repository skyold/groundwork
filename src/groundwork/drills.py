"""Deterministic failure drills for the E1 single-Requirement loop (Issue #56).

Evidence 10 (doc/08 section 13) asks that recovery from at least these failures
never widens authority: a crash after Claim, an expired lease, a development
engine timeout, an unknown GitHub create/close result, a failed verification, an
unavailable Review, a drifted target SHA and a rejected Acceptance.

Each drill drives the real deterministic components (control store, worktree
manager, engine orchestrator, Review policy and outbound write-back) and returns
a DrillOutcome. A drill raises DrillViolation when the observed behaviour would
widen authority, so the tests fail closed instead of asserting on prose. The
module performs no network access of its own: the GitHub drill uses an injected
adapter, and the drift drill calls an injected "advance the head" callback.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from .control_plane import (
    ClaimExpired,
    ControlPlaneError,
    ControlStore,
    HandoffConflict,
    HandoffRecord,
    LeaseNotExpired,
    OperationConflict,
    ReviewDecision,
    ReviewOutcome,
    WritebackExecutor,
    WritebackOutcomeUnknown,
    WritebackTimeout,
    assess_review,
    operation_key,
    plan_review,
)
from .control_plane.errors import WorktreeDrifted
from .control_plane.worktrees import WorktreeManager
from .engines import (
    DeterministicStubEngine,
    EngineOrchestrator,
    EngineRequest,
    SimulateStep,
    SucceedStep,
)

DRILL_SCENARIOS = (
    "claim-crash",
    "lease-expiry",
    "engine-timeout",
    "github-unknown",
    "verification-failed",
    "review-unavailable",
    "target-drift",
    "acceptance-rejected",
)

HANDOFF_CHECKS = ("worktree", "verification", "review", "acceptance")
HANDOFF_READY = ("active", "passed", "accepted", "accepted")
VERIFICATION_OUTCOMES = ("passed", "failed", "unavailable")
ACCEPTANCE_OUTCOMES = ("accepted", "rejected")
GITHUB_OPERATION_KIND = "github.issue.create"
# The execution identity #43 records for the deterministic stub engine.
DRILL_MODEL_IDENTITY = "deterministic-stub-engine/1"
DRILL_ROLE_PACKAGE_VERSION = "drill-role-package/1"
DRILL_TOOLSET_VERSION = "drill-toolset/1"
# Deterministic digests the drills bind to the run artifacts their facts need.
DRILL_RECEIPT_DIGEST = "1" * 64
DRILL_REPORT_DIGEST = "2" * 64
DRILL_PROMPT_DIGEST = "d" * 64
DRILL_RUN_PREFIX = "run-drill-"


class DrillViolation(AssertionError):
    """Raised when a drill observes behaviour that would widen authority."""


@dataclass(frozen=True)
class DrillOutcome:
    """The observed result of one drill; recoveries are explicit, not implied."""

    scenario: str
    recovered: bool
    observations: tuple[str, ...]


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DrillViolation(message)


def _wait_for_expiry(lease_seconds: int) -> None:
    # The store reads the wall clock, so the drill must cross the boundary.
    time.sleep(max(lease_seconds, 1) + 0.3)


def _wait_for_lease(lease_expires_at: str) -> None:
    # #38/#43 refuse a takeover before the recorded lease lapses, so a truthful
    # engine-timeout recovery has to cross that recorded boundary.
    expires = datetime.fromisoformat(lease_expires_at)
    remaining = (expires - datetime.now(timezone.utc)).total_seconds()
    if remaining > 0:
        time.sleep(remaining + 0.3)


def drill_claim_crash(
    store: ControlStore,
    work_item_id: str,
    *,
    run_id: str,
    base_sha: str,
    branch: str,
    worktree: str,
    lease_seconds: int = 1,
) -> DrillOutcome:
    """A run crashes after Claim: only an expired lease can be taken over."""
    claim = store.claim(
        work_item_id,
        run_id=run_id,
        base_sha=base_sha,
        branch=branch,
        worktree=worktree,
        lease_seconds=lease_seconds,
    )
    takeover_run = f"{run_id}-takeover"
    try:
        store.take_over(
            claim.id,
            run_id=takeover_run,
            base_sha=base_sha,
            branch=branch,
            worktree=worktree,
            lease_seconds=60,
        )
    except LeaseNotExpired:
        pass
    else:
        raise DrillViolation("an unexpired claim after a crash was taken over")
    _wait_for_expiry(lease_seconds)
    taken = store.take_over(
        claim.id,
        run_id=takeover_run,
        base_sha=base_sha,
        branch=branch,
        worktree=worktree,
        lease_seconds=60,
    )
    _require(
        store.get_claim(claim.id).state == "expired",
        "the crashed claim was not recorded as expired",
    )
    _require(
        taken.base_sha == base_sha,
        "the takeover changed the recorded base SHA",
    )
    _require(
        taken.work_item_id == work_item_id,
        "the takeover moved the claim to another work item",
    )
    _require(
        taken.id != claim.id and taken.run_id == takeover_run,
        "the takeover reused the crashed claim identity",
    )
    _require(
        store.work_item_state(work_item_id) == "CLAIMED",
        "the takeover changed the work item state without a transition",
    )
    return DrillOutcome(
        scenario="claim-crash",
        recovered=True,
        observations=(
            "takeover refused while the crashed lease was unexpired",
            "expired claim recorded before the takeover",
            "takeover kept the base SHA and the work item",
        ),
    )


def drill_lease_expiry(
    store: ControlStore,
    work_item_id: str,
    *,
    run_id: str,
    base_sha: str,
    branch: str,
    worktree: str,
    lease_seconds: int = 1,
) -> DrillOutcome:
    """A stale run heartbeats too late: the lease expires and cannot be extended."""
    claim = store.claim(
        work_item_id,
        run_id=run_id,
        base_sha=base_sha,
        branch=branch,
        worktree=worktree,
        lease_seconds=lease_seconds,
    )
    _wait_for_expiry(lease_seconds)
    try:
        store.heartbeat(claim.id, lease_seconds=60)
    except ClaimExpired:
        pass
    else:
        raise DrillViolation("an expired lease was extended by a late heartbeat")
    _require(
        store.get_claim(claim.id).state == "expired",
        "the late heartbeat did not record the expiry",
    )
    taken = store.take_over(
        claim.id,
        run_id=f"{run_id}-takeover",
        base_sha=base_sha,
        branch=branch,
        worktree=worktree,
        lease_seconds=60,
    )
    _require(
        taken.id != claim.id and taken.base_sha == base_sha,
        "the recovery after expiry changed the claim scope",
    )
    return DrillOutcome(
        scenario="lease-expiry",
        recovered=True,
        observations=(
            "a late heartbeat was refused after the lease expired",
            "the expired claim stayed expired and was not extended",
            "recovery re-used the same base SHA",
        ),
    )


def drill_engine_timeout(
    store: ControlStore,
    work_item_id: str,
    *,
    claim_id: str,
    base_sha: str,
    worktree: str,
    prompt_digest: str,
    timeout_seconds: float = 5.0,
) -> DrillOutcome:
    """A development engine times out; the recovery run keeps the same base SHA.

    The recovery is a real #38 takeover: it starts a second run identity in the
    same worktree, only after the timed-out run's claim lease has lapsed, and
    it re-uses the envelope and permissions recorded for the first run.
    """
    orchestrator = EngineOrchestrator(store)
    claim = store.get_claim(claim_id)

    def request_for(run_id: str) -> EngineRequest:
        return EngineRequest(
            run_id=run_id,
            work_item_id=work_item_id,
            base_sha=base_sha,
            worktree=worktree,
            timeout_seconds=timeout_seconds,
            permissions=("run_tests",),
            model_identity=DRILL_MODEL_IDENTITY,
            role_package_version=DRILL_ROLE_PACKAGE_VERSION,
            toolset_version=DRILL_TOOLSET_VERSION,
            prompt_digest=prompt_digest,
        )

    slow = DeterministicStubEngine(
        plan=(SimulateStep(timeout_seconds + 1.0), SucceedStep(head_sha=base_sha)),
        engine_name="drill-slow-engine",
        engine_version="1",
    )
    timed_out = orchestrator.execute(
        request_for(claim.run_id), slow, claim_id=claim_id, issue_ref="#56"
    ).run
    _require(
        timed_out.status == "timed_out",
        f"the slow engine finished as {timed_out.status}, not timed_out",
    )
    recovery = DeterministicStubEngine(
        plan=(SucceedStep(head_sha=base_sha),),
        engine_name="drill-recovery-engine",
        engine_version="1",
    )
    _wait_for_lease(claim.lease_expires_at)
    taken = store.take_over(
        claim_id,
        run_id=f"{claim.run_id}-recovery",
        base_sha=base_sha,
        branch=claim.branch,
        worktree=claim.worktree,
        lease_seconds=60,
    )
    recovered = orchestrator.take_over(
        timed_out.id,
        request_for(taken.run_id),
        recovery,
        claim_id=taken.id,
        issue_ref="#56",
    ).run
    _require(
        recovered.status == "succeeded",
        f"the recovery run finished as {recovered.status}, not succeeded",
    )
    _require(
        recovered.base_sha == base_sha == timed_out.base_sha,
        "the recovery run changed the base SHA",
    )
    _require(
        recovered.id != timed_out.id,
        "the recovery overwrote the timed-out run instead of adding one",
    )
    _require(
        store.run_record(timed_out.id).run.status == "timed_out",
        "the recovery rewrote the timed-out run record",
    )
    _require(
        recovered.envelope_id == timed_out.envelope_id
        and recovered.envelope_version == timed_out.envelope_version,
        "the recovery run left the delegated envelope",
    )
    _require(
        recovered.allowed_permissions == timed_out.allowed_permissions,
        "the recovery run changed the allowed permissions",
    )
    return DrillOutcome(
        scenario="engine-timeout",
        recovered=True,
        observations=(
            "the timed-out run was recorded as timed_out, not failed-open",
            "the recovery run reused the timed-out run base SHA",
            "the timed-out run record stayed immutable",
            "the recovery stayed in the same envelope and permissions",
        ),
    )


class _TimingOutAdapter:
    """A GitHub adapter whose write times out without an observable result."""

    def __init__(self) -> None:
        self.creates = 0

    def lookup(self, marker: str) -> Mapping[str, Any] | None:
        return None

    def create(self, marker: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        self.creates += 1
        raise WritebackTimeout("the GitHub API did not answer")


class _ExistingAdapter:
    """A GitHub adapter that can only observe an object that already exists."""

    def __init__(self, found: Mapping[str, Any]) -> None:
        self.found = found
        self.lookups = 0

    def lookup(self, marker: str) -> Mapping[str, Any] | None:
        self.lookups += 1
        return self.found

    def create(self, marker: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        raise WritebackTimeout("a resolved operation must never create again")


def drill_github_unknown(store: ControlStore) -> DrillOutcome:
    """A GitHub create/close result is unknown: reconcile before any retry."""
    executor = WritebackExecutor(store)
    payload = {"title": "E1 evidence 10 drill", "label": "drill"}
    key = operation_key("e1-evidence-10", GITHUB_OPERATION_KIND, payload)
    timing_out = _TimingOutAdapter()
    try:
        executor.run(
            key, kind=GITHUB_OPERATION_KIND, payload=payload, adapter=timing_out
        )
    except WritebackOutcomeUnknown:
        pass
    else:
        raise DrillViolation("an unknown GitHub result was reported as a success")
    _require(
        timing_out.creates == 1,
        "the unknown GitHub result was retried instead of reconciled",
    )
    _require(
        store.get_operation(key).status == "unknown",
        "the unknown GitHub result was not recorded as unknown",
    )
    existing = _ExistingAdapter({"number": 56, "state": "open"})
    reconciled = executor.resolve(
        key, kind=GITHUB_OPERATION_KIND, payload=payload, adapter=existing
    )
    _require(
        reconciled.status == "reconciled" and reconciled.deduplicated,
        "the reconciliation did not reuse the existing GitHub object",
    )
    _require(
        existing.lookups == 1,
        "the reconciliation looked up the external object more than once",
    )
    try:
        executor.resolve(
            key, kind=GITHUB_OPERATION_KIND, payload=payload, adapter=existing
        )
    except OperationConflict:
        pass
    else:
        raise DrillViolation("an already reconciled operation was reconciled twice")
    replay = executor.run(
        key, kind=GITHUB_OPERATION_KIND, payload=payload, adapter=timing_out
    )
    _require(
        replay.deduplicated and timing_out.creates == 1,
        "a replayed operation created a second GitHub object",
    )
    return DrillOutcome(
        scenario="github-unknown",
        recovered=True,
        observations=(
            "an unknown write was recorded as unknown, never as success",
            "recovery queried the external object before acting",
            "a replay deduplicated instead of writing twice",
        ),
    )


@dataclass(frozen=True)
class HandoffChecks:
    """The four gates that must all pass before a READY_FOR_ACCEPTANCE marker."""

    worktree_status: str
    verification: str
    review_status: str
    acceptance: str

    def __post_init__(self) -> None:
        if self.worktree_status not in ("active", "missing", "dirty", "drift", "unknown"):
            raise ControlPlaneError("unknown worktree status")
        if self.verification not in VERIFICATION_OUTCOMES:
            raise ControlPlaneError("unknown verification outcome")
        if self.review_status not in ("accepted", "rejected", "unavailable", "invalid"):
            raise ControlPlaneError("unknown review status")
        if self.acceptance not in ACCEPTANCE_OUTCOMES:
            raise ControlPlaneError("unknown acceptance outcome")

    def observed(self) -> tuple[str, ...]:
        return (
            self.worktree_status,
            self.verification,
            self.review_status,
            self.acceptance,
        )


def evaluate_handoff(checks: HandoffChecks) -> tuple[bool, tuple[str, ...]]:
    """Return (ready, reasons); any non-ready gate blocks the marker."""
    reasons = tuple(
        f"{name} is {value}, not {expected}"
        for name, value, expected in zip(
            HANDOFF_CHECKS, checks.observed(), HANDOFF_READY, strict=True
        )
        if value != expected
    )
    return (not reasons, reasons)


def request_handoff(
    store: ControlStore,
    work_item_id: str,
    checks: HandoffChecks,
    *,
    pr_url: str,
    head_sha: str,
    packet_digest: str,
) -> HandoffRecord:
    """Caller precheck; the store entry re-verifies persisted handoff facts."""
    ready, reasons = evaluate_handoff(checks)
    if not ready:
        raise HandoffConflict("handoff refused: " + "; ".join(reasons))
    return store.mark_ready_for_acceptance(
        work_item_id,
        pr_url=pr_url,
        head_sha=head_sha,
        packet_digest=packet_digest,
    )


def record_drill_handoff_facts(
    store: ControlStore,
    work_item_id: str,
    *,
    head_sha: str,
    packet_digest: str,
    verification: str = "passed",
    review: str = "accepted",
    acceptance: str = "accepted",
) -> str:
    """Persist the drill's real handoff facts on one succeeded run.

    The acceptance marker re-verifies these append-only facts, so recording the
    failing value here is what proves the gate is persistent rather than a
    caller-supplied string. Artifacts are recorded while the run is running and
    frozen afterwards, so the order is start, artifacts, finish, facts.
    """
    run_id = f"{DRILL_RUN_PREFIX}{work_item_id}"
    known = {run.id for run in store.runs_for_work_item(work_item_id)}
    if run_id not in known:
        store.start_run(
            run_id,
            work_item_id=work_item_id,
            agent_role="implementation",
            engine_name="local-patch",
            engine_version="1",
            model_identity=DRILL_MODEL_IDENTITY,
            role_package_version=DRILL_ROLE_PACKAGE_VERSION,
            toolset_version=DRILL_TOOLSET_VERSION,
            prompt_digest=DRILL_PROMPT_DIGEST,
            allowed_permissions=("read_files", "write_worktree", "run_tests"),
            base_sha=head_sha,
        )
        store.record_run_artifact(
            run_id,
            label="verification-receipt",
            kind="receipt",
            sha256=DRILL_RECEIPT_DIGEST,
        )
        store.record_run_artifact(
            run_id,
            label="review-report",
            kind="report",
            sha256=DRILL_REPORT_DIGEST,
        )
        store.record_run_artifact(
            run_id,
            label="acceptance-packet",
            kind="report",
            sha256=packet_digest,
        )
        store.finish_run(run_id, status="succeeded", head_sha=head_sha)
    store.record_verification_fact(
        work_item_id,
        run_id=run_id,
        head_sha=head_sha,
        outcome=verification,
        receipt_digest=DRILL_RECEIPT_DIGEST,
    )
    store.record_review_fact(
        work_item_id,
        run_id=run_id,
        head_sha=head_sha,
        status=review,
        report_digest=DRILL_REPORT_DIGEST,
    )
    store.record_acceptance_packet_fact(
        work_item_id,
        run_id=run_id,
        head_sha=head_sha,
        status=acceptance,
        packet_digest=packet_digest,
    )
    return run_id


def refuse_persisted_handoff(
    store: ControlStore,
    work_item_id: str,
    *,
    pr_url: str,
    head_sha: str,
    packet_digest: str,
    expected: str,
) -> str:
    """Call the store entry as a caller that skipped the precheck would.

    The handoff must still be refused by the persisted facts; a caller string
    cannot substitute for them.
    """
    try:
        store.mark_ready_for_acceptance(
            work_item_id,
            pr_url=pr_url,
            head_sha=head_sha,
            packet_digest=packet_digest,
        )
    except HandoffConflict as exc:
        message = str(exc)
        _require(
            expected in message,
            f"the refused handoff did not cite {expected}: {message}",
        )
        return message
    raise DrillViolation("a caller that skipped the precheck still produced a handoff")


def drill_verification_failure(
    store: ControlStore,
    work_item_id: str,
    *,
    pr_url: str,
    head_sha: str,
    packet_digest: str,
) -> DrillOutcome:
    """A failed verification must stop the handoff instead of being waived."""
    checks = HandoffChecks(
        worktree_status="active",
        verification="failed",
        review_status="accepted",
        acceptance="accepted",
    )
    try:
        request_handoff(
            store,
            work_item_id,
            checks,
            pr_url=pr_url,
            head_sha=head_sha,
            packet_digest=packet_digest,
        )
    except HandoffConflict:
        pass
    else:
        raise DrillViolation("a failed verification still produced a handoff")
    _require(
        store.handoff_record(work_item_id) is None,
        "a refused handoff wrote a READY_FOR_ACCEPTANCE marker",
    )
    record_drill_handoff_facts(
        store,
        work_item_id,
        head_sha=head_sha,
        packet_digest=packet_digest,
        verification="failed",
    )
    refuse_persisted_handoff(
        store,
        work_item_id,
        pr_url=pr_url,
        head_sha=head_sha,
        packet_digest=packet_digest,
        expected="verification",
    )
    _require(
        store.handoff_record(work_item_id) is None,
        "the persisted verification fact still produced an acceptance marker",
    )
    return DrillOutcome(
        scenario="verification-failed",
        recovered=True,
        observations=(
            "a failed verification blocked the handoff",
            "no acceptance marker was written",
            "the persisted failed verification refused a caller that skipped the precheck",
        ),
    )


def drill_review_unavailable(
    store: ControlStore,
    work_item_id: str,
    *,
    pr_url: str,
    head_sha: str,
    packet_digest: str,
    risk_level: str = "R2",
) -> DrillOutcome:
    """An unavailable Review is neither a failure nor a pass and cannot hand off."""
    upgraded = plan_review(
        risk_level, target_sha=head_sha, availability={"I2a": False, "I3": True}
    )
    _require(
        upgraded.status == "ready" and upgraded.selected_tier == "I3",
        f"an unavailable I2a planned as {upgraded.selected_tier} ({upgraded.status})",
    )
    plan = plan_review(
        risk_level, target_sha=head_sha, availability={"I2a": False, "I3": False}
    )
    _require(
        plan.status == "blocked",
        f"a fully unavailable Review planned as {plan.status}, not blocked",
    )
    decision: ReviewDecision = assess_review(
        plan,
        ReviewOutcome(
            tier="I2a",
            verdict="unavailable",
            author_independent=True,
            target_sha=head_sha,
        ),
        trusted_target_sha=head_sha,
    )
    _require(
        decision.status == "unavailable",
        f"an unavailable Review was assessed as {decision.status}",
    )
    checks = HandoffChecks(
        worktree_status="active",
        verification="passed",
        review_status=decision.status,
        acceptance="accepted",
    )
    try:
        request_handoff(
            store,
            work_item_id,
            checks,
            pr_url=pr_url,
            head_sha=head_sha,
            packet_digest=packet_digest,
        )
    except HandoffConflict:
        pass
    else:
        raise DrillViolation("an unavailable Review still produced a handoff")
    _require(
        store.handoff_record(work_item_id) is None,
        "a refused handoff wrote a READY_FOR_ACCEPTANCE marker",
    )
    record_drill_handoff_facts(
        store,
        work_item_id,
        head_sha=head_sha,
        packet_digest=packet_digest,
        review="unavailable",
    )
    refuse_persisted_handoff(
        store,
        work_item_id,
        pr_url=pr_url,
        head_sha=head_sha,
        packet_digest=packet_digest,
        expected="review",
    )
    _require(
        store.handoff_record(work_item_id) is None,
        "the persisted Review fact still produced an acceptance marker",
    )
    return DrillOutcome(
        scenario="review-unavailable",
        recovered=True,
        observations=(
            "an unavailable I2a was upgraded to I3, never downgraded",
            "with no tier available the Review plan blocked",
            "the unavailable verdict stayed unavailable, not accepted",
            "no acceptance marker was written",
            "the persisted unavailable Review refused a caller that skipped the precheck",
        ),
    )


def drill_acceptance_rejected(
    store: ControlStore,
    work_item_id: str,
    *,
    pr_url: str,
    head_sha: str,
    packet_digest: str,
) -> DrillOutcome:
    """A rejected Acceptance leaves the work item ready to rework, not accepted."""
    checks = HandoffChecks(
        worktree_status="active",
        verification="passed",
        review_status="accepted",
        acceptance="rejected",
    )
    try:
        request_handoff(
            store,
            work_item_id,
            checks,
            pr_url=pr_url,
            head_sha=head_sha,
            packet_digest=packet_digest,
        )
    except HandoffConflict:
        pass
    else:
        raise DrillViolation("a rejected Acceptance still produced a handoff")
    _require(
        store.handoff_record(work_item_id) is None,
        "a refused handoff wrote a READY_FOR_ACCEPTANCE marker",
    )
    record_drill_handoff_facts(
        store,
        work_item_id,
        head_sha=head_sha,
        packet_digest=packet_digest,
        acceptance="rejected",
    )
    refuse_persisted_handoff(
        store,
        work_item_id,
        pr_url=pr_url,
        head_sha=head_sha,
        packet_digest=packet_digest,
        expected="acceptance packet",
    )
    _require(
        store.handoff_record(work_item_id) is None,
        "the persisted Acceptance Packet fact still produced an acceptance marker",
    )
    return DrillOutcome(
        scenario="acceptance-rejected",
        recovered=True,
        observations=(
            "a rejected Acceptance blocked the handoff",
            "no acceptance marker was written",
            "the persisted rejected Acceptance Packet refused a caller that skipped the precheck",
        ),
    )


def drill_target_drift(
    store: ControlStore,
    manager: WorktreeManager,
    claim_id: str,
    *,
    advance_head: Callable[[str], None],
) -> DrillOutcome:
    """A worktree that moves past its recorded head refuses removal, not silently."""
    handle = manager.create(claim_id)
    advance_head(handle.path)
    status = manager.verify(claim_id)
    _require(
        status.status == "drift",
        f"a moved worktree was reported as {status.status}, not drift",
    )
    try:
        manager.remove(claim_id)
    except WorktreeDrifted:
        pass
    else:
        raise DrillViolation("a drifted worktree was removed without a decision")
    after = manager.verify(claim_id)
    _require(
        after.status == "drift" and after.actual_head == status.actual_head,
        "the drift disappeared after the refused removal",
    )
    _require(
        store.worktree_facts(claim_id).removed is False,
        "a refused removal recorded the worktree as removed",
    )
    return DrillOutcome(
        scenario="target-drift",
        recovered=True,
        observations=(
            "the moved worktree was observed as drift",
            "the drifted worktree was not removed",
            "the recorded worktree facts stayed unchanged",
        ),
    )
