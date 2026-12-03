#!/usr/bin/env python3
"""Behavioural tests for review-strength selection and acceptance."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import MappingProxyType

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from groundwork.control_plane import (  # noqa: E402
    REQUIRED_REVIEW,
    REVIEW_POLICY_VERSION,
    InvalidReviewInput,
    ReviewDecision,
    ReviewOutcome,
    ReviewPlan,
    ReviewReceipt,
    assess_review,
    payload_digest,
)
from groundwork.control_plane import plan_review as _plan_review

SHA = "e" * 40
OTHER_SHA = "f" * 40
_UNSET = object()


def plan_review(risk_level, *, availability=None, target_sha=SHA):
    """Plan a review for the default candidate commit under test."""
    return _plan_review(
        risk_level, target_sha=target_sha, availability=availability
    )


def receipt(tier: str = "I2a", **overrides):
    """Build the receipt content a real review run would emit."""
    values = {
        "target_sha": SHA,
        "tier": tier,
        "verdict": "pass",
        "run_id": "VR-test",
        "author_independent": True,
        "read_only": True,
        "finding_count": 0,
    }
    values.update(overrides)
    return ReviewReceipt(**values)


def outcome(tier: str = "I2a", **overrides):
    values = {
        "tier": tier,
        "verdict": "pass",
        "author_independent": True,
        "target_sha": SHA,
        "read_only": True,
        "finding_count": 0,
        "run_id": "VR-test",
        "report_digest": _UNSET,
        "receipt": _UNSET,
    }
    values.update(overrides)
    review_receipt = values["receipt"]
    if review_receipt is _UNSET:
        review_receipt = (
            receipt(
                tier=values["tier"],
                target_sha=values["target_sha"],
                verdict=values["verdict"],
                run_id=values["run_id"],
                author_independent=values["author_independent"],
                read_only=values["read_only"],
                finding_count=values["finding_count"],
            )
            if values["verdict"] == "pass"
            else None
        )
        values["receipt"] = review_receipt
    if values["report_digest"] is _UNSET:
        values["report_digest"] = (
            review_receipt.digest()
            if isinstance(review_receipt, ReviewReceipt)
            else None
        )
    return ReviewOutcome(**values)


def assess(plan, review_outcome, *, trusted_target_sha=SHA):
    """Assess with the controller-supplied anchor the tests own."""
    return assess_review(
        plan, review_outcome, trusted_target_sha=trusted_target_sha
    )


class RiskMappingTests(unittest.TestCase):
    def test_fixed_risk_mapping(self) -> None:
        expected = {"R0": "I0", "R1": "I1", "R2": "I2a", "R3": "I3"}
        self.assertEqual(dict(REQUIRED_REVIEW), expected)
        for risk, tier in expected.items():
            plan = plan_review(risk)
            self.assertEqual(plan.required_tier, tier)
            self.assertEqual(plan.selected_tier, tier)
            self.assertEqual(plan.status, "ready")

    def test_unknown_risk_is_rejected(self) -> None:
        with self.assertRaises(InvalidReviewInput):
            plan_review("R4")
        with self.assertRaises(InvalidReviewInput):
            plan_review("")

    def test_plan_is_deterministic(self) -> None:
        first = plan_review("R2", availability={"I2a": True})
        second = plan_review("R2", availability={"I2a": True})
        self.assertEqual(first.inputs_digest, second.inputs_digest)
        self.assertEqual(first.rationale, second.rationale)


class FallbackTests(unittest.TestCase):
    def test_r1_escalates_from_i1_to_i2(self) -> None:
        plan = plan_review("R1", availability={"I1": False})
        self.assertEqual(plan.selected_tier, "I2a")
        self.assertIn("escalated", plan.rationale)
        self.assertEqual(plan.unavailable, ("I1",))

    def test_r2_escalates_from_i2_to_i3(self) -> None:
        plan = plan_review("R2", availability={"I2a": False})
        self.assertEqual(plan.selected_tier, "I3")
        self.assertEqual(plan.candidates, ("I2a", "I3"))

    def test_r3_never_downgrades(self) -> None:
        plan = plan_review("R3", availability={"I3": False})
        self.assertEqual(plan.status, "blocked")
        self.assertIsNone(plan.selected_tier)
        self.assertEqual(plan.candidates, ("I3",))

    def test_all_unavailable_is_blocked_not_passed(self) -> None:
        plan = plan_review(
            "R2", availability={"I2a": False, "I3": False}
        )
        self.assertEqual(plan.status, "blocked")
        decision = assess(plan, outcome())
        self.assertEqual(decision.status, "unavailable")
        self.assertIn("not a pass", decision.reasons[0])

    def test_unknown_availability_tier_is_rejected(self) -> None:
        with self.assertRaises(InvalidReviewInput):
            plan_review("R1", availability={"I9": True})
        with self.assertRaises(InvalidReviewInput):
            plan_review("R1", availability={"I1": "yes"})  # type: ignore[dict-item]


class AcceptanceTests(unittest.TestCase):
    def test_independent_read_only_pass_is_accepted(self) -> None:
        decision = assess(plan_review("R2"), outcome())
        self.assertEqual(decision.status, "accepted")
        self.assertEqual(len(decision.inputs_digest), 64)

    def test_author_self_review_is_invalid(self) -> None:
        decision = assess(
            plan_review("R2"),
            outcome(author_independent=False),
        )
        self.assertEqual(decision.status, "invalid")
        self.assertIn("author", decision.reasons[0])

    def test_r0_author_self_check_is_accepted(self) -> None:
        plan = plan_review("R0")
        self.assertEqual(plan.required_tier, "I0")
        decision = assess(plan, outcome(tier="I0", author_independent=False))
        self.assertEqual(decision.status, "accepted")
        self.assertIn("I0 satisfies the I0 requirement", decision.reasons[0])

    def test_author_independence_is_required_from_i1(self) -> None:
        for risk, tier in (("R1", "I1"), ("R2", "I2a"), ("R3", "I3")):
            with self.subTest(risk=risk):
                decision = assess(
                    plan_review(risk),
                    outcome(tier=tier, author_independent=False),
                )
                self.assertEqual(decision.status, "invalid")
                self.assertIn("author-independent", decision.reasons[0])

    def test_escalated_r0_needs_an_independent_reviewer(self) -> None:
        plan = plan_review("R0", availability={"I0": False})
        self.assertEqual(plan.selected_tier, "I1")
        decision = assess(plan, outcome(tier="I1", author_independent=False))
        self.assertEqual(decision.status, "invalid")
        self.assertIn("author-independent", decision.reasons[0])

    def test_missing_author_independence_fails_closed(self) -> None:
        for tier in ("I0", "I1"):
            with self.subTest(tier=tier):
                with self.assertRaises(InvalidReviewInput):
                    ReviewOutcome(
                        tier=tier,
                        verdict="findings",
                        author_independent=None,  # type: ignore[arg-type]
                        target_sha=SHA,
                        finding_count=1,
                        run_id="VR-test",
                    )

    def test_downgraded_tier_is_invalid(self) -> None:
        decision = assess(plan_review("R2"), outcome(tier="I1"))
        self.assertEqual(decision.status, "invalid")
        self.assertIn("weaker", decision.reasons[0])

    def test_unavailable_review_is_not_a_pass(self) -> None:
        decision = assess(
            plan_review("R1"),
            outcome(tier="I1", verdict="unavailable"),
        )
        self.assertEqual(decision.status, "unavailable")
        self.assertNotEqual(decision.status, "accepted")

    def test_findings_reject_with_count(self) -> None:
        decision = assess(
            plan_review("R2"),
            outcome(verdict="findings", finding_count=3),
        )
        self.assertEqual(decision.status, "rejected")
        self.assertIn("3 finding", decision.reasons[0])

    def test_write_capable_review_is_invalid(self) -> None:
        decision = assess(plan_review("R2"), outcome(read_only=False))
        self.assertEqual(decision.status, "invalid")
        self.assertIn("read-only", decision.reasons[0])

    def test_decision_digest_tracks_outcome(self) -> None:
        plan = plan_review("R2")
        passed = assess(plan, outcome())
        failed = assess(plan, outcome(verdict="findings", finding_count=1))
        self.assertNotEqual(passed.inputs_digest, failed.inputs_digest)

    def test_invalid_outcome_shapes(self) -> None:
        with self.assertRaises(InvalidReviewInput):
            outcome(tier="I9")
        with self.assertRaises(InvalidReviewInput):
            outcome(verdict="maybe")
        with self.assertRaises(InvalidReviewInput):
            outcome(verdict="findings", finding_count=0)
        with self.assertRaises(InvalidReviewInput):
            outcome(verdict="pass", finding_count=1)
        with self.assertRaises(InvalidReviewInput):
            outcome(report_digest="xyz")
        with self.assertRaises(InvalidReviewInput):
            assess(plan_review("R1"), "not-an-outcome")


class ImmutablePolicyTests(unittest.TestCase):
    def test_the_risk_mapping_cannot_be_mutated(self) -> None:
        self.assertIsInstance(REQUIRED_REVIEW, MappingProxyType)
        module = sys.modules["groundwork.control_plane.review"]
        self.assertFalse(hasattr(module, "_REQUIRED_REVIEW"))
        with self.assertRaises(TypeError):
            REQUIRED_REVIEW["R3"] = "I0"  # type: ignore[index]
        self.assertEqual(REQUIRED_REVIEW["R3"], "I3")
        self.assertEqual(plan_review("R3").required_tier, "I3")
        decision = assess(plan_review("R3"), outcome(tier="I0"))
        self.assertEqual(decision.status, "invalid")

    def test_an_unrelated_unavailable_tier_is_ignored(self) -> None:
        plan = plan_review(
            "R2",
            availability={"I0": False, "I1": True, "I2a": True, "I3": True},
        )
        self.assertEqual(plan.status, "ready")
        self.assertEqual(plan.selected_tier, "I2a")
        self.assertEqual(plan.unavailable, ())
        decision = assess(plan, outcome())
        self.assertEqual(decision.status, "accepted")


class TargetBindingTests(unittest.TestCase):
    def test_a_plan_targets_one_immutable_commit(self) -> None:
        plan = plan_review("R2")
        self.assertEqual(plan.target_sha, SHA)
        self.assertNotEqual(
            plan.inputs_digest, plan_review("R2", target_sha=OTHER_SHA).inputs_digest
        )
        with self.assertRaises(InvalidReviewInput):
            plan_review("R2", target_sha="e" * 39)

    def test_a_review_of_another_commit_is_invalid(self) -> None:
        decision = assess(plan_review("R2"), outcome(target_sha=OTHER_SHA))
        self.assertEqual(decision.status, "invalid")
        self.assertIn("different commit", decision.reasons[0])

    def test_judgement_requires_the_controller_trusted_commit(self) -> None:
        with self.assertRaises(TypeError):
            assess_review(plan_review("R2"), outcome())  # type: ignore[call-arg]

    def test_a_review_outside_the_trusted_commit_is_invalid(self) -> None:
        decision = assess(
            plan_review("R2", target_sha=OTHER_SHA),
            outcome(target_sha=OTHER_SHA),
            trusted_target_sha=SHA,
        )
        self.assertEqual(decision.status, "invalid")
        self.assertIn("trusted", decision.reasons[0])

    def test_a_relabelled_review_cannot_keep_its_old_receipt(self) -> None:
        plan = plan_review("R2")
        replayed = outcome()
        # Rewrite the reviewed commit and recompute the plan digest, while the
        # receipt and report_digest still describe the earlier commit.
        object.__setattr__(plan, "target_sha", OTHER_SHA)
        object.__setattr__(plan, "inputs_digest", payload_digest(plan.payload()))
        object.__setattr__(replayed, "target_sha", OTHER_SHA)
        with self.assertRaises(InvalidReviewInput):
            assess(plan, replayed, trusted_target_sha=OTHER_SHA)

    def test_a_relabelled_receipt_cannot_reuse_the_old_digest(self) -> None:
        plan = plan_review("R2")
        replayed = outcome()
        object.__setattr__(plan, "target_sha", OTHER_SHA)
        object.__setattr__(plan, "inputs_digest", payload_digest(plan.payload()))
        object.__setattr__(replayed, "target_sha", OTHER_SHA)
        object.__setattr__(replayed.receipt, "target_sha", OTHER_SHA)
        with self.assertRaises(InvalidReviewInput):
            assess(plan, replayed, trusted_target_sha=OTHER_SHA)

    def test_a_pass_needs_a_run_and_a_report_digest(self) -> None:
        with self.assertRaises(InvalidReviewInput):
            outcome(run_id="")
        with self.assertRaises(InvalidReviewInput):
            outcome(report_digest=None)
        unavailable = outcome(verdict="unavailable", run_id="", report_digest=None)
        self.assertEqual(
            assess(plan_review("R2"), unavailable).status, "unavailable"
        )

    def test_an_old_outcome_cannot_be_replayed_on_a_new_commit(self) -> None:
        old = assess(
            plan_review("R2", target_sha=OTHER_SHA),
            outcome(target_sha=OTHER_SHA),
            trusted_target_sha=OTHER_SHA,
        )
        self.assertEqual(old.status, "accepted")
        fresh = plan_review("R2")
        with self.assertRaises(InvalidReviewInput):
            ReviewDecision(
                status="accepted",
                plan=fresh,
                outcome=outcome(target_sha=OTHER_SHA),
                reasons=old.reasons,
                trusted_target_sha=SHA,
                inputs_digest=old.inputs_digest,
            )


class DecisionForgeryTests(unittest.TestCase):
    def decision_payload(self, plan, review_outcome):
        return payload_digest(
            {
                "plan": plan.inputs_digest,
                "outcome": review_outcome.payload(),
                "trusted_target_sha": SHA,
            }
        )

    def test_a_forged_accepted_decision_is_refused(self) -> None:
        plan = plan_review("R2", availability={"I2a": False, "I3": False})
        blocked = outcome(tier="I3", verdict="unavailable")
        with self.assertRaises(InvalidReviewInput):
            ReviewDecision(
                status="accepted",
                plan=plan,
                outcome=blocked,
                reasons=("forged",),
                trusted_target_sha=SHA,
                inputs_digest=self.decision_payload(plan, blocked),
            )

    def test_a_decision_needs_canonical_reasons_and_digest(self) -> None:
        plan = plan_review("R2")
        passed = outcome()
        with self.assertRaises(InvalidReviewInput):
            ReviewDecision(
                status="accepted",
                plan=plan,
                outcome=passed,
                reasons=(),
                trusted_target_sha=SHA,
                inputs_digest=self.decision_payload(plan, passed),
            )
        with self.assertRaises(InvalidReviewInput):
            ReviewDecision(
                status="accepted",
                plan=plan,
                outcome=passed,
                reasons=("custom reason",),
                trusted_target_sha=SHA,
                inputs_digest=self.decision_payload(plan, passed),
            )
        with self.assertRaises(InvalidReviewInput):
            ReviewDecision(
                status="accepted",
                plan=plan,
                outcome=passed,
                reasons=(
                    f"I2 satisfies the I2 requirement of R2",
                ),
                trusted_target_sha=SHA,
                inputs_digest="a" * 64,
            )
        accepted = assess(plan, passed)
        self.assertEqual(accepted.status, "accepted")


class CanonicalPlanTests(unittest.TestCase):
    def plan_payload(self, **overrides):
        values = {
            "risk_level": "R2",
            "required_tier": "I2a",
            "selected_tier": "I2a",
            "candidates": ("I2a", "I3"),
            "unavailable": (),
            "status": "ready",
            "rationale": "R2 requires I2a; I2a is available",
            "target_sha": SHA,
            "policy_version": REVIEW_POLICY_VERSION,
        }
        values.update(overrides)
        digest = payload_digest(
            {
                "risk_level": values["risk_level"],
                "required_tier": values["required_tier"],
                "selected_tier": values["selected_tier"],
                "candidates": list(values["candidates"]),
                "unavailable": list(values["unavailable"]),
                "status": values["status"],
                "rationale": values["rationale"],
                "target_sha": values["target_sha"],
                "policy_version": values["policy_version"],
            }
        )
        return {**values, "inputs_digest": digest}

    def test_a_plan_must_use_the_canonical_candidate_suffix(self) -> None:
        with self.assertRaises(InvalidReviewInput):
            ReviewPlan(
                **self.plan_payload(
                    candidates=("I2a",),
                    unavailable=("I2a",),
                    selected_tier=None,
                    status="blocked",
                )
            )
        with self.assertRaises(InvalidReviewInput):
            ReviewPlan(**self.plan_payload(candidates=("I3", "I2a"), selected_tier="I2a"))
        with self.assertRaises(InvalidReviewInput):
            ReviewPlan(**self.plan_payload(unavailable=("I3", "I2a")))
        mismatched = self.plan_payload()
        mismatched["inputs_digest"] = "a" * 64
        with self.assertRaises(InvalidReviewInput):
            ReviewPlan(**mismatched)

    def test_unhashable_unavailable_element_is_a_contract_error(self) -> None:
        with self.assertRaises(InvalidReviewInput):
            ReviewPlan(**self.plan_payload(unavailable=("I2a", ["I3"])))

    def test_the_plan_rationale_is_part_of_the_digest(self) -> None:
        values = self.plan_payload()
        values["rationale"] = "a forged justification"
        with self.assertRaises(InvalidReviewInput):
            ReviewPlan(**values)

    def test_a_canonical_plan_is_accepted(self) -> None:
        plan = ReviewPlan(**self.plan_payload())
        self.assertEqual(plan.candidates, ("I2a", "I3"))
        self.assertEqual(assess(plan, outcome()).status, "accepted")


class FrozenInstanceMutationTests(unittest.TestCase):
    """A frozen dataclass can be rewritten with object.__setattr__."""

    def test_mutated_candidates_cannot_weaken_an_r2_plan(self) -> None:
        plan = plan_review("R2")
        object.__setattr__(plan, "candidates", ("I0", "I1", "I2a", "I3"))
        object.__setattr__(plan, "selected_tier", "I0")
        with self.assertRaises(InvalidReviewInput):
            assess(plan, outcome(tier="I0"))

    def test_mutated_selected_tier_is_refused(self) -> None:
        plan = plan_review("R2")
        object.__setattr__(plan, "selected_tier", "I0")
        with self.assertRaises(InvalidReviewInput):
            assess(plan, outcome())

    def test_mutated_plan_target_sha_is_refused(self) -> None:
        plan = plan_review("R2", target_sha=SHA)
        object.__setattr__(plan, "target_sha", OTHER_SHA)
        with self.assertRaises(InvalidReviewInput):
            assess(plan, outcome(target_sha=OTHER_SHA))

    def test_unavailable_outcome_cannot_be_rewritten_to_pass(self) -> None:
        plan = plan_review("R2", availability={"I2a": False, "I3": False})
        forged = outcome(
            tier="I3", verdict="unavailable", run_id="", report_digest=None
        )
        object.__setattr__(forged, "verdict", "pass")
        with self.assertRaises(InvalidReviewInput):
            assess(plan, forged)

    def test_pass_evidence_cannot_be_erased(self) -> None:
        missing_run = outcome()
        object.__setattr__(missing_run, "run_id", "")
        with self.assertRaises(InvalidReviewInput):
            assess(plan_review("R2"), missing_run)
        missing_report = outcome()
        object.__setattr__(missing_report, "report_digest", None)
        with self.assertRaises(InvalidReviewInput):
            assess(plan_review("R2"), missing_report)

    def test_decision_construction_revalidates_a_mutated_plan(self) -> None:
        plan = plan_review("R2")
        object.__setattr__(plan, "candidates", ("I0", "I1", "I2a", "I3"))
        object.__setattr__(plan, "selected_tier", "I0")
        forged = outcome(tier="I0")
        with self.assertRaises(InvalidReviewInput):
            ReviewDecision(
                status="accepted",
                plan=plan,
                outcome=forged,
                reasons=("I0 satisfies the I2 requirement of R2",),
                trusted_target_sha=SHA,
                inputs_digest=payload_digest(
                    {
                        "plan": plan.inputs_digest,
                        "outcome": forged.payload(),
                        "trusted_target_sha": SHA,
                    }
                ),
            )

    def test_decision_construction_revalidates_a_mutated_outcome(self) -> None:
        plan = plan_review("R2", availability={"I2a": False, "I3": False})
        forged = outcome(
            tier="I3", verdict="unavailable", run_id="", report_digest=None
        )
        object.__setattr__(forged, "verdict", "pass")
        with self.assertRaises(InvalidReviewInput):
            ReviewDecision(
                status="accepted",
                plan=plan,
                outcome=forged,
                reasons=("forged",),
                trusted_target_sha=SHA,
                inputs_digest=payload_digest(
                    {
                        "plan": plan.inputs_digest,
                        "outcome": forged.payload(),
                        "trusted_target_sha": SHA,
                    }
                ),
            )


class FindingCountTests(unittest.TestCase):
    def test_a_boolean_finding_count_is_rejected(self) -> None:
        with self.assertRaises(InvalidReviewInput):
            outcome(verdict="findings", finding_count=True)
        with self.assertRaises(InvalidReviewInput):
            outcome(verdict="findings", finding_count=False)

    def test_an_integer_finding_count_is_accepted(self) -> None:
        decision = assess(
            plan_review("R2"), outcome(verdict="findings", finding_count=2)
        )
        self.assertEqual(decision.status, "rejected")
        self.assertIn("2 finding", decision.reasons[0])


class PolicyImmutabilityTests(unittest.TestCase):
    def test_rebinding_policy_exports_does_not_change_the_required_tier(self) -> None:
        import groundwork.control_plane.review as review_module

        original_required = review_module.REQUIRED_REVIEW
        original_tiers = review_module.REVIEW_TIERS
        try:
            review_module.REQUIRED_REVIEW = MappingProxyType({"R3": "I0"})
            review_module.REVIEW_TIERS = ("I0",)
            plan = plan_review("R3", target_sha=SHA)
            self.assertEqual(plan.required_tier, "I3")
            self.assertEqual(plan.selected_tier, "I3")
            self.assertEqual(plan.candidates, ("I3",))
        finally:
            review_module.REQUIRED_REVIEW = original_required
            review_module.REVIEW_TIERS = original_tiers

    def test_rebinding_tiers_cannot_admit_unknown_availability(self) -> None:
        import groundwork.control_plane.review as review_module

        original_tiers = review_module.REVIEW_TIERS
        try:
            review_module.REVIEW_TIERS = ("I0", "I1", "I2a", "I3", "I9")
            with self.assertRaises(InvalidReviewInput):
                plan_review("R2", availability={"I9": True})
        finally:
            review_module.REVIEW_TIERS = original_tiers

    def test_rebinding_verdict_exports_does_not_widen_an_outcome(self) -> None:
        import groundwork.control_plane.review as review_module

        original_verdicts = review_module.REVIEW_VERDICTS
        original_tiers = review_module.REVIEW_TIERS
        try:
            review_module.REVIEW_VERDICTS = ("pass", "findings", "unavailable", "error")
            review_module.REVIEW_TIERS = ("I0", "I1", "I2a", "I3", "I9")
            with self.assertRaises(InvalidReviewInput):
                ReviewOutcome(
                    tier="I2a",
                    verdict="error",
                    author_independent=True,
                    target_sha=SHA,
                    run_id="review-1",
                    report_digest="a" * 64,
                )
            with self.assertRaises(InvalidReviewInput):
                ReviewOutcome(
                    tier="I9",
                    verdict="pass",
                    author_independent=True,
                    target_sha=SHA,
                    run_id="review-1",
                    report_digest="a" * 64,
                )
        finally:
            review_module.REVIEW_VERDICTS = original_verdicts
            review_module.REVIEW_TIERS = original_tiers

    def test_a_mutated_unknown_verdict_is_refused_before_judging(self) -> None:
        plan = plan_review("R2", target_sha=SHA)
        forged = outcome(target_sha=SHA)
        object.__setattr__(forged, "verdict", "error")
        with self.assertRaises(InvalidReviewInput):
            assess(plan, forged)

    def test_there_is_no_mutable_tier_ranking_left(self) -> None:
        import groundwork.control_plane.review as review_module

        self.assertFalse(hasattr(review_module, "_TIER_INDEX"))

    def test_a_blocked_plan_with_another_target_is_invalid(self) -> None:
        plan = plan_review(
            "R2", target_sha=SHA, availability={"I2a": False, "I3": False}
        )
        self.assertEqual(plan.status, "blocked")
        decision = assess(plan, outcome(target_sha=OTHER_SHA))
        self.assertEqual(decision.status, "invalid")
        self.assertIn("different commit", decision.reasons[0])


class PlanIntegrityTests(unittest.TestCase):
    def test_an_unavailable_tier_cannot_pass(self) -> None:
        plan = plan_review("R2", availability={"I2a": False})
        self.assertEqual(plan.selected_tier, "I3")
        decision = assess(plan, outcome(tier="I2a"))
        self.assertEqual(decision.status, "invalid")
        self.assertIn("unavailable", decision.reasons[0])

    def test_a_forged_plan_cannot_weaken_the_mapping(self) -> None:
        with self.assertRaises(InvalidReviewInput):
            ReviewPlan(
                risk_level="R3",
                required_tier="I3",
                selected_tier="I0",
                candidates=("I0",),
                unavailable=(),
                status="ready",
                rationale="forged",
                inputs_digest="a" * 64,
            )

    def test_plan_consistency_is_enforced(self) -> None:
        base = {
            "risk_level": "R2",
            "required_tier": "I2a",
            "selected_tier": "I2a",
            "candidates": ("I2a", "I3"),
            "unavailable": (),
            "status": "ready",
            "rationale": "R2 requires I2a; I2a is available",
            "target_sha": SHA,
            "inputs_digest": "a" * 64,
        }
        broken = (
            {"required_tier": "I1"},
            {"selected_tier": "I3"},
            {"selected_tier": "I1"},
            {"selected_tier": None},
            {"status": "blocked"},
            {"status": "maybe"},
            {"candidates": ("I1", "I2a"), "selected_tier": "I2a"},
            {"unavailable": ("I1",)},
            {"rationale": ""},
            {"inputs_digest": "xyz"},
            {"policy_version": "review-policy-v3"},
        )
        for overrides in broken:
            with self.subTest(overrides=overrides):
                with self.assertRaises(InvalidReviewInput):
                    ReviewPlan(**{**base, **overrides})

    def test_a_blocked_plan_must_declare_every_candidate_unavailable(self) -> None:
        plan = plan_review("R2", availability={"I2a": False, "I3": False})
        self.assertEqual(plan.status, "blocked")
        self.assertEqual(plan.unavailable, ("I2a", "I3"))
        self.assertEqual(
            assess(plan, outcome(tier="I3")).status, "unavailable"
        )


class RetiredTierTests(unittest.TestCase):
    """ADR-013 retires I2 as a requirement without rewriting I2 history."""

    def test_the_mapping_and_plan_never_offer_the_retired_tier(self) -> None:
        from groundwork.control_plane import REVIEW_TIERS

        self.assertEqual(REQUIRED_REVIEW["R2"], "I2a")
        self.assertIn("I2a", REVIEW_TIERS)
        self.assertNotIn("I2", REVIEW_TIERS)
        plan = plan_review("R2")
        self.assertEqual(plan.required_tier, "I2a")
        self.assertEqual(plan.candidates, ("I2a", "I3"))
        self.assertNotIn("I2", plan.candidates)

    def test_a_plan_cannot_name_the_retired_tier_as_a_candidate(self) -> None:
        for candidates in (("I2", "I3"), ("I2a", "I2")):
            with self.subTest(candidates=candidates):
                with self.assertRaises(InvalidReviewInput):
                    ReviewPlan(
                        risk_level="R2",
                        required_tier="I2a",
                        selected_tier=candidates[0],
                        candidates=candidates,
                        unavailable=(),
                        status="ready",
                        rationale="legacy candidate set",
                        inputs_digest="a" * 64,
                    )

    def test_a_historical_i2_receipt_stays_readable(self) -> None:
        historical = outcome(
            tier="I2",
            verdict="findings",
            receipt=receipt(tier="I2", verdict="findings", finding_count=1),
            finding_count=1,
        )
        self.assertEqual(historical.tier, "I2")
        self.assertEqual(historical.receipt.tier, "I2")

    def test_the_retired_tier_ranks_with_i2a_and_sorts(self) -> None:
        from groundwork.control_plane.review import _tier_index

        self.assertEqual(_tier_index("I2"), _tier_index("I2a"))

    def test_availability_naming_only_the_retired_tier_changes_nothing(self) -> None:
        plan = plan_review("R2", availability={"I2": False})
        self.assertEqual(plan.status, "ready")
        self.assertEqual(plan.selected_tier, "I2a")
        self.assertEqual(plan.unavailable, ())


if __name__ == "__main__":
    unittest.main()
