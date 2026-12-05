"""Admission of one external front desk ticket (ADR-016 rules 2, 3 and 10).

`admit` turns an explicit front desk request ("work on Issue #N for ticket T")
into control-plane records: Requirement, frozen Delegation Envelope, Work
Graph, one Work Item and its Claim. It never decides admission itself: the
target repository's `intake_readiness.py` report does, and this module only
maps that report onto the four front desk outcomes and narrows it further
(the pilot accepts R0/R1 only).

Pure logic: no process, no Git, no network. The command line entry
(`.agents/skills/deliver-change/scripts/frontdesk.py`) runs the intake report
and Git and hands the facts in; every write goes through `ControlStore`.

Idempotency and crash recovery: every record id derives from the external
reference (front desk name + ticket) and the Issue number, so a repeated
`admit` for the same ticket returns the existing Claim without consulting
intake again, and an `admit` interrupted between two store transactions
resumes on the next call. A replay whose workspace or agent contradicts the
recorded Claim is refused, and a resume whose intake risk differs from the
envelope an interrupted attempt already froze needs a human. The requirement
keeps the contract digest of the first attempt's intake report.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from ..control_plane import (
    ClaimRecord,
    ControlPlaneError,
    ControlStore,
    DuplicateRecord,
    ImmutableEnvelope,
    UnknownRecord,
)
from ..control_plane.store import from_iso, reject_secret_shapes, utc_now

RESULT_SCHEMA_VERSION = 1

ADMITTED = "ADMITTED"
NOT_ADMITTED = "NOT_ADMITTED"
UNAVAILABLE = "UNAVAILABLE"
NEEDS_HUMAN = "NEEDS_HUMAN"
EXIT_CODES = {ADMITTED: 0, NOT_ADMITTED: 1, UNAVAILABLE: 2, NEEDS_HUMAN: 3}

# ADR-016 rule 10: the pilot handles R0/R1 Issues only.
FRONTDESK_RISK_CEILING = "R1"
FRONTDESK_ISSUE_CLASS = "frontdesk-change"
DEFAULT_LEASE_SECONDS = 4 * 3600
MAX_LEASE_SECONDS = 24 * 3600

WORKSPACE_EXTERNAL = "external"
WORKSPACE_CONTROLLER = "controller"
WORKSPACE_MODES = (WORKSPACE_EXTERNAL, WORKSPACE_CONTROLLER)
EXTERNAL_WORKTREE_PREFIX = "external:"

INTAKE_SCHEMA_VERSION = 1
INTAKE_VERDICTS = ("ADMISSIBLE", "NOT_ADMISSIBLE", "NEEDS_HUMAN", "UNAVAILABLE")
_INTAKE_EXIT = {"ADMISSIBLE": 0, "NOT_ADMISSIBLE": 1, "NEEDS_HUMAN": 1, "UNAVAILABLE": 2}

_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
_TICKET = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:#/-]{0,127}")
_REQUESTER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
# One Git ref path segment: no "..", no ".lock" suffix, no trailing dot.
_LEAF = re.compile(r"(?!.*\.\.)(?!.*\.lock$)[A-Za-z0-9][A-Za-z0-9._-]{0,63}(?<!\.)")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_RISK = re.compile(r"R[0-3]")
_RISK_STATEMENT = re.compile(r"风险等级\s*(R[0-3])")
_KEY_LENGTH = 16
_WORK_ITEM_SUBJECT = re.compile(r"work_item:fd-(?P<issue>[1-9][0-9]*)-(?P<key>[0-9a-f]{16})")
_SLUG_LIMIT = 40


class AdmissionInputError(ControlPlaneError):
    """A caller supplied a malformed admission request."""


# -- identities --------------------------------------------------------------


@dataclass(frozen=True)
class ExternalRef:
    """The front desk and its ticket that asked for the work."""

    frontdesk: str
    ticket: str

    def __post_init__(self) -> None:
        if not isinstance(self.frontdesk, str) or _NAME.fullmatch(self.frontdesk) is None:
            raise AdmissionInputError(
                "frontdesk must match [a-z][a-z0-9-]{0,31}"
            )
        if not isinstance(self.ticket, str) or _TICKET.fullmatch(self.ticket) is None:
            raise AdmissionInputError(
                "ticket must be 1-128 characters of [A-Za-z0-9._:#/-]"
                " starting with a letter or digit"
            )
        reject_secret_shapes("ticket", self.ticket)

    @property
    def run_id(self) -> str:
        return f"frontdesk:{self.frontdesk}:{self.ticket}"

    @property
    def key(self) -> str:
        material = f"frontdesk-admission-v1\0{self.frontdesk}\0{self.ticket}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:_KEY_LENGTH]

    @property
    def external_worktree(self) -> str:
        return f"{EXTERNAL_WORKTREE_PREFIX}{self.frontdesk}:{self.ticket}"


@dataclass(frozen=True)
class AdmissionIds:
    requirement_id: str
    envelope_id: str
    graph_id: str
    work_item_id: str


def admission_ids(ref: ExternalRef, issue_number: int) -> AdmissionIds:
    key = ref.key
    return AdmissionIds(
        requirement_id=f"fd-req-{issue_number}-{key}",
        envelope_id=f"fd-env-{issue_number}-{key}",
        graph_id=f"fd-graph-{issue_number}-{key}",
        work_item_id=f"fd-{issue_number}-{key}",
    )


def branch_for(
    agent_id: str, issue_number: int, title: str | None, leaf: str | None = None
) -> str:
    """Return the branch the front desk must use.

    `<agent-id>/<number>-<slug>` by default. A front desk that binds pull
    requests to its tickets by the branch's last path segment (DSH binds a pull
    request whose branch ends in the ticket's short name) passes that segment
    as `leaf` and gets `<agent-id>/<number>/<leaf>`.
    """
    if not isinstance(agent_id, str) or _NAME.fullmatch(agent_id) is None:
        raise AdmissionInputError("agent_id must match [a-z][a-z0-9-]{0,31}")
    _require_issue_number(issue_number)
    if leaf is not None:
        if not isinstance(leaf, str) or _LEAF.fullmatch(leaf) is None:
            raise AdmissionInputError("branch leaf must be one plain Git ref segment")
        return f"{agent_id}/{issue_number}/{leaf}"
    words = re.findall(r"[a-z0-9]+", (title or "").casefold())
    slug = ""
    for word in words:
        candidate = f"{slug}-{word}" if slug else word
        if len(candidate) > _SLUG_LIMIT:
            break
        slug = candidate
    return f"{agent_id}/{issue_number}-{slug or 'change'}"


def _require_issue_number(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise AdmissionInputError("issue_number must be a positive integer")
    return value


# -- intake report -------------------------------------------------------------


@dataclass(frozen=True)
class IntakeReport:
    """The parsed `intake_readiness.py --json` report of the target repository."""

    verdict: str
    exit_code: int
    issue_number: int | None = None
    issue_state: str | None = None
    issue_title: str | None = None
    issue_url: str | None = None
    risk: str | None = None
    decision_needed: str | None = None
    failing: tuple[str, ...] = ()
    error: str | None = None
    digest: str = ""

    @classmethod
    def unavailable(cls, error: str) -> "IntakeReport":
        return cls(verdict="UNAVAILABLE", exit_code=2, error=error)

    @classmethod
    def parse(cls, text: str, *, exit_code: int) -> "IntakeReport":
        """Parse the report, failing closed to UNAVAILABLE on any mismatch."""
        try:
            data = json.loads(text)
        except (TypeError, json.JSONDecodeError) as exc:
            return cls.unavailable(f"intake report is not JSON: {exc}")
        if not isinstance(data, dict):
            return cls.unavailable("intake report is not a JSON object")
        if data.get("schema_version") != INTAKE_SCHEMA_VERSION:
            return cls.unavailable(
                f"intake report schema_version {data.get('schema_version')!r}"
                f" is not {INTAKE_SCHEMA_VERSION}"
            )
        verdict = data.get("verdict")
        if verdict not in INTAKE_VERDICTS:
            return cls.unavailable(f"intake verdict {verdict!r} is unknown")
        if data.get("exit_code") != exit_code or _INTAKE_EXIT[verdict] != exit_code:
            return cls.unavailable(
                f"intake verdict {verdict} does not match exit code {exit_code}"
            )
        digest = hashlib.sha256(
            json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if verdict == "UNAVAILABLE":
            error = data.get("error")
            return cls(
                verdict=verdict,
                exit_code=exit_code,
                error=str(error) if error else "intake reported UNAVAILABLE",
                digest=digest,
            )
        issue = data.get("issue")
        if not isinstance(issue, dict):
            return cls.unavailable("intake report has no issue object")
        number = issue.get("number")
        if isinstance(number, bool) or not isinstance(number, int):
            return cls.unavailable("intake report issue number is not an integer")
        checks = data.get("checks")
        if not isinstance(checks, list) or not all(isinstance(c, dict) for c in checks):
            return cls.unavailable("intake report checks are not a list of objects")
        risk = None
        failing: list[str] = []
        for check in checks:
            if check.get("verdict") != "pass":
                failing.append(f"{check.get('id')}: {check.get('statement')}")
            if check.get("id") == "risk-classified" and check.get("verdict") == "pass":
                match = _RISK_STATEMENT.search(str(check.get("statement", "")))
                risk = match.group(1) if match else None
        if verdict == "ADMISSIBLE" and risk is None:
            return cls.unavailable("an ADMISSIBLE intake report must classify the risk")
        decision = data.get("decision_needed")
        return cls(
            verdict=verdict,
            exit_code=exit_code,
            issue_number=number,
            issue_state=str(issue.get("state") or "").upper() or None,
            issue_title=_optional_text(issue.get("title")),
            issue_url=_optional_text(issue.get("url")),
            risk=risk,
            decision_needed=_optional_text(decision),
            failing=tuple(failing),
            digest=digest,
        )

    def summary(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "risk": self.risk,
            "decision_needed": self.decision_needed,
            "failing": list(self.failing),
            "error": self.error,
            "digest": self.digest or None,
        }


def _optional_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


# -- request and result --------------------------------------------------------


@dataclass(frozen=True)
class AdmissionRequest:
    ref: ExternalRef
    issue_number: int
    base_sha: str
    agent_id: str
    workspace: str = WORKSPACE_EXTERNAL
    worktree_path: str | None = None
    lease_seconds: int = DEFAULT_LEASE_SECONDS
    requested_by: str | None = None
    branch_leaf: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ref, ExternalRef):
            raise AdmissionInputError("ref must be an ExternalRef")
        _require_issue_number(self.issue_number)
        if not isinstance(self.base_sha, str) or _FULL_SHA.fullmatch(self.base_sha) is None:
            raise AdmissionInputError("base_sha must be a full lowercase 40-hex commit SHA")
        if not isinstance(self.agent_id, str) or _NAME.fullmatch(self.agent_id) is None:
            raise AdmissionInputError("agent_id must match [a-z][a-z0-9-]{0,31}")
        if self.workspace not in WORKSPACE_MODES:
            raise AdmissionInputError(f"workspace must be one of {', '.join(WORKSPACE_MODES)}")
        if self.workspace == WORKSPACE_CONTROLLER:
            if not isinstance(self.worktree_path, str) or not self.worktree_path.startswith("/"):
                raise AdmissionInputError(
                    "controller workspace mode needs an absolute worktree_path"
                )
        elif self.worktree_path is not None:
            raise AdmissionInputError("external workspace mode takes no worktree_path")
        lease = self.lease_seconds
        if isinstance(lease, bool) or not isinstance(lease, int) or not (
            60 <= lease <= MAX_LEASE_SECONDS
        ):
            raise AdmissionInputError(
                f"lease_seconds must be an integer in [60, {MAX_LEASE_SECONDS}]"
            )
        if self.requested_by is not None and (
            not isinstance(self.requested_by, str)
            or _REQUESTER.fullmatch(self.requested_by) is None
        ):
            raise AdmissionInputError("requested_by must be a GitHub-style login")
        if self.branch_leaf is not None and (
            not isinstance(self.branch_leaf, str) or _LEAF.fullmatch(self.branch_leaf) is None
        ):
            raise AdmissionInputError("branch_leaf must be one plain Git ref segment")

    @property
    def worktree(self) -> str:
        if self.workspace == WORKSPACE_CONTROLLER and self.worktree_path is not None:
            return self.worktree_path
        return self.ref.external_worktree


@dataclass(frozen=True)
class AdmissionResult:
    decision: str
    reason: str
    ref: ExternalRef
    issue_number: int
    work_item_id: str | None = None
    claim: ClaimRecord | None = None
    risk: str | None = None
    replayed: bool = False
    intake: IntakeReport | None = None
    workspace: str | None = None
    delivery_fragment: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.decision]

    def as_dict(self) -> dict[str, Any]:
        claim = self.claim
        payload: dict[str, Any] = {
            "schema_version": RESULT_SCHEMA_VERSION,
            "command": "admit",
            "decision": self.decision,
            "exit_code": self.exit_code,
            "reason": self.reason,
            "frontdesk": self.ref.frontdesk,
            "ticket": self.ref.ticket,
            "run_id": self.ref.run_id,
            "issue": self.issue_number,
            "work_item_id": self.work_item_id,
            "claim_id": claim.id if claim else None,
            "branch": claim.branch if claim else None,
            "base_sha": claim.base_sha if claim else None,
            "lease_expires_at": claim.lease_expires_at if claim else None,
            "workspace": self.workspace,
            "risk": self.risk,
            "replayed": self.replayed,
            "intake": self.intake.summary() if self.intake else None,
            "delivery_fragment": self.delivery_fragment,
        }
        payload.update(self.extra)
        return payload


def render_delivery_fragment(
    *, ref: ExternalRef, issue_number: int, claim: ClaimRecord
) -> str:
    """The front-desk-neutral delivery requirements injected into the agent."""
    lines = [
        "## 交付须知（groundwork admit）",
        "",
        f"- 准入：Issue #{issue_number}，工单 `{ref.frontdesk}/{ref.ticket}`，"
        f"Claim `{claim.id}`。",
        f"- 从基线提交 `{claim.base_sha}` 开始，只在分支 `{claim.branch}` 上提交；"
        "不要改用其他分支名，也不要改写该分支已有的历史。",
        f"- 只开 Draft PR，正文写 `Refs #{issue_number}`；"
        "不要用 `Closes`/`Fixes` 关闭 Issue。",
        "- 不要合并 PR，不要开启自动合并，不要把 Draft PR 改为 ready；"
        "这些动作只属于人工验收。",
        "- PR 能否进入验收由 groundwork 的 `gate` 在固定 head SHA 上重新验证后决定；"
        "你自报的测试结果、截图和日志都不作为证据。",
        "- 若改动验证面（`.agents/verification/`、`.agents/policy/`、`verify_repo.py`、"
        "L2 规范文件），`gate` 的结论会强制为“需人工”。",
        f"- 租约到期：`{claim.lease_expires_at}`（UTC）。到期前无法交付时停止工作，"
        "并在工单中说明原因。",
    ]
    return "\n".join(lines) + "\n"


# -- lookup --------------------------------------------------------------------


def _added_work_items(store: ControlStore) -> list[tuple[int, str, str]]:
    found: list[tuple[int, str, str]] = []
    for event in store.events():
        if event["kind"] != "work_item.added":
            continue
        match = _WORK_ITEM_SUBJECT.fullmatch(str(event["subject"]))
        if match is None:
            continue
        work_item_id = str(event["subject"]).split(":", 1)[1]
        found.append((int(match.group("issue")), match.group("key"), work_item_id))
    return found


def _claims_by_work_item(store: ControlStore) -> dict[str, list[str]]:
    claims: dict[str, list[str]] = {}
    for event in store.events():
        if event["kind"] != "work_item.claimed":
            continue
        subject = str(event["subject"])
        if not subject.startswith("work_item:fd-"):
            continue
        claim_id = event["payload"].get("claim_id")
        if isinstance(claim_id, str):
            claims.setdefault(subject.split(":", 1)[1], []).append(claim_id)
    return claims


def _lease_live(claim: ClaimRecord) -> bool:
    return claim.state == "active" and utc_now() < from_iso(claim.lease_expires_at)


def list_admissions(store: ControlStore) -> list[dict[str, Any]]:
    """Read-only view of every front desk admission recorded in this store."""
    claims = _claims_by_work_item(store)
    rows: list[dict[str, Any]] = []
    for issue, key, work_item_id in _added_work_items(store):
        entry: dict[str, Any] = {
            "issue": issue,
            "key": key,
            "work_item_id": work_item_id,
            "work_item_state": store.work_item_state(work_item_id),
            "claims": [],
        }
        for claim_id in claims.get(work_item_id, []):
            claim = store.get_claim(claim_id)
            entry["claims"].append(
                {
                    "claim_id": claim.id,
                    "run_id": claim.run_id,
                    "state": claim.state,
                    "lease_live": _lease_live(claim),
                    "branch": claim.branch,
                    "base_sha": claim.base_sha,
                    "worktree": claim.worktree,
                    "lease_expires_at": claim.lease_expires_at,
                }
            )
        rows.append(entry)
    return rows


# -- admit ---------------------------------------------------------------------


def _result(
    request: AdmissionRequest,
    decision: str,
    reason: str,
    **kwargs: Any,
) -> AdmissionResult:
    return AdmissionResult(
        decision=decision,
        reason=reason,
        ref=request.ref,
        issue_number=request.issue_number,
        **kwargs,
    )


def _admitted(
    request: AdmissionRequest,
    claim: ClaimRecord,
    work_item_id: str,
    *,
    replayed: bool,
    risk: str | None,
    intake: IntakeReport | None,
) -> AdmissionResult:
    workspace = (
        WORKSPACE_EXTERNAL
        if claim.worktree.startswith(EXTERNAL_WORKTREE_PREFIX)
        else WORKSPACE_CONTROLLER
    )
    return _result(
        request,
        ADMITTED,
        "existing admission for this ticket" if replayed else "admitted",
        work_item_id=work_item_id,
        claim=claim,
        risk=risk,
        replayed=replayed,
        intake=intake,
        workspace=workspace,
        delivery_fragment=render_delivery_fragment(
            ref=request.ref, issue_number=request.issue_number, claim=claim
        ),
    )


def _existing(store: ControlStore, request: AdmissionRequest) -> AdmissionResult | None:
    """Answer a repeated ticket from the store, or None to continue admission."""
    key = request.ref.key
    mine = [item for item in _added_work_items(store) if item[1] == key]
    if not mine:
        return None
    issue, _, work_item_id = mine[0]
    if issue != request.issue_number:
        return _result(
            request,
            NOT_ADMITTED,
            f"ticket {request.ref.frontdesk}/{request.ref.ticket} is already bound"
            f" to Issue #{issue}",
            work_item_id=work_item_id,
        )
    claim = store.active_claim(work_item_id)
    if claim is not None:
        if claim.run_id != request.ref.run_id:
            return _result(
                request,
                NOT_ADMITTED,
                f"work item {work_item_id} is claimed by another run",
                work_item_id=work_item_id,
            )
        if not _lease_live(claim):
            return _result(
                request,
                NOT_ADMITTED,
                f"the lease of claim {claim.id} expired at {claim.lease_expires_at};"
                " it keeps blocking the Issue until it is settled (`frontdesk.py"
                " settle`, Requirement #5 W3b) or retired through the controller"
                " cleanup path; then request again with a new ticket",
                work_item_id=work_item_id,
                claim=claim,
            )
        mismatch = _replay_mismatch(request, claim)
        if mismatch is not None:
            return _result(
                request,
                NOT_ADMITTED,
                f"this ticket was admitted with different parameters ({mismatch});"
                " repeat the original request or use a new ticket",
                work_item_id=work_item_id,
                claim=claim,
            )
        return _admitted(
            request, claim, work_item_id, replayed=True, risk=None, intake=None
        )
    state = store.work_item_state(work_item_id)
    if state in ("PLANNED", "READY"):
        return None  # an interrupted admission; resume it
    return _result(
        request,
        NOT_ADMITTED,
        f"the admission of this ticket is closed (work item {state});"
        " a new request needs a new ticket",
        work_item_id=work_item_id,
    )


def _replay_mismatch(request: AdmissionRequest, claim: ClaimRecord) -> str | None:
    """Name the first request field that contradicts the recorded claim.

    The base SHA is deliberately not compared: a replay usually re-resolves a
    moving base ref, and the claim's base is the one the result reports.
    """
    if claim.worktree != request.worktree:
        return f"workspace {claim.worktree!r}, requested {request.worktree!r}"
    if not claim.branch.startswith(f"{request.agent_id}/"):
        return f"branch {claim.branch!r}, requested agent {request.agent_id!r}"
    if request.branch_leaf is not None:
        expected = f"{request.agent_id}/{request.issue_number}/{request.branch_leaf}"
        if claim.branch != expected:
            return f"branch {claim.branch!r}, requested {expected!r}"
    elif claim.branch.count("/") != 1:
        return f"branch {claim.branch!r} was admitted with a branch leaf"
    return None


def _recorded_risk(store: ControlStore, envelope_id: str) -> str | None:
    for event in store.events():
        if event["kind"] == "envelope.registered" and event["subject"] == (
            f"envelope:{envelope_id}"
        ):
            value = event["payload"].get("risk_ceiling")
            return str(value) if value is not None else None
    return None


def _competing_claim(store: ControlStore, request: AdmissionRequest) -> str | None:
    for issue, key, work_item_id in _added_work_items(store):
        if issue != request.issue_number or key == request.ref.key:
            continue
        claim = store.active_claim(work_item_id)
        if claim is not None:
            return f"Issue #{issue} already has active claim {claim.id} ({claim.run_id})"
    return None


def _decide(request: AdmissionRequest, intake: IntakeReport) -> tuple[str, str] | None:
    if intake.verdict == "UNAVAILABLE":
        return UNAVAILABLE, intake.error or "intake readiness was unavailable"
    if intake.issue_number != request.issue_number:
        return UNAVAILABLE, (
            f"intake evaluated Issue #{intake.issue_number},"
            f" not #{request.issue_number}"
        )
    if intake.verdict == "NOT_ADMISSIBLE":
        return NOT_ADMITTED, intake.decision_needed or "the Issue fails its intake contract"
    if intake.verdict == "NEEDS_HUMAN":
        return NEEDS_HUMAN, intake.decision_needed or "intake needs a human decision"
    if intake.issue_state != "OPEN":
        return NOT_ADMITTED, f"Issue #{request.issue_number} is {intake.issue_state}, not OPEN"
    if intake.risk is None or _RISK.fullmatch(intake.risk) is None:
        return UNAVAILABLE, "an ADMISSIBLE intake report must classify the risk"
    if int(intake.risk[1]) > int(FRONTDESK_RISK_CEILING[1]):
        return NEEDS_HUMAN, (
            f"risk {intake.risk} is above the front desk ceiling"
            f" {FRONTDESK_RISK_CEILING} (ADR-016 rule 10); deliver it through a"
            " human-led session"
        )
    return None


def admit(
    store: ControlStore,
    request: AdmissionRequest,
    *,
    intake: Callable[[], IntakeReport],
) -> AdmissionResult:
    """Admit one ticket, or explain why not. The caller holds the controller lock.

    `intake` is called only when the ticket has no recorded admission yet, so a
    replay after the front desk already opened its PR (which intake would
    report as an active Claim) still returns the original admission.
    """
    existing = _existing(store, request)
    if existing is not None:
        return existing
    report = intake()
    if not isinstance(report, IntakeReport):
        raise ControlPlaneError("intake must return an IntakeReport")
    refused = _decide(request, report)
    if refused is not None:
        decision, reason = refused
        return _result(request, decision, reason, risk=report.risk, intake=report)
    competing = _competing_claim(store, request)
    if competing is not None:
        return _result(request, NOT_ADMITTED, competing, risk=report.risk, intake=report)

    ids = admission_ids(request.ref, request.issue_number)
    recorded = _recorded_risk(store, ids.envelope_id)
    if recorded is not None and recorded != report.risk:
        return _result(
            request,
            NEEDS_HUMAN,
            f"an interrupted admission froze envelope {ids.envelope_id} at"
            f" {recorded}, but intake now reports {report.risk}",
            risk=report.risk,
            intake=report,
        )
    requester = request.requested_by or "unknown"
    try:
        store.record_requirement(
            ids.requirement_id,
            title=(
                f"front desk {request.ref.frontdesk}/{request.ref.ticket}"
                f" for Issue #{request.issue_number}, requested by {requester}"
            ),
            contract_digest=report.digest,
        )
    except DuplicateRecord:
        pass
    try:
        store.register_envelope(
            ids.envelope_id,
            requirement_id=ids.requirement_id,
            risk_ceiling=report.risk or FRONTDESK_RISK_CEILING,
            max_work_items=1,
            allowed_issue_classes=(FRONTDESK_ISSUE_CLASS,),
            closure_authority="human",
        )
    except DuplicateRecord:
        pass
    try:
        store.freeze_envelope(ids.envelope_id)
    except ImmutableEnvelope:
        pass
    try:
        store.create_work_graph(
            ids.graph_id, requirement_id=ids.requirement_id, envelope_id=ids.envelope_id
        )
    except DuplicateRecord:
        pass
    try:
        store.work_item_state(ids.work_item_id)
    except UnknownRecord:
        # The envelope admits one item, so its capacity check would fire
        # before the duplicate check on a resumed admission: look first.
        store.add_work_item(
            ids.work_item_id,
            graph_id=ids.graph_id,
            title=f"#{request.issue_number} {report.issue_title or ''}".strip(),
            issue_class=FRONTDESK_ISSUE_CLASS,
        )
    if store.work_item_state(ids.work_item_id) == "PLANNED":
        store.transition_work_item(ids.work_item_id, "READY", expected_state="PLANNED")
    claim = store.claim(
        ids.work_item_id,
        run_id=request.ref.run_id,
        base_sha=request.base_sha,
        branch=branch_for(
            request.agent_id, request.issue_number, report.issue_title, request.branch_leaf
        ),
        worktree=request.worktree,
        lease_seconds=request.lease_seconds,
    )
    return _admitted(
        request,
        claim,
        ids.work_item_id,
        replayed=False,
        risk=report.risk,
        intake=report,
    )


__all__ = [
    "ADMITTED",
    "DEFAULT_LEASE_SECONDS",
    "EXIT_CODES",
    "EXTERNAL_WORKTREE_PREFIX",
    "FRONTDESK_ISSUE_CLASS",
    "FRONTDESK_RISK_CEILING",
    "MAX_LEASE_SECONDS",
    "NEEDS_HUMAN",
    "NOT_ADMITTED",
    "RESULT_SCHEMA_VERSION",
    "UNAVAILABLE",
    "WORKSPACE_CONTROLLER",
    "WORKSPACE_EXTERNAL",
    "WORKSPACE_MODES",
    "AdmissionIds",
    "AdmissionInputError",
    "AdmissionRequest",
    "AdmissionResult",
    "ExternalRef",
    "IntakeReport",
    "admission_ids",
    "admit",
    "branch_for",
    "list_admissions",
    "render_delivery_fragment",
]
