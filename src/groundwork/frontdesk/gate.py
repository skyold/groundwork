"""Release-side logic for external front desks: gate and settle (ADR-016).

`gate` is the trust anchor of the front desk integration (ADR-016 rule 4): it
never trusts what the front desk reports. The command line entry fetches the
pull request head, classifies the change set against the verification
surface, runs the repository's own verification in a controller-owned detached
worktree on the fixed head SHA, and calls into this module to

- match the pull request to its admission (same-repository head branch named
  by the claim, opened after the claim was taken, live lease, open Draft PR,
  `Refs #N`, no closing reference),
- record the observed development run, its receipt artifact and the
  verification fact in the control store,
- render one PR comment per (pull request, head SHA, conclusion), and
- describe the north-star record line.

Every gate run verifies afresh: a recorded fact is never replayed as a
conclusion. The code under verification runs as the controller's own OS user
without a sandbox, so it could write rows into the control store; never
trusting a fact gate did not record in the same run keeps such a row from
becoming a PASSED. The run itself is only as trustworthy as that unsandboxed
execution (ADR-016 "后果"; a trusted runner is future work).

Scope (owner decision 2026-12-05, Requirement #5 W3b): gate stops at the
verification conclusion and the required Review tier. The Acceptance Packet
and the READY_FOR_ACCEPTANCE marker need Review evidence, so they follow the
Review; gate never merges, never changes the Draft state and never enables
automatic merging (ADR-016 rule 5).

`settle` retires an admission after its pull request was merged or closed.

Pure logic: no process, no Git, no network.
"""

from __future__ import annotations

import hashlib
import re
from datetime import timedelta
from dataclasses import dataclass, field
from typing import Any, Mapping

from ..control_plane import (
    REQUIRED_REVIEW,
    ClaimRecord,
    ControlPlaneError,
    ControlStore,
    DuplicateRecord,
)
from ..control_plane.store import from_iso, utc_now
from .admission import (
    EXTERNAL_WORKTREE_PREFIX,
    ExternalRef,
    _added_work_items,
    _claims_by_work_item,
    admission_ids,
    render_delivery_fragment,
)

GATE_SCHEMA_VERSION = 1

PASSED = "PASSED"
FAILED = "FAILED"
UNAVAILABLE = "UNAVAILABLE"
NEEDS_HUMAN = "NEEDS_HUMAN"
REFUSED = "REFUSED"
SETTLED = "SETTLED"
GATE_EXIT_CODES = {PASSED: 0, FAILED: 1, UNAVAILABLE: 2, NEEDS_HUMAN: 3, REFUSED: 4}
SETTLE_EXIT_CODES = {SETTLED: 0, REFUSED: 4, NEEDS_HUMAN: 3, UNAVAILABLE: 2}

VERIFICATION_OUTCOMES = ("passed", "failed", "unavailable")
RECEIPT_ARTIFACT_LABEL = "verification-receipt"
COMMENT_MARKER_PREFIX = "groundwork-frontdesk-gate"
OPERATION_KIND = "frontdesk.gate-comment"
RUN_PERMISSIONS = ("read_files", "write_worktree", "run_tests", "run_git", "network")
ENGINE_UNREPORTED = "unreported"
ROLE_PACKAGE_VERSION = "frontdesk-delivery-fragment-v1"
TOOLSET_VERSION = "frontdesk-gate-v1"

_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_RUN_FRONTDESK = re.compile(r"frontdesk:(?P<frontdesk>[a-z][a-z0-9-]{0,31}):(?P<ticket>.+)")
# Every form GitHub links as closing: `#N`, `owner/repo#N` and issue URLs.
_CLOSING = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s*"
    r"(?:[\w.-]+/[\w.-]+#|#|https?://\S+?/issues/)(?P<number>[0-9]+)\b",
    re.IGNORECASE,
)
#: Tolerated clock difference between GitHub and this host when a pull request
#: must have been opened after its admission's claim.
CLOCK_SKEW_SECONDS = 300
_STATE_WALK = {
    "CLAIMED": ("IN_PROGRESS", "VALIDATING"),
    "IN_PROGRESS": ("VALIDATING",),
    "CHANGES_REQUESTED": ("IN_PROGRESS", "VALIDATING"),
    "RESOLVED": ("VALIDATING",),
    "VALIDATING": (),
}


