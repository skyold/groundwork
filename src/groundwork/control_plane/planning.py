"""Explainable work tracking decisions and stable finding dedupe keys.

E1 evidence 8 (doc/08 section 13): the controller must be able to explain why
a temporary WorkItem needs a persistent issue or not, every finding must carry
evidence, and duplicate findings must collapse to one stable dedupe key. This
module is pure and deterministic: it never reads the clock, the environment,
the filesystem, or the network.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Callable, Mapping, Sequence

from .errors import InvalidFinding, InvalidPlanningInput
from .store import canonical_payload, payload_digest

TRACKING_POLICY_VERSION = "tracking-policy-v2"
FINDING_POLICY_VERSION = "finding-dedupe-v2"
PERSISTENT_ISSUE = "persistent_issue"
LOCAL_WORK_ITEM = "local_work_item"
TRACKING_MODES = (PERSISTENT_ISSUE, LOCAL_WORK_ITEM)
LOCAL_RULE_ID = "single-run-local"
FINDING_SEVERITIES = ("critical", "high", "medium", "low")
FINDING_EVIDENCE_KINDS = ("receipt", "test", "log", "issue", "document", "report")
# A digest is exactly 64 lowercase hex characters. fullmatch() is required
# because "$" also matches immediately before a trailing newline, so a digest
# with a trailing newline (or any other surrounding whitespace) used to pass.
_SHA256 = re.compile(r"[0-9a-f]{64}")
# Every candidate Finding binds the immutable commit that was inspected. A git
# commit is spelled as exactly 40 lowercase hex characters: an abbreviated SHA
# names more than one commit over time, and an uppercase spelling would make two
# reports of the same commit look like two different targets. Only the canonical
# full spelling is accepted, so the binding is unambiguous.
TARGET_SHA_LENGTH = 40
_TARGET_SHA = re.compile(r"[0-9a-f]{%d}" % TARGET_SHA_LENGTH)
# Issue and Pull numbers are positive integers: "#0", "/issues/0", and
# "/pull/0" are not addresses, and a leading zero ("#01") is not a GitHub form.
_ISSUE_NUMBER = r"[1-9][0-9]*"
_ISSUE_TOKEN = (
    r"(?:#" + _ISSUE_NUMBER + r"|https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/"
    r"(?:issues|pull)/" + _ISSUE_NUMBER + r")"
)
# References are matched line by line: a token must start at the string start or
# right after a newline (the (^|\n) anchoring, expressed as a lookbehind so the
# newline itself is not consumed) and must end at a line boundary. The caller
# then requires the matches to cover every byte, so a trailing newline, a
# leading newline, an indented line, or a trailing space is rejected instead of
# being silently swallowed by the pattern.
_ISSUE_REFERENCE = re.compile(r"(?:^|(?<=\n))" + _ISSUE_TOKEN + r"(?=\n|\Z)")
# A receipt reference is exactly one token: a digest or a .json path.
_RECEIPT_REFERENCE = re.compile(r"(?:[0-9a-f]{64}|[A-Za-z0-9_./-]+\.json)")
_DIGEST_KINDS = ("test", "log", "document", "report")
# ISO8601 dates and date-times with optional fractional seconds and zone. Two
# reports of one defect usually differ only by what time they were observed, so
# these patterns are replaced with a placeholder before the message enters the
# dedupe key. _OBSERVED_AT only proves the shape of the explicit
# Finding.observed_at field; shape alone accepts "2026-13-45T99:99:99Z", so
# _is_observed_at() parses the value as well.
_ISO8601_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?"
    r"(?:Z|[+-]\d{2}:?\d{2})?)?"
)
# A date-time must carry Z or an explicit offset: an observation time without a
# zone cannot be ordered against other evidence, so it is not a timestamp here.
_OBSERVED_AT = re.compile(
    r"\d{4}-\d{2}-\d{2}"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?"
    r"(?:Z|[+-]\d{2}:?\d{2}))?"
)


def _is_observed_at(value: str) -> bool:
    """True only for a real ISO8601 date or zoned date-time.

    The pattern proves the spelling only. Parsing with the standard library
    then applies the real calendar (month 1-12, that month's own day count
    including leap years) and the real clock ranges (hour 0-23, minute and
    second 0-59), so "2026-02-29" and "2026-04-31" are rejected while
    "2028-02-29" is accepted. March 32nd and hour 24 never pass. Surrounding
    whitespace is rejected instead of trimmed, so one observation has exactly
    one spelling instead of two.
    """
    if value != value.strip() or not _OBSERVED_AT.fullmatch(value):
        return False
    try:
        if "T" in value or " " in value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.tzinfo is not None and parsed.utcoffset() is not None
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _text(label: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidPlanningInput(f"{label} must be a non-empty string")
    return value.strip()


def _finding_text(label: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidFinding(f"{label} must be a non-empty string")
    return value.strip()


def _evidence_reference(label: str, value: Any) -> str:
    """Return the reference unchanged, rejecting any surrounding whitespace.

    Evidence must have exactly one byte spelling per record. Stripping would
    make " #28" and "#28" both valid while keeping two different payloads, so a
    format perturbation could still split or duplicate the evidence; the value
    is therefore rejected instead of normalized.
    """
    if not isinstance(value, str) or not value.strip():
        raise InvalidFinding(f"{label} must be a non-empty string")
    if value != value.strip():
        raise InvalidFinding(
            f"{label} must not carry leading or trailing whitespace"
        )
    return value


def validate_target_sha(value: Any) -> str:
    """Return value only when it is a full 40-character lowercase commit SHA.

    The target SHA binds a finding to the immutable commit that produced it. A
    missing, abbreviated, uppercase, or non-hex value is rejected with
    InvalidFinding before any object can be built, so a candidate finding can
    never enter the control plane without an unambiguous target. The value is
    returned verbatim: rejecting rather than normalizing keeps one spelling per
    commit and avoids silently repairing untrusted input.
    """
    if not isinstance(value, str) or not value:
        raise InvalidFinding(
            "finding target_sha must be a 40 lowercase hex string"
        )
    # fullmatch, not match: "$" would also accept a trailing newline, and
    # match() would accept a 40-character prefix of a longer string.
    if not _TARGET_SHA.fullmatch(value):
        raise InvalidFinding(
            "finding target_sha must be 40 lowercase hex characters"
        )
    return value


def _is_issue_reference(value: str) -> bool:
    """True when every line of value is one whole Issue or Pull reference."""
    position = 0
    for match in _ISSUE_REFERENCE.finditer(value):
        if match.start() != position:
            return False
        position = match.end()
        if position == len(value):
            return True
        # The lookbehind does not consume the separator; exactly one newline
        # must sit between two adjacent tokens.
        if value[position] != "\n":
            return False
        position += 1
    return False


def _flag(label: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise InvalidPlanningInput(f"{label} must be a boolean")
    return value


def _count(label: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidPlanningInput(f"{label} must be an integer")
    if value < 1:
        raise InvalidPlanningInput(f"{label} must be at least 1")
    return value


@dataclass(frozen=True)
class TrackingRequest:
    """The facts the controller knows before it picks a tracking mode."""

    work_item_id: str
    issue_class: str
    planned_runs: int = 1
    requires_human_acceptance: bool = False
    is_requirement_level: bool = False
    external_traceability_required: bool = False
    independent_scheduling_required: bool = False
    multi_agent_collaboration: bool = False
    long_term_tracking: bool = False
    external_decision_required: bool = False
    fix_outside_parent_pr: bool = False

    def payload(self) -> dict[str, Any]:
        return {
            "work_item_id": _text("work_item_id", self.work_item_id),
            "issue_class": _text("issue_class", self.issue_class),
            "planned_runs": _count("planned_runs", self.planned_runs),
            "requires_human_acceptance": _flag(
                "requires_human_acceptance", self.requires_human_acceptance
            ),
            "is_requirement_level": _flag(
                "is_requirement_level", self.is_requirement_level
            ),
            "external_traceability_required": _flag(
                "external_traceability_required", self.external_traceability_required
            ),
            "independent_scheduling_required": _flag(
                "independent_scheduling_required", self.independent_scheduling_required
            ),
            "multi_agent_collaboration": _flag(
                "multi_agent_collaboration", self.multi_agent_collaboration
            ),
            "long_term_tracking": _flag(
                "long_term_tracking", self.long_term_tracking
            ),
            "external_decision_required": _flag(
                "external_decision_required", self.external_decision_required
            ),
            "fix_outside_parent_pr": _flag(
                "fix_outside_parent_pr", self.fix_outside_parent_pr
            ),
        }


@dataclass(frozen=True)
class TrackingPlan:
    work_item_id: str
    mode: str
    rule_id: str
    rationale: str
    policy_version: str
    inputs_digest: str


@dataclass(frozen=True)
class TrackingRule:
    rule_id: str
    rationale: str
    predicate: Callable[[Mapping[str, Any]], bool]


TRACKING_RULES: tuple[TrackingRule, ...] = (
    TrackingRule(
        "requirement-level",
        "a top-level requirement is the durable anchor shared by its work items",
        lambda payload: payload["is_requirement_level"],
    ),
    TrackingRule(
        "human-acceptance",
        "human acceptance needs a traceable artifact outside the local run",
        lambda payload: payload["requires_human_acceptance"],
    ),
    TrackingRule(
        "multi-run",
        "the work item is planned to span more than one run",
        lambda payload: payload["planned_runs"] > 1,
    ),
    TrackingRule(
        "independent-scheduling",
        "the work needs its own schedule outside the current run",
        lambda payload: payload["independent_scheduling_required"],
    ),
    TrackingRule(
        "multi-agent-collaboration",
        "more than one person or agent must coordinate on the work",
        lambda payload: payload["multi_agent_collaboration"],
    ),
    TrackingRule(
        "long-term-tracking",
        "the work must stay observable beyond the current delivery horizon",
        lambda payload: payload["long_term_tracking"],
    ),
    TrackingRule(
        "external-decision",
        "an external decision must be recorded and followed up across runs",
        lambda payload: payload["external_decision_required"],
    ),
    TrackingRule(
        "fix-outside-parent-pr",
        "the fix cannot land inside the parent pull request",
        lambda payload: payload["fix_outside_parent_pr"],
    ),
    TrackingRule(
        "external-traceability",
        "an external reader must be able to follow the work without the local store",
        lambda payload: payload["external_traceability_required"],
    ),
)


def plan_tracking(request: TrackingRequest) -> TrackingPlan:
    """Return the first matching rule, or the explainable local default."""
    if not isinstance(request, TrackingRequest):
        raise InvalidPlanningInput("request must be a TrackingRequest")
    payload = request.payload()
    digest = payload_digest(payload)
    for rule in TRACKING_RULES:
        if rule.predicate(payload):
            return TrackingPlan(
                work_item_id=payload["work_item_id"],
                mode=PERSISTENT_ISSUE,
                rule_id=rule.rule_id,
                rationale=rule.rationale,
                policy_version=TRACKING_POLICY_VERSION,
                inputs_digest=digest,
            )
    return TrackingPlan(
        work_item_id=payload["work_item_id"],
        mode=LOCAL_WORK_ITEM,
        rule_id=LOCAL_RULE_ID,
        rationale=(
            "no persistent-issue condition holds: the item fits in one run and"
            " needs no human acceptance, independent schedule, multi-agent"
            " collaboration, long-term tracking, external decision, fix outside"
            " the parent pull request, cross-run tracking, or external"
            " traceability"
        ),
        policy_version=TRACKING_POLICY_VERSION,
        inputs_digest=digest,
    )


@dataclass(frozen=True)
class FindingEvidence:
    """One evidence record: a strict reference plus an optional digest.

    References and digests are stored verbatim; surrounding whitespace is
    rejected rather than trimmed so the same evidence has exactly one spelling.

    target_sha optionally pins the evidence itself to the immutable commit it
    was observed on. It is None on a freshly constructed record and inherits the
    owning Finding's target_sha implicitly; dedupe materializes the binding on
    every merged record, so a finding folded from several commits still says
    exactly which commit produced each piece of proof.
    """

    kind: str
    reference: str
    sha256: str | None = None
    target_sha: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in FINDING_EVIDENCE_KINDS:
            raise InvalidFinding(
                f"finding evidence kind must be one of {', '.join(FINDING_EVIDENCE_KINDS)}"
            )
        reference = _evidence_reference(
            "finding evidence reference", self.reference
        )
        if self.sha256 is not None:
            # Validate the shape before handing the value to re: a non-string
            # (int, bytes, ...) would otherwise raise TypeError from fullmatch()
            # and escape as a programming error instead of InvalidFinding.
            if not isinstance(self.sha256, str) or not self.sha256:
                raise InvalidFinding(
                    "finding evidence sha256 must be a 64 lowercase hex string"
                )
            # fullmatch, not match: "$" would also accept a trailing newline.
            if not _SHA256.fullmatch(self.sha256):
                raise InvalidFinding(
                    "finding evidence sha256 must be 64 lowercase hex characters"
                )
        if self.target_sha is not None:
            validate_target_sha(self.target_sha)
        if self.kind in _DIGEST_KINDS:
            if self.sha256 is None:
                raise InvalidFinding(
                    f"{self.kind} evidence needs a 64 lowercase hex sha256 digest"
                )
            return
        if self.kind == "issue":
            if not _is_issue_reference(reference):
                raise InvalidFinding(
                    "issue evidence must reference an Issue number or an Issue/Pull URL"
                )
            return
        if not _RECEIPT_REFERENCE.fullmatch(reference):
            raise InvalidFinding(
                "receipt evidence must reference a 64 hex digest or a .json receipt path"
            )

    def payload(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "reference": self.reference,
            "sha256": self.sha256,
            "target_sha": self.target_sha,
        }


@dataclass(frozen=True)
class Finding:
    """A review or validation finding with mandatory evidence.

    target_sha is mandatory: every candidate finding must name the immutable
    commit it was raised against (doc/08 section 7.3), so a finding can never be
    detached from the code that was actually inspected. It is required at
    construction time and validated as 40 lowercase hex characters; a missing or
    malformed value raises InvalidFinding and nothing is created.

    line, observed_at, and run_id are explicit metadata fields. They are
    validated and retained on the finding, but they never enter the dedupe key:
    the same defect seen at another line, observed at another time, or reported
    by another run must collapse onto one identity. target_sha likewise never
    enters the key: the same defect reproduced on two commits is one defect, and
    the merged finding retains each commit's evidence. path is a
    repository-relative path only; a ":line" suffix is rejected so a line number
    cannot leak into the key through the path instead.

    run_id is the optional ValidationRun identity. The control plane currently
    stores no ValidationRun registry, so it cannot cross-check the value against
    a recorded run; the caller supplies it and it is preserved verbatim for the
    controller and validator to reconcile. When a queryable registry exists this
    is the single place to add the consistency check.
    """

    rule_id: str
    path: str
    message: str
    evidence: tuple[FindingEvidence, ...]
    target_sha: str | None = None
    severity: str = "medium"
    line: int | None = None
    observed_at: str | None = None
    run_id: str | None = None

    def __post_init__(self) -> None:
        _finding_text("finding rule_id", self.rule_id)
        _finding_text("finding path", self.path)
        _finding_text("finding message", self.message)
        if self.target_sha is None:
            raise InvalidFinding(
                "finding target_sha is required: bind the finding to the"
                " immutable commit it was raised against"
            )
        validate_target_sha(self.target_sha)
        if self.severity not in FINDING_SEVERITIES:
            raise InvalidFinding(
                f"finding severity must be one of {', '.join(FINDING_SEVERITIES)}"
            )
        if not isinstance(self.evidence, tuple) or not self.evidence:
            raise InvalidFinding("a finding requires at least one evidence record")
        for item in self.evidence:
            if not isinstance(item, FindingEvidence):
                raise InvalidFinding("finding evidence must be FindingEvidence records")
        if self.line is not None:
            if isinstance(self.line, bool) or not isinstance(self.line, int):
                raise InvalidFinding("finding line must be a positive integer or None")
            if self.line < 1:
                raise InvalidFinding("finding line must be a positive integer or None")
        if self.observed_at is not None:
            if not isinstance(self.observed_at, str) or not _is_observed_at(
                self.observed_at
            ):
                raise InvalidFinding(
                    "finding observed_at must be a real ISO8601 date or zoned"
                    " date-time or None"
                )
        if self.run_id is not None:
            _finding_text("finding run_id", self.run_id)


def _normalize_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = re.sub(r"/{2,}", "/", cleaned)
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned):
        raise InvalidFinding("finding path must be relative and must not escape its root")
    if ":" in cleaned:
        # "src/app.py:10" is a location, not a path. Accepting it would put a
        # line number back into the dedupe key, so callers must use the
        # explicit Finding.line field instead.
        raise InvalidFinding(
            "finding path must be repository-relative without a line suffix;"
            " record line numbers in the line field"
        )
    segments = [part for part in cleaned.split("/") if part not in ("", ".")]
    if any(part == ".." for part in segments):
        raise InvalidFinding("finding path must be relative and must not escape its root")
    if not segments:
        raise InvalidFinding("finding path must be a non-empty relative path")
    return "/".join(segments)


def _normalize_message(message: str) -> str:
    """Remove timestamps and collapse whitespace so a rerun keeps one identity.

    Two reports of the same defect usually differ only by when the reviewer
    looked at it. ISO8601 dates and date-times are replaced with one placeholder
    and all whitespace is collapsed, so neither observation time nor line
    wrapping can split a finding. The remainder of the message still matters:
    after normalization, messages with different content keep different keys.
    """
    without_timestamps = _ISO8601_TIMESTAMP.sub("<timestamp>", message)
    return " ".join(without_timestamps.split())


def finding_dedupe_key(finding: Finding) -> str:
    """Stable key over rule, normalized path, and normalized message only.

    line, observed_at, run_id, target_sha, and evidence (including evidence kind,
    the sha256 digest, and any per-evidence target_sha) are deliberately
    excluded: they change between reruns of the same defect and belong in
    evidence, not in the identity of a finding. Dedupe then merges the reports
    without dropping any commit binding.
    Timestamps embedded in the message are normalized out for the same reason,
    and a path carrying a ":line" suffix is rejected rather than hashed.
    """
    if not isinstance(finding, Finding):
        raise InvalidFinding("finding must be a Finding")
    payload = {
        "policy_version": FINDING_POLICY_VERSION,
        "rule_id": _finding_text("finding rule_id", finding.rule_id),
        "path": _normalize_path(finding.path),
        "message": _normalize_message(_finding_text("finding message", finding.message)),
    }
    return hashlib.sha256(canonical_payload(payload).encode("utf-8")).hexdigest()


def _severity_rank(severity: str) -> int:
    return FINDING_SEVERITIES.index(severity)


def _bound_evidence(
    item: FindingEvidence, target_sha: str | None
) -> FindingEvidence:
    """Return evidence pinned to target_sha, unless it already names a commit.

    Evidence with no explicit target_sha inherits its owning finding's target;
    materializing the binding here is what keeps it from being silently
    reassigned to the merged finding's target when two commits are folded
    together. An explicit binding is never overwritten.
    """
    if item.target_sha is not None or target_sha is None:
        return item
    return replace(item, target_sha=target_sha)


def _merged_finding(first: Finding, duplicate: Finding) -> Finding:
    """Collapse one duplicate key into one finding with all distinct evidence.

    The earliest finding keeps its rule, path, message, and target_sha (they
    define the dedupe key or the finding's own binding). New evidence from the
    duplicate is appended in encounter order, and the highest severity wins: a
    repeated defect must not be downgraded by the first report that happened to
    be milder.

    The merged finding keeps the first report's commit as its own target_sha,
    and every evidence record is pinned to the commit it was actually observed
    on. Both bindings therefore survive the merge, and because the binding is
    materialized before evidence is compared, the same proof observed twice on
    one commit still collapses to one record even after an intervening merge
    from another commit.
    """
    evidence = [
        _bound_evidence(item, first.target_sha) for item in first.evidence
    ]
    seen = {canonical_payload(item.payload()) for item in evidence}
    for item in duplicate.evidence:
        bound = _bound_evidence(item, duplicate.target_sha)
        serialized = canonical_payload(bound.payload())
        if serialized in seen:
            continue
        seen.add(serialized)
        evidence.append(bound)
    severity = first.severity
    if _severity_rank(duplicate.severity) < _severity_rank(severity):
        severity = duplicate.severity
    return Finding(
        rule_id=first.rule_id,
        path=first.path,
        message=first.message,
        evidence=tuple(evidence),
        target_sha=first.target_sha,
        severity=severity,
        line=first.line,
        observed_at=first.observed_at,
        run_id=first.run_id,
    )


def dedupe_findings(findings: Sequence[Finding]) -> list[Finding]:
    """Return one finding per dedupe key, preserving first-seen order.

    Duplicates are merged rather than dropped: evidence from every report is
    kept, each record stays bound to the target SHA it was observed on, and the
    highest severity is retained, so a rerun (possibly on another commit) can
    add proof or escalate a defect without inventing a second finding.
    """
    order: list[str] = []
    merged: dict[str, Finding] = {}
    for finding in findings:
        key = finding_dedupe_key(finding)
        if key not in merged:
            order.append(key)
            merged[key] = finding
            continue
        merged[key] = _merged_finding(merged[key], finding)
    return [merged[key] for key in order]
