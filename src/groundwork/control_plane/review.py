"""Review-strength selection and acceptance rules for the delivery planes.

The module is deliberately pure: it maps a risk level to the minimum review
tier defined by AGENTS.md section 5, selects an acceptable tier under an
availability map, and refuses to accept anything weaker.  It never calls a
review platform, so unavailable tiers can be represented without being
mistaken for failures or passes.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

from .errors import InvalidReviewInput
from .store import payload_digest

# v2 (ADR-013): R2 requires I2a rather than I2.  Plans recorded under v1 stay
# readable as history but are never re-issued under the new mapping.
REVIEW_POLICY_VERSION = "review-policy-v2"
REVIEW_RECEIPT_VERSION = "review-receipt-v1"
# I2a (ADR-013) is the current automatic tier: an isolated, same-family agent
# review whose qualification is the pinned sealed composition, not a vendor
# baseline.  I2 is retired as a requirement but stays a valid historical
# receipt tier, so it is listed separately and never becomes a plan candidate.
REVIEW_TIERS = ("I0", "I1", "I2a", "I3")
REVIEW_RETIRED_TIERS = ("I2",)
RISK_LEVELS = ("R0", "R1", "R2", "R3")
# A proxy over an inline literal: no mutable backing mapping is left reachable,
# so the policy cannot be downgraded in place by mutating module state.
REQUIRED_REVIEW: Mapping[str, str] = MappingProxyType(
    {"R0": "I0", "R1": "I1", "R2": "I2a", "R3": "I3"}
)
REVIEW_VERDICTS = ("pass", "findings", "unavailable")
REVIEW_STATUSES = ("ready", "blocked")
REVIEW_DECISIONS = ("accepted", "rejected", "unavailable", "invalid")
HEX64_LENGTH = 64
SHA40_LENGTH = 40


def _required_tier(risk: str) -> str:
    """The minimum review tier, resolved without consulting module state."""
    if risk == "R0":
        return "I0"
    if risk == "R1":
        return "I1"
    if risk == "R2":
        return "I2a"
    return "I3"


def _tier_index(tier: str) -> int:
    """Rank a review tier using a local literal, never a rebindable mapping."""
    order = ("I0", "I1", "I2a", "I3")
    if tier == "I2":
        # Retired tier: ranked alongside I2a so that historical receipts and
        # availability entries still sort, but it is never a plan candidate.
        return 2
    if tier not in order:
        raise InvalidReviewInput(f"unknown review tier {tier!r}")
    return order.index(tier)


def _text(label: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidReviewInput(f"{label} must be a non-empty string")
    return value.strip()


def _flag(label: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise InvalidReviewInput(f"{label} must be a boolean")
    return value


def _sha40(label: str, value: Any) -> str:
    if (
        not isinstance(value, str)
        or len(value) != SHA40_LENGTH
        or value.lower() != value
        or any(ch not in "0123456789abcdef" for ch in value)
    ):
        raise InvalidReviewInput(f"{label} must be 40 lowercase hex characters")
    return value


def _hex64(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == HEX64_LENGTH
        and value.lower() == value
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _unavailable_tiers(availability: Mapping[str, bool] | None) -> tuple[str, ...]:
    if availability is None:
        return ()
    if not isinstance(availability, Mapping):
        raise InvalidReviewInput("availability must be a mapping of tier to boolean")
    # Resolve against an inline literal: rebinding the exported REVIEW_TIERS
    # tuple must not admit an unknown availability tier.
    canonical = ("I0", "I1", "I2a", "I3", "I2")
    unavailable: set[str] = set()
    for tier, available in availability.items():
        name = _text("availability tier", tier)
        if name not in canonical:
            raise InvalidReviewInput(f"unknown review tier {name!r}")
        if not _flag(f"availability for {name}", available):
            unavailable.add(name)
    return tuple(sorted(unavailable, key=_tier_index))


def _validate_plan(plan: ReviewPlan) -> None:
    """Re-derive every plan invariant from the current field values.

    A frozen dataclass only blocks normal assignment; object.__setattr__ can
    still rewrite an instance, so neither construction nor a cached digest is
    trusted at judgement time.  The canonical snapshot is rebuilt here from the
    plan's own fields and the payload digest is recomputed from those facts.
    """
    if plan.policy_version != REVIEW_POLICY_VERSION:
        raise InvalidReviewInput(
            "review plan policy version is not the supported version"
        )
    risk_levels = ("R0", "R1", "R2", "R3")
    if plan.risk_level not in risk_levels:
        raise InvalidReviewInput(
            f"plan risk level must be one of {', '.join(risk_levels)}"
        )
    required = _required_tier(plan.risk_level)
    if plan.required_tier != required:
        raise InvalidReviewInput(
            f"{plan.risk_level} requires {required}, not {plan.required_tier}"
        )
    if not isinstance(plan.candidates, tuple) or not plan.candidates:
        raise InvalidReviewInput("plan candidates must be a non-empty tuple")
    canonical = tuple(
        tier
        for tier in ("I0", "I1", "I2a", "I3")
        if _tier_index(tier) >= _tier_index(required)
    )
    if plan.candidates != canonical:
        raise InvalidReviewInput(
            "plan candidates must be the ordered tiers at or above the"
            f" required {required}"
        )
    if not isinstance(plan.unavailable, tuple):
        raise InvalidReviewInput("plan unavailable tiers must be a tuple")
    # Validate each element before any set operation: a malformed element may be
    # unhashable, and the contract error must win over a raw TypeError.
    declared: list[str] = []
    for tier in plan.unavailable:
        if not isinstance(tier, str) or tier not in ("I0", "I1", "I2a", "I3", "I2"):
            raise InvalidReviewInput(
                "plan unavailable tiers must be canonical review tier strings"
            )
        declared.append(tier)
    if plan.unavailable != tuple(
        tier for tier in canonical if tier in declared
    ):
        raise InvalidReviewInput(
            "plan unavailable tiers must be unique candidates in tier order"
        )
    expected_selected = next(
        (tier for tier in plan.candidates if tier not in plan.unavailable),
        None,
    )
    if plan.selected_tier != expected_selected:
        raise InvalidReviewInput(
            "plan selected tier must be the weakest available candidate"
        )
    if plan.status not in ("ready", "blocked"):
        raise InvalidReviewInput("plan status must be one of ready, blocked")
    if (plan.selected_tier is None) != (plan.status == "blocked"):
        raise InvalidReviewInput(
            "a blocked plan selects no tier and a ready plan selects one"
        )
    if not isinstance(plan.rationale, str) or not plan.rationale.strip():
        raise InvalidReviewInput("plan rationale must be a non-empty string")
    _sha40("plan target_sha", plan.target_sha)
    if not _hex64(plan.inputs_digest):
        raise InvalidReviewInput(
            "plan inputs_digest must be 64 lowercase hex characters"
        )
    if plan.inputs_digest != payload_digest(plan.payload()):
        raise InvalidReviewInput(
            "plan inputs_digest does not match the plan facts"
        )


@dataclass(frozen=True)
class ReviewPlan:
    """The acceptable review tiers for one change, and the selected tier."""

    risk_level: str
    required_tier: str
    selected_tier: str | None
    candidates: tuple[str, ...]
    unavailable: tuple[str, ...]
    status: str
    rationale: str
    target_sha: str = ""
    policy_version: str = REVIEW_POLICY_VERSION
    inputs_digest: str = ""

    def __post_init__(self) -> None:
        _validate_plan(self)

    def payload(self) -> dict[str, Any]:
        return {
            "risk_level": self.risk_level,
            "required_tier": self.required_tier,
            "selected_tier": self.selected_tier,
            "candidates": list(self.candidates),
            "unavailable": list(self.unavailable),
            "status": self.status,
            "rationale": self.rationale,
            "target_sha": self.target_sha,
            "policy_version": self.policy_version,
        }


def plan_review(
    risk_level: str,
    *,
    target_sha: str,
    availability: Mapping[str, bool] | None = None,
) -> ReviewPlan:
    """Select the weakest acceptable review tier for one immutable commit."""
    risk = _text("risk level", risk_level)
    target = _sha40("target SHA", target_sha)
    # A local literal: rebinding the exported RISK_LEVELS tuple must not widen
    # the accepted risk levels.
    risk_levels = ("R0", "R1", "R2", "R3")
    if risk not in risk_levels:
        raise InvalidReviewInput(
            f"risk level must be one of {', '.join(risk_levels)}"
        )
    required = _required_tier(risk)
    candidates = tuple(
        tier
        for tier in ("I0", "I1", "I2a", "I3")
        if _tier_index(tier) >= _tier_index(required)
    )
    unavailable = tuple(
        tier for tier in _unavailable_tiers(availability) if tier in candidates
    )
    selected = next(
        (tier for tier in candidates if tier not in unavailable),
        None,
    )
    if selected is None:
        status = "blocked"
        rationale = (
            f"{risk} requires at least {required}; no acceptable tier is"
            " available, and unavailable is neither a failure nor a pass"
        )
    elif selected == required:
        status = "ready"
        rationale = f"{risk} requires {required}; {selected} is available"
    else:
        status = "ready"
        rationale = (
            f"{risk} requires {required}; {required} is unavailable,"
            f" escalated to {selected}"
        )
    base = {
        "risk_level": risk,
        "required_tier": required,
        "selected_tier": selected,
        "candidates": list(candidates),
        "unavailable": list(unavailable),
        "status": status,
        "rationale": rationale,
        "target_sha": target,
        "policy_version": REVIEW_POLICY_VERSION,
    }
    return ReviewPlan(
        risk_level=risk,
        required_tier=required,
        selected_tier=selected,
        candidates=candidates,
        unavailable=unavailable,
        status=status,
        rationale=rationale,
        target_sha=target,
        inputs_digest=payload_digest(base),
    )


def _validate_receipt(receipt: ReviewReceipt) -> None:
    """Re-check receipt content against local literals, never module state."""
    if receipt.receipt_version != REVIEW_RECEIPT_VERSION:
        raise InvalidReviewInput(
            "review receipt version is not the supported version"
        )
    _sha40("receipt target_sha", receipt.target_sha)
    tiers = ("I0", "I1", "I2", "I2a", "I3")
    if receipt.tier not in tiers:
        raise InvalidReviewInput(
            f"receipt tier must be one of {', '.join(tiers)}"
        )
    verdicts = ("pass", "findings", "unavailable")
    if receipt.verdict not in verdicts:
        raise InvalidReviewInput(
            f"receipt verdict must be one of {', '.join(verdicts)}"
        )
    _flag("receipt author_independent", receipt.author_independent)
    _flag("receipt read_only", receipt.read_only)
    if type(receipt.finding_count) is not int or receipt.finding_count < 0:
        raise InvalidReviewInput(
            "receipt finding_count must be a non-negative integer"
        )
    if receipt.verdict == "findings" and receipt.finding_count == 0:
        raise InvalidReviewInput(
            "a findings receipt needs at least one finding"
        )
    if receipt.verdict != "findings" and receipt.finding_count:
        raise InvalidReviewInput("only a findings receipt may carry findings")
    if not isinstance(receipt.run_id, str):
        raise InvalidReviewInput("receipt run_id must be a string")
    if receipt.verdict == "pass" and not receipt.run_id.strip():
        raise InvalidReviewInput("a passing receipt needs a run_id")


@dataclass(frozen=True)
class ReviewReceipt:
    """The canonical content a review run receipt carries.

    The controller parses the artifact produced by the review run into these
    fields.  The digest is recomputed from that content at judgement time, so
    a relabelled outcome cannot reuse the digest of an earlier review.  The
    receipt is untrusted input; the independent anchor is the target SHA the
    controller passes to assess_review.
    """

    target_sha: str
    tier: str
    verdict: str
    run_id: str
    author_independent: bool
    read_only: bool = True
    finding_count: int = 0
    receipt_version: str = REVIEW_RECEIPT_VERSION

    def __post_init__(self) -> None:
        _validate_receipt(self)

    def payload(self) -> dict[str, Any]:
        return {
            "target_sha": self.target_sha,
            "tier": self.tier,
            "verdict": self.verdict,
            "run_id": self.run_id,
            "author_independent": self.author_independent,
            "read_only": self.read_only,
            "finding_count": self.finding_count,
            "receipt_version": self.receipt_version,
        }

    def digest(self) -> str:
        return payload_digest(self.payload())


def _validate_outcome(outcome: ReviewOutcome) -> None:
    """Re-check every outcome field constraint against the current values."""
    # Validate against local literals: rebinding the exported tuples must not
    # widen what an outcome can claim.
    tiers = ("I0", "I1", "I2", "I2a", "I3")
    verdicts = ("pass", "findings", "unavailable")
    if outcome.tier not in tiers:
        raise InvalidReviewInput(
            f"review tier must be one of {', '.join(tiers)}"
        )
    if outcome.verdict not in verdicts:
        raise InvalidReviewInput(
            f"verdict must be one of {', '.join(verdicts)}"
        )
    _flag("author_independent", outcome.author_independent)
    _flag("read_only", outcome.read_only)
    # bool subclasses int; only an exact integer is a finding count.
    if type(outcome.finding_count) is not int or outcome.finding_count < 0:
        raise InvalidReviewInput("finding_count must be a non-negative integer")
    if outcome.verdict == "findings" and outcome.finding_count == 0:
        raise InvalidReviewInput("a findings verdict needs at least one finding")
    if outcome.verdict != "findings" and outcome.finding_count:
        raise InvalidReviewInput("only a findings verdict may carry findings")
    if not isinstance(outcome.run_id, str):
        raise InvalidReviewInput("run_id must be a string")
    _sha40("review target_sha", outcome.target_sha)
    if outcome.verdict == "pass":
        if not outcome.run_id.strip():
            raise InvalidReviewInput("a passing review needs a run_id")
        if outcome.report_digest is None:
            raise InvalidReviewInput("a passing review needs a report_digest")
    if outcome.report_digest is not None:
        if (
            not isinstance(outcome.report_digest, str)
            or len(outcome.report_digest) != HEX64_LENGTH
            or outcome.report_digest.lower() != outcome.report_digest
            or any(ch not in "0123456789abcdef" for ch in outcome.report_digest)
        ):
            raise InvalidReviewInput(
                "report_digest must be 64 lowercase hex characters"
            )
    if outcome.verdict == "pass" and outcome.receipt is None:
        raise InvalidReviewInput("a passing review needs its receipt content")
    receipt = outcome.receipt
    if receipt is not None:
        if not isinstance(receipt, ReviewReceipt):
            raise InvalidReviewInput("review receipt must be a ReviewReceipt")
        # A frozen dataclass can still be rewritten with object.__setattr__;
        # re-derive the receipt facts and digest from the current values.
        _validate_receipt(receipt)
        if outcome.report_digest is None:
            raise InvalidReviewInput(
                "a review receipt must carry its report_digest"
            )
        if outcome.report_digest != receipt.digest():
            raise InvalidReviewInput(
                "report_digest does not match the review receipt content"
            )
        if (
            receipt.target_sha != outcome.target_sha
            or receipt.tier != outcome.tier
            or receipt.verdict != outcome.verdict
            or receipt.run_id != outcome.run_id
            or receipt.author_independent != outcome.author_independent
            or receipt.read_only != outcome.read_only
            or receipt.finding_count != outcome.finding_count
        ):
            raise InvalidReviewInput(
                "review outcome facts must match the review receipt content"
            )


@dataclass(frozen=True)
class ReviewOutcome:
    """What a review run actually produced, independent of its acceptance."""

    tier: str
    verdict: str
    author_independent: bool
    target_sha: str = ""
    read_only: bool = True
    finding_count: int = 0
    run_id: str = ""
    report_digest: str | None = None
    receipt: ReviewReceipt | None = None

    def __post_init__(self) -> None:
        _validate_outcome(self)

    def payload(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "verdict": self.verdict,
            "author_independent": self.author_independent,
            "read_only": self.read_only,
            "finding_count": self.finding_count,
            "run_id": self.run_id,
            "report_digest": self.report_digest,
            "target_sha": self.target_sha,
            "receipt": (
                self.receipt.payload() if self.receipt is not None else None
            ),
        }


@dataclass(frozen=True)
class ReviewDecision:
    """Whether the outcome satisfies the plan, with machine-readable status."""

    status: str
    plan: ReviewPlan
    outcome: ReviewOutcome
    reasons: tuple[str, ...]
    trusted_target_sha: str
    policy_version: str = REVIEW_POLICY_VERSION
    inputs_digest: str = ""

    def __post_init__(self) -> None:
        if self.policy_version != REVIEW_POLICY_VERSION:
            raise InvalidReviewInput(
                "decision policy version is not the supported version"
            )
        if self.status not in REVIEW_DECISIONS:
            raise InvalidReviewInput(
                f"decision status must be one of {', '.join(REVIEW_DECISIONS)}"
            )
        if not isinstance(self.plan, ReviewPlan):
            raise InvalidReviewInput("decision plan must be a ReviewPlan")
        if not isinstance(self.outcome, ReviewOutcome):
            raise InvalidReviewInput("decision outcome must be a ReviewOutcome")
        _sha40("decision trusted target SHA", self.trusted_target_sha)
        # Re-derive both snapshots from their current fields: a frozen dataclass
        # can be rewritten with object.__setattr__, and a forged decision must
        # not inherit a digest that was computed before the rewrite.
        _validate_plan(self.plan)
        _validate_outcome(self.outcome)
        if not isinstance(self.reasons, tuple) or not self.reasons:
            raise InvalidReviewInput("decision reasons must be a non-empty tuple")
        for reason in self.reasons:
            if not isinstance(reason, str) or not reason.strip():
                raise InvalidReviewInput(
                    "each decision reason must be a non-empty string"
                )
        if not _hex64(self.inputs_digest):
            raise InvalidReviewInput(
                "decision inputs_digest must be 64 lowercase hex characters"
            )
        expected_status, expected_reasons = _judge(
            self.plan, self.outcome, self.trusted_target_sha
        )
        if self.status != expected_status or self.reasons != expected_reasons:
            raise InvalidReviewInput(
                "decision status and reasons must follow the plan and outcome"
            )
        expected_digest = _decision_digest(
            self.plan, self.outcome, self.trusted_target_sha
        )
        if self.inputs_digest != expected_digest:
            raise InvalidReviewInput(
                "decision inputs_digest does not match the reviewed facts"
            )

    def payload(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "plan_digest": self.plan.inputs_digest,
            "outcome": self.outcome.payload(),
            "reasons": list(self.reasons),
            "trusted_target_sha": self.trusted_target_sha,
            "policy_version": self.policy_version,
        }


def _decision_digest(
    plan: ReviewPlan, outcome: ReviewOutcome, trusted_target_sha: str
) -> str:
    return payload_digest(
        {
            "plan": plan.inputs_digest,
            "outcome": outcome.payload(),
            "trusted_target_sha": trusted_target_sha,
        }
    )


def _judge(
    plan: ReviewPlan, outcome: ReviewOutcome, trusted_target_sha: str
) -> tuple[str, tuple[str, ...]]:
    """Return the canonical decision status and reasons for a plan pair."""
    if plan.target_sha != outcome.target_sha:
        return "invalid", (
            "the review outcome targets a different commit than the plan",
        )
    if plan.target_sha != trusted_target_sha or outcome.target_sha != trusted_target_sha:
        return "invalid", (
            "the review does not target the commit trusted by the controller",
        )
    if plan.status != "ready":
        return "unavailable", (
            "the review plan is blocked; unavailable is not a pass",
        )
    if outcome.tier not in plan.candidates:
        return "invalid", (
            f"{outcome.tier} is weaker than the required {plan.required_tier}",
        )
    if outcome.tier in plan.unavailable:
        return "invalid", (
            f"{outcome.tier} is declared unavailable by the plan;"
            " a pass from an unavailable tier is contradictory",
        )
    if (
        plan.selected_tier is not None
        and _tier_index(outcome.tier) < _tier_index(plan.selected_tier)
    ):
        return "invalid", (
            f"{outcome.tier} is weaker than the selected {plan.selected_tier}",
        )
    # AGENTS.md section 5 defines the R0 minimum gate as the author's own diff
    # self-check (I0); an author-independent reviewer is required from I1 up.
    # The tier is read from the outcome because an R0 plan may have escalated
    # to a higher tier.  author_independent is still a mandatory boolean, so a
    # missing or non-boolean flag fails closed in _validate_outcome.
    if (
        _tier_index(outcome.tier) >= _tier_index("I1")
        and not outcome.author_independent
    ):
        return "invalid", (
            f"{outcome.tier} requires an author-independent reviewer",
        )
    if not outcome.read_only:
        return "invalid", ("review runs must be read-only by default",)
    if outcome.verdict == "unavailable":
        return "unavailable", (
            "the review platform was unavailable; it is not a failure and not a pass",
        )
    if outcome.verdict == "findings":
        return "rejected", (
            f"{outcome.finding_count} finding(s) require disposition",
        )
    if outcome.verdict != "pass":
        return "invalid", (
            f"unknown review verdict {outcome.verdict!r} cannot be accepted",
        )
    return "accepted", (
        f"{outcome.tier} satisfies the {plan.required_tier} requirement of"
        f" {plan.risk_level}",
    )


def assess_review(
    plan: ReviewPlan,
    outcome: ReviewOutcome,
    *,
    trusted_target_sha: str,
) -> ReviewDecision:
    """Accept only an independent, read-only pass on the trusted commit.

    The trusted target SHA must come from the controller, outside the review
    artifacts under judgement.  A plan, outcome, or receipt that names another
    commit is refused, and a pass must carry a receipt whose digest is
    recomputed from the receipt content rather than trusted as a bare field.
    """
    if not isinstance(plan, ReviewPlan):
        raise InvalidReviewInput("plan must be a ReviewPlan")
    if not isinstance(outcome, ReviewOutcome):
        raise InvalidReviewInput("outcome must be a ReviewOutcome")
    trusted = _sha40("trusted target SHA", trusted_target_sha)
    _validate_plan(plan)
    _validate_outcome(outcome)
    status, reasons = _judge(plan, outcome, trusted)
    digest = _decision_digest(plan, outcome, trusted)
    return ReviewDecision(
        status=status,
        plan=plan,
        outcome=outcome,
        reasons=reasons,
        trusted_target_sha=trusted,
        inputs_digest=digest,
    )