class GateInputError(ControlPlaneError):
    """Facts handed to gate or settle are malformed."""


# -- pull request facts ----------------------------------------------------------


@dataclass(frozen=True)
class PullRequestFacts:
    number: int
    url: str
    state: str
    is_draft: bool
    head_ref: str
    head_sha: str
    body: str
    created_at: str
    cross_repository: bool

    @classmethod
    def from_gh(cls, data: Mapping[str, Any]) -> "PullRequestFacts":
        """Parse `gh pr view --json` with the PR_FIELDS of the command line."""
        if not isinstance(data, Mapping):
            raise GateInputError("pull request facts are not a JSON object")
        number = data.get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise GateInputError("pull request number is not a positive integer")
        head_sha = data.get("headRefOid")
        if not isinstance(head_sha, str) or _FULL_SHA.fullmatch(head_sha) is None:
            raise GateInputError("pull request head is not a full lowercase commit SHA")
        head_ref = data.get("headRefName")
        if not isinstance(head_ref, str) or not head_ref:
            raise GateInputError("pull request has no head branch name")
        state = data.get("state")
        if not isinstance(state, str) or not state:
            raise GateInputError("pull request has no state")
        is_draft = data.get("isDraft")
        if not isinstance(is_draft, bool):
            raise GateInputError("pull request draft flag is not a boolean")
        created_at = data.get("createdAt")
        if not isinstance(created_at, str):
            raise GateInputError("pull request has no creation time")
        try:
            from_iso(created_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise GateInputError("pull request creation time is not ISO 8601") from exc
        cross = data.get("isCrossRepository")
        if not isinstance(cross, bool):
            raise GateInputError("pull request cross-repository flag is not a boolean")
        body = data.get("body")
        url = data.get("url")
        return cls(
            number=number,
            url=url if isinstance(url, str) else "",
            state=state.upper(),
            is_draft=is_draft,
            head_ref=head_ref,
            head_sha=head_sha,
            body=body if isinstance(body, str) else "",
            created_at=created_at,
            cross_repository=cross,
        )


def references_issue(body: str, issue: int) -> bool:
    return re.search(rf"\bRefs\s+#{issue}\b", body) is not None


def closing_references(body: str) -> tuple[int, ...]:
    return tuple(sorted({int(m.group("number")) for m in _CLOSING.finditer(body)}))


# -- admission lookup ------------------------------------------------------------


@dataclass(frozen=True)
class Admission:
    issue: int
    work_item_id: str
    claim: ClaimRecord
    ref: ExternalRef
    claimed_at: str

    @property
    def external_workspace(self) -> bool:
        return self.claim.worktree.startswith(EXTERNAL_WORKTREE_PREFIX)


def _claim_times(store: ControlStore) -> dict[str, str]:
    times: dict[str, str] = {}
    for event in store.events():
        if event["kind"] == "work_item.claimed":
            claim_id = event["payload"].get("claim_id")
            if isinstance(claim_id, str):
                times[claim_id] = str(event["at"])
    return times


def find_admission(store: ControlStore, branch: str) -> Admission | None:
    """The newest front desk admission whose claim names this branch.

    A branch name repeats when the same Issue is admitted again, so callers
    also require the pull request to be opened after this claim was taken
    (`opened_after_claim`), which rejects an older pull request.
    """
    claims = _claims_by_work_item(store)
    times = _claim_times(store)
    found: Admission | None = None
    for issue, _key, work_item_id in _added_work_items(store):
        for claim_id in claims.get(work_item_id, []):
            claim = store.get_claim(claim_id)
            if claim.branch != branch:
                continue
            match = _RUN_FRONTDESK.fullmatch(claim.run_id)
            if match is None:
                continue
            ref = ExternalRef(match.group("frontdesk"), match.group("ticket"))
            found = Admission(
                issue=issue,
                work_item_id=work_item_id,
                claim=claim,
                ref=ref,
                claimed_at=times.get(claim_id, ""),
            )
    return found


def opened_after_claim(pr: "PullRequestFacts", admission: Admission) -> bool:
    try:
        claimed = from_iso(admission.claimed_at)
        opened = from_iso(pr.created_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    return opened >= claimed - timedelta(seconds=CLOCK_SKEW_SECONDS)


def _identity_problem(pr: "PullRequestFacts", admission: Admission | None) -> str | None:
    if admission is None:
        return f"no front desk admission names branch {pr.head_ref!r}"
    if pr.cross_repository:
        return "the pull request comes from another repository (a fork)"
    if not admission.claimed_at:
        return f"claim {admission.claim.id} has no recorded claim time"
    if not opened_after_claim(pr, admission):
        return (
            f"pull request #{pr.number} was opened at {pr.created_at} (GitHub clock),"
            f" before claim {admission.claim.id} was taken at {admission.claimed_at}"
            f" (this host's clock, {CLOCK_SKEW_SECONDS}s skew tolerated); if this host's"
            " clock runs fast, correct it, otherwise this is an older pull request"
        )
    return None


def lease_live(claim: ClaimRecord) -> bool:
    return claim.state == "active" and utc_now() < from_iso(claim.lease_expires_at)


def admission_risk(store: ControlStore, admission: Admission) -> str | None:
    """The risk ceiling frozen into the admission's envelope."""
    envelope_id = admission_ids(admission.ref, admission.issue).envelope_id
    for event in store.events():
        if event["kind"] == "envelope.registered" and event["subject"] == (
            f"envelope:{envelope_id}"
        ):
            value = event["payload"].get("risk_ceiling")
            return value if isinstance(value, str) else None
    return None


# -- prechecks -------------------------------------------------------------------


@dataclass(frozen=True)
class Precheck:
    decision: str | None
    reasons: tuple[str, ...]


def precheck(pr: PullRequestFacts, admission: Admission | None) -> Precheck:
    """Refuse or escalate before any verification runs.

    REFUSED: the pull request does not belong to a live admission.
    NEEDS_HUMAN: the delivery broke a delivery rule the front desk accepted.
    """
    problem = _identity_problem(pr, admission)
    if problem is not None:
        return Precheck(REFUSED, (problem,))
    assert admission is not None
    if pr.state != "OPEN":
        return Precheck(REFUSED, (f"pull request #{pr.number} is {pr.state}, not OPEN",))
    if admission.claim.state != "active":
        return Precheck(
            REFUSED, (f"claim {admission.claim.id} is {admission.claim.state}",)
        )
    if not lease_live(admission.claim):
        return Precheck(
            REFUSED,
            (
                f"claim {admission.claim.id} lease expired at"
                f" {admission.claim.lease_expires_at}",
            ),
        )
    reasons: list[str] = []
    if not pr.is_draft:
        reasons.append("the pull request is not a Draft; only a human may mark it ready")
    if not references_issue(pr.body, admission.issue):
        reasons.append(f"the pull request body does not contain `Refs #{admission.issue}`")
    closing = closing_references(pr.body)
    if closing:
        listed = ", ".join(f"#{number}" for number in closing)
        reasons.append(f"the pull request body would close {listed} on merge")
    if reasons:
        return Precheck(NEEDS_HUMAN, tuple(reasons))
    return Precheck(None, ())


# -- recorded verification ---------------------------------------------------------


@dataclass(frozen=True)
class RecordedVerification:
    run_id: str
    outcome: str
    receipt_digest: str


def _walk_to_validating(store: ControlStore, work_item_id: str) -> None:
    state = store.work_item_state(work_item_id)
    if state not in _STATE_WALK:
        raise ControlPlaneError(f"work item {work_item_id} is {state}; gate cannot validate it")
    for target in _STATE_WALK[state]:
        current = store.work_item_state(work_item_id)
        store.transition_work_item(work_item_id, target, expected_state=current)


def gate_run_id(admission: Admission, head_sha: str, attempt: int) -> str:
    return f"gate-{admission.claim.id[:12]}-{head_sha[:12]}-{attempt}"


def record_verification(
    store: ControlStore,
    admission: Admission,
    *,
    head_sha: str,
    outcome: str,
    receipt_digest: str,
) -> RecordedVerification:
    """Record the observed front desk run and its verification fact.

    The run row stands for the front desk's development run as observed by
    gate: its engine and model identity are unreported by design (ADR-016
    "缺点"), its prompt is the delivery fragment, and its head is the fixed
    pull request head. A run left running by an interrupted gate is closed as
    crashed and a new attempt is started.
    """
    if _FULL_SHA.fullmatch(head_sha) is None:
        raise GateInputError("head_sha must be a full lowercase commit SHA")
    if outcome not in VERIFICATION_OUTCOMES:
        raise GateInputError(f"verification outcome must be one of {VERIFICATION_OUTCOMES}")
    if _DIGEST.fullmatch(receipt_digest) is None:
        raise GateInputError("receipt_digest must be 64 lowercase hex characters")
    _walk_to_validating(store, admission.work_item_id)
    prefix = gate_run_id(admission, head_sha, 0)[:-1]
    attempts = [
        run for run in store.runs_for_work_item(admission.work_item_id)
        if run.id.startswith(prefix)
    ]
    for run in attempts:
        if run.status == "running":
            store.finish_run(run.id, status="crashed")
    run_id = gate_run_id(admission, head_sha, len(attempts) + 1)
    fragment = render_delivery_fragment(
        ref=admission.ref, issue_number=admission.issue, claim=admission.claim
    )
    try:
        store.start_run(
            run_id,
            work_item_id=admission.work_item_id,
            issue_ref=f"#{admission.issue}",
            agent_role="frontdesk-worker",
            engine_name=admission.ref.frontdesk,
            engine_version=ENGINE_UNREPORTED,
            model_identity=ENGINE_UNREPORTED,
            role_package_version=ROLE_PACKAGE_VERSION,
            toolset_version=TOOLSET_VERSION,
            prompt_digest=hashlib.sha256(fragment.encode("utf-8")).hexdigest(),
            allowed_permissions=RUN_PERMISSIONS,
            base_sha=admission.claim.base_sha,
        )
    except DuplicateRecord as exc:
        raise ControlPlaneError(f"gate run {run_id} already exists") from exc
    store.record_run_artifact(
        run_id, label=RECEIPT_ARTIFACT_LABEL, kind="receipt", sha256=receipt_digest
    )
    store.finish_run(run_id, status="succeeded", head_sha=head_sha)
    store.record_verification_fact(
        admission.work_item_id,
        run_id=run_id,
        head_sha=head_sha,
        outcome=outcome,
        receipt_digest=receipt_digest,
    )
    if outcome == "failed":
        store.transition_work_item(
            admission.work_item_id, "CHANGES_REQUESTED", expected_state="VALIDATING"
        )
    return RecordedVerification(run_id=run_id, outcome=outcome, receipt_digest=receipt_digest)


def decision_for(outcome: str) -> str:
    return {"passed": PASSED, "failed": FAILED}.get(outcome, UNAVAILABLE)


# -- result and comment ----------------------------------------------------------


@dataclass(frozen=True)
class GateResult:
    decision: str
    reasons: tuple[str, ...]
    pr: PullRequestFacts | None = None
    admission: Admission | None = None
    risk: str | None = None
    receipt_digest: str | None = None
    surface_changes: tuple[str, ...] = ()
    comment: Mapping[str, Any] | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        return GATE_EXIT_CODES[self.decision]

    @property
    def required_review(self) -> str | None:
        return REQUIRED_REVIEW.get(self.risk) if self.risk else None

    def as_dict(self) -> dict[str, Any]:
        admission = self.admission
        payload: dict[str, Any] = {
            "schema_version": GATE_SCHEMA_VERSION,
            "command": "gate",
            "decision": self.decision,
            "exit_code": self.exit_code,
            "reasons": list(self.reasons),
            "pr": self.pr.number if self.pr else None,
            "pr_url": self.pr.url if self.pr else None,
            "head_sha": self.pr.head_sha if self.pr else None,
            "issue": admission.issue if admission else None,
            "frontdesk": admission.ref.frontdesk if admission else None,
            "ticket": admission.ref.ticket if admission else None,
            "claim_id": admission.claim.id if admission else None,
            "risk": self.risk,
            "required_review": self.required_review,
            "receipt_digest": self.receipt_digest,
            "surface_changes": list(self.surface_changes),
            "comment": dict(self.comment) if self.comment else None,
        }
        payload.update(self.extra)
        return payload


_DECISION_TEXT = {
    PASSED: "通过独立验证",
    FAILED: "独立验证未通过",
    NEEDS_HUMAN: "需人工",
    UNAVAILABLE: "验证不可用",
}


def render_gate_comment(result: GateResult) -> str:
    """One deterministic comment per (head SHA, conclusion); no timestamps."""
    pr = result.pr
    admission = result.admission
    if pr is None or admission is None:
        raise GateInputError("a gate comment needs the pull request and its admission")
    lines = [
        f"## groundwork gate：{_DECISION_TEXT.get(result.decision, result.decision)}",
        "",
        "| 项目 | 值 |",
        "|---|---|",
        f"| 结论 | `{result.decision}` |",
        f"| 固定 head SHA | `{pr.head_sha}` |",
        f"| Issue | #{admission.issue} |",
        f"| 前台工单 | `{admission.ref.frontdesk}/{admission.ref.ticket}` |",
        f"| Claim | `{admission.claim.id}` |",
        f"| 风险等级 | {result.risk or '未知'} |",
    ]
    if result.receipt_digest:
        lines.append(f"| 验证回执 digest | `{result.receipt_digest}` |")
    lines += ["", "验证在 groundwork 自有的分离 worktree 中、对上面的固定 SHA 重新执行；"
              "前台自报的测试结果、截图和日志不作为证据。"]
    if result.surface_changes:
        lines += ["", "本 PR 改动了验证面，groundwork 没有运行被改过的检查："]
        lines += [f"- `{path}`" for path in result.surface_changes]
    if result.reasons:
        lines += ["", "原因："]
        lines += [f"- {reason}" for reason in result.reasons]
    review = result.required_review
    lines += ["", "下一步（人工）："]
    if result.decision == PASSED:
        lines.append(
            f"- 按风险等级完成 {review or '所需'} 或更强的 Review；"
            "Acceptance Packet 与 READY_FOR_ACCEPTANCE 在 Review 之后生成。"
        )
        lines.append("- 合并只属于人工验收；groundwork 与前台都不会合并或开启自动合并。")
    elif result.decision == FAILED:
        lines.append("- 前台在同一分支上修复后，重新执行 gate。")
    else:
        lines.append("- 由人判断上述原因，决定修改、接受或关闭本 PR。")
    lines += ["", f"<!-- {COMMENT_MARKER_PREFIX} head={pr.head_sha} decision={result.decision} -->"]
    return "\n".join(lines) + "\n"


def comment_payload(result: GateResult) -> dict[str, Any]:
    """The comment identity bound by the write-back key: one per conclusion.

    A repeated gate on the same head re-verifies and gets a new receipt
    digest; the PR still gets one comment per (head SHA, conclusion), the
    first one written.
    """
    assert result.pr is not None
    return {
        "pr": result.pr.number,
        "head_sha": result.pr.head_sha,
        "decision": result.decision,
    }


def manifest_check_ids(manifest: Mapping[str, Any], risk: str) -> tuple[str, ...]:
    """The check ids a manifest selects at one risk level, sorted."""
    checks = manifest.get("checks") if isinstance(manifest, Mapping) else None
    if not isinstance(checks, list):
        raise GateInputError("the verification manifest has no checks list")
    selected: set[str] = set()
    for check in checks:
        if not isinstance(check, Mapping) or not isinstance(check.get("id"), str):
            raise GateInputError("a verification manifest check has no id")
        required = check.get("required_for")
        if not isinstance(required, list):
            raise GateInputError("a verification manifest check has no required_for list")
        if risk in required:
            selected.add(check["id"])
    return tuple(sorted(selected))


# -- north star ---------------------------------------------------------------------


def northstar_record(
    command: str,
    decision: str,
    *,
    admission: Admission | None,
    pr: PullRequestFacts | None,
    human_action: str,
    at: str | None = None,
) -> dict[str, Any]:
    """One JSONL line of the charter's "human interventions per merged change" log."""
    return {
        "schema_version": 1,
        "at": at or utc_now().isoformat(timespec="seconds"),
        "command": command,
        "decision": decision,
        "frontdesk": admission.ref.frontdesk if admission else None,
        "ticket": admission.ref.ticket if admission else None,
        "issue": admission.issue if admission else None,
        "claim_id": admission.claim.id if admission else None,
        "pr": pr.number if pr else None,
        "head_sha": pr.head_sha if pr else None,
        "pr_state": pr.state if pr else None,
        "human_action": human_action,
    }


def human_action_for(command: str, decision: str, required_review: str | None) -> str:
    if command == "settle":
        return "manual settle" if decision == SETTLED else "resolve settle refusal"
    if decision == PASSED:
        return f"review ({required_review or 'required tier'}) and accept"
    if decision == FAILED:
        return "none until the front desk pushes a fix"
    if decision == NEEDS_HUMAN:
        return "decide on the escalation"
    return "restore gate inputs"


# -- settle -------------------------------------------------------------------------


def settle_precheck(pr: PullRequestFacts, admission: Admission | None) -> Precheck:
    problem = _identity_problem(pr, admission)
    if problem is not None:
        return Precheck(REFUSED, (problem,))
    if pr.state not in ("MERGED", "CLOSED"):
        return Precheck(
            REFUSED,
            (f"pull request #{pr.number} is {pr.state}; settle only after merge or close",),
        )
    return Precheck(None, ())


def release_admission(store: ControlStore, admission: Admission, pr: PullRequestFacts) -> str:
    """Release the claim; return 'released', 'already' or 'lapsed'.

    A lapsed lease no longer blocks the Issue and cannot be released through
    the public API; it is reported, not escalated.
    """
    claim = store.get_claim(admission.claim.id)
    if claim.state == "released":
        return "already"
    if claim.state != "active" or not lease_live(claim):
        return "lapsed"
    store.release_claim(
        claim.id, run_id=claim.run_id, reason=f"pull request #{pr.number} {pr.state.lower()}"
    )
    return "released"


__all__ = [
    "COMMENT_MARKER_PREFIX",
    "FAILED",
    "GATE_EXIT_CODES",
    "GATE_SCHEMA_VERSION",
    "NEEDS_HUMAN",
    "OPERATION_KIND",
    "PASSED",
    "REFUSED",
    "SETTLED",
    "SETTLE_EXIT_CODES",
    "UNAVAILABLE",
    "Admission",
    "GateInputError",
    "GateResult",
    "Precheck",
    "PullRequestFacts",
    "RecordedVerification",
    "admission_risk",
    "manifest_check_ids",
    "opened_after_claim",
    "closing_references",
    "comment_payload",
    "decision_for",
    "find_admission",
    "human_action_for",
    "lease_live",
    "northstar_record",
    "precheck",
    "record_verification",
    "references_issue",
    "release_admission",
    "render_gate_comment",
    "settle_precheck",
]
