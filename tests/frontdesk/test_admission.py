#!/usr/bin/env python3
"""Behavioural tests for front desk admission (ADR-016, Requirement #5 W3).

Each test uses a real migrated control store in a temporary directory outside
a temporary checkout directory. Intake is a canned report; nothing runs Git,
touches the network or GitHub.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from groundwork.control_plane import ControlPlaneError, ControlStore
from groundwork.frontdesk import (
    ADMITTED,
    NEEDS_HUMAN,
    NOT_ADMITTED,
    UNAVAILABLE,
    WORKSPACE_CONTROLLER,
    AdmissionInputError,
    AdmissionRequest,
    ExternalRef,
    IntakeReport,
    admission_ids,
    admit,
    branch_for,
    list_admissions,
)

from tests.frontdesk.support import intake_text

BASE = "a" * 40


def report(verdict: str = "ADMISSIBLE", **kwargs: object) -> IntakeReport:
    text, code = intake_text(verdict, **kwargs)
    return IntakeReport.parse(text, exit_code=code)


class AdmissionFixture(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="frontdesk-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        (root / "state").mkdir()
        self.store = ControlStore(root / "state" / "control.db", checkout_root=self.checkout)
        self.addCleanup(self.store.close)
        self.store.migrate()
        self.intake_calls = 0

    def request(
        self, ticket: str = "T-1", *, issue: int = 12, frontdesk: str = "dsh", **kwargs: object
    ) -> AdmissionRequest:
        return AdmissionRequest(
            ref=ExternalRef(frontdesk, ticket),
            issue_number=issue,
            base_sha=BASE,
            agent_id="dsh",
            **kwargs,  # type: ignore[arg-type]
        )

    def run_admit(self, request: AdmissionRequest, intake: IntakeReport | None = None):
        def provide() -> IntakeReport:
            self.intake_calls += 1
            return intake if intake is not None else report(number=request.issue_number)

        return admit(self.store, request, intake=provide)

    def event_kinds(self) -> list[str]:
        return [event["kind"] for event in self.store.events()]


class AdmitTests(AdmissionFixture):
    def test_admissible_issue_records_a_claim_and_fragment(self) -> None:
        result = self.run_admit(self.request())
        self.assertEqual(result.decision, ADMITTED)
        self.assertEqual(result.exit_code, 0)
        self.assertFalse(result.replayed)
        self.assertEqual(result.risk, "R1")
        claim = result.claim
        assert claim is not None
        self.assertEqual(claim.state, "active")
        self.assertEqual(claim.run_id, "frontdesk:dsh:T-1")
        self.assertEqual(claim.base_sha, BASE)
        self.assertEqual(claim.branch, "dsh/12-fix-the-readme-typo")
        self.assertEqual(claim.worktree, "external:dsh:T-1")
        ids = admission_ids(ExternalRef("dsh", "T-1"), 12)
        self.assertEqual(result.work_item_id, ids.work_item_id)
        self.assertEqual(self.store.work_item_state(ids.work_item_id), "CLAIMED")
        policy = self.store.work_item_policy(ids.work_item_id)
        self.assertEqual(policy.closure_authority, "human")
        fragment = result.delivery_fragment or ""
        for needle in (claim.branch, BASE, "Refs #12", claim.id, "Draft PR"):
            self.assertIn(needle, fragment)
        payload = result.as_dict()
        self.assertEqual(payload["decision"], ADMITTED)
        self.assertEqual(payload["branch"], claim.branch)
        self.assertEqual(payload["workspace"], "external")
        self.assertEqual(payload["intake"]["verdict"], "ADMISSIBLE")

    def test_repeat_ticket_replays_without_running_intake(self) -> None:
        first = self.run_admit(self.request())
        events = len(self.store.events())
        second = self.run_admit(self.request())
        self.assertEqual(self.intake_calls, 1)
        self.assertEqual(second.decision, ADMITTED)
        self.assertTrue(second.replayed)
        assert first.claim is not None and second.claim is not None
        self.assertEqual(second.claim.id, first.claim.id)
        self.assertEqual(second.delivery_fragment, first.delivery_fragment)
        self.assertEqual(len(self.store.events()), events)

    def test_refusals_map_and_write_nothing(self) -> None:
        cases = (
            (report("NOT_ADMISSIBLE", decision="修复不满足项"), NOT_ADMITTED, 1),
            (report("NEEDS_HUMAN", risk="R2"), NEEDS_HUMAN, 3),
            (report("UNAVAILABLE"), UNAVAILABLE, 2),
            (report(risk="R2"), NEEDS_HUMAN, 3),
            (report(risk="R3"), NEEDS_HUMAN, 3),
            (report(state="CLOSED"), NOT_ADMITTED, 1),
            (report(number=13), UNAVAILABLE, 2),
        )
        for index, (intake, decision, code) in enumerate(cases):
            with self.subTest(decision=decision, index=index):
                result = self.run_admit(self.request(f"T-{index}"), intake)
                self.assertEqual(result.decision, decision)
                self.assertEqual(result.exit_code, code)
                self.assertIsNone(result.claim)
                self.assertIsNone(result.delivery_fragment)
        self.assertEqual(self.store.events(), [])

    def test_r0_issue_is_admitted_with_r0_ceiling(self) -> None:
        result = self.run_admit(self.request(), report(risk="R0"))
        self.assertEqual(result.decision, ADMITTED)
        self.assertEqual(result.risk, "R0")

    def test_second_ticket_for_claimed_issue_is_refused(self) -> None:
        self.run_admit(self.request("T-1"))
        events = len(self.store.events())
        other = self.run_admit(self.request("T-2"))
        self.assertEqual(other.decision, NOT_ADMITTED)
        self.assertIn("already has active claim", other.reason)
        self.assertEqual(len(self.store.events()), events)

    def test_ticket_bound_to_another_issue_is_refused(self) -> None:
        self.run_admit(self.request("T-1", issue=12))
        result = self.run_admit(self.request("T-1", issue=14))
        self.assertEqual(result.decision, NOT_ADMITTED)
        self.assertIn("already bound to Issue #12", result.reason)
        self.assertEqual(self.intake_calls, 1)

    def test_released_admission_is_closed_for_the_same_ticket(self) -> None:
        first = self.run_admit(self.request("T-1"))
        assert first.claim is not None
        self.store.release_claim(first.claim.id, run_id=first.claim.run_id, reason="settled")
        again = self.run_admit(self.request("T-1"))
        self.assertEqual(again.decision, NOT_ADMITTED)
        self.assertIn("closed", again.reason)
        fresh = self.run_admit(self.request("T-2"))
        self.assertEqual(fresh.decision, ADMITTED)

    def test_expired_lease_is_not_replayed_as_admitted(self) -> None:
        first = self.run_admit(self.request("T-1"))
        assert first.claim is not None
        self.store._conn.execute(
            "UPDATE claims SET lease_expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00.000000+00:00", first.claim.id),
        )
        again = self.run_admit(self.request("T-1"))
        self.assertEqual(again.decision, NOT_ADMITTED)
        self.assertIn("expired", again.reason)

    def test_interrupted_admission_resumes(self) -> None:
        ref = ExternalRef("dsh", "T-1")
        ids = admission_ids(ref, 12)
        self.store.record_requirement(ids.requirement_id, title="partial", contract_digest="d")
        self.store.register_envelope(
            ids.envelope_id,
            requirement_id=ids.requirement_id,
            risk_ceiling="R1",
            max_work_items=1,
            allowed_issue_classes=("frontdesk-change",),
            closure_authority="human",
        )
        self.store.freeze_envelope(ids.envelope_id)
        self.store.create_work_graph(
            ids.graph_id, requirement_id=ids.requirement_id, envelope_id=ids.envelope_id
        )
        self.store.add_work_item(
            ids.work_item_id,
            graph_id=ids.graph_id,
            title="partial",
            issue_class="frontdesk-change",
        )
        result = self.run_admit(self.request("T-1"))
        self.assertEqual(result.decision, ADMITTED)
        self.assertEqual(self.intake_calls, 1)
        self.assertEqual(self.store.work_item_state(ids.work_item_id), "CLAIMED")

    def test_replay_with_contradicting_parameters_is_refused(self) -> None:
        self.run_admit(self.request("T-1"))
        controller = self.request(
            "T-1", workspace=WORKSPACE_CONTROLLER, worktree_path="/tmp/wt/x"
        )
        other_agent = AdmissionRequest(
            ref=ExternalRef("dsh", "T-1"), issue_number=12, base_sha=BASE, agent_id="codex"
        )
        for request in (controller, other_agent):
            with self.subTest(request=request):
                result = self.run_admit(request)
                self.assertEqual(result.decision, NOT_ADMITTED)
                self.assertIn("different parameters", result.reason)
                self.assertIsNone(result.delivery_fragment)
        moved_base = AdmissionRequest(
            ref=ExternalRef("dsh", "T-1"), issue_number=12, base_sha="b" * 40, agent_id="dsh"
        )
        replay = self.run_admit(moved_base)
        self.assertEqual(replay.decision, ADMITTED)
        assert replay.claim is not None
        self.assertEqual(replay.claim.base_sha, BASE)

    def test_branch_leaf_names_the_branch_and_binds_replays(self) -> None:
        result = self.run_admit(self.request(branch_leaf="calm-otter"))
        self.assertEqual(result.decision, ADMITTED)
        assert result.claim is not None
        self.assertEqual(result.claim.branch, "dsh/12/calm-otter")
        self.assertIn("dsh/12/calm-otter", result.delivery_fragment or "")
        again = self.run_admit(self.request(branch_leaf="calm-otter"))
        self.assertEqual(again.decision, ADMITTED)
        self.assertTrue(again.replayed)
        for leaf in ("other-otter", None):
            with self.subTest(leaf=leaf):
                refused = self.run_admit(self.request(branch_leaf=leaf))
                self.assertEqual(refused.decision, NOT_ADMITTED)
                self.assertIn("different parameters", refused.reason)

    def test_replay_of_a_slug_branch_with_a_leaf_is_refused(self) -> None:
        self.run_admit(self.request("T-1"))
        refused = self.run_admit(self.request("T-1", branch_leaf="calm-otter"))
        self.assertEqual(refused.decision, NOT_ADMITTED)
        self.assertIn("different parameters", refused.reason)

    def test_resume_with_a_different_risk_needs_a_human(self) -> None:
        ids = admission_ids(ExternalRef("dsh", "T-1"), 12)
        self.store.record_requirement(ids.requirement_id, title="partial", contract_digest="d")
        self.store.register_envelope(
            ids.envelope_id,
            requirement_id=ids.requirement_id,
            risk_ceiling="R0",
            max_work_items=1,
            allowed_issue_classes=("frontdesk-change",),
            closure_authority="human",
        )
        events = len(self.store.events())
        result = self.run_admit(self.request("T-1"), report(risk="R1"))
        self.assertEqual(result.decision, NEEDS_HUMAN)
        self.assertIn("froze envelope", result.reason)
        self.assertEqual(len(self.store.events()), events)

    def test_partial_records_of_another_issue_do_not_leak(self) -> None:
        stale = admission_ids(ExternalRef("dsh", "T-1"), 7)
        self.store.record_requirement(stale.requirement_id, title="#7", contract_digest="d")
        result = self.run_admit(self.request("T-1", issue=8), report(number=8))
        self.assertEqual(result.decision, ADMITTED)
        fresh = admission_ids(ExternalRef("dsh", "T-1"), 8)
        self.assertNotEqual(fresh.requirement_id, stale.requirement_id)
        recorded = [
            event["subject"]
            for event in self.store.events()
            if event["kind"] == "requirement.recorded"
        ]
        self.assertIn(f"requirement:{fresh.requirement_id}", recorded)

    def test_controller_workspace_records_the_path(self) -> None:
        request = self.request(workspace=WORKSPACE_CONTROLLER, worktree_path="/tmp/wt/x")
        result = self.run_admit(request)
        assert result.claim is not None
        self.assertEqual(result.claim.worktree, "/tmp/wt/x")
        self.assertEqual(result.workspace, "controller")

    def test_list_admissions_reports_claims(self) -> None:
        self.run_admit(self.request("T-1", issue=12))
        self.run_admit(self.request("T-9", issue=15), report(number=15))
        rows = list_admissions(self.store)
        self.assertEqual([row["issue"] for row in rows], [12, 15])
        claim = rows[0]["claims"][0]
        self.assertEqual(claim["state"], "active")
        self.assertTrue(claim["lease_live"])
        self.assertEqual(claim["run_id"], "frontdesk:dsh:T-1")


class InputValidationTests(unittest.TestCase):
    def test_external_ref_rejects_bad_names(self) -> None:
        for frontdesk, ticket in (
            ("DSH", "T-1"),
            ("dsh", ""),
            ("dsh", "-leading"),
            ("dsh", "has space"),
            ("dsh", "x" * 129),
            ("dsh", "ghp_" + "a" * 30),
        ):
            with self.subTest(frontdesk=frontdesk, ticket=ticket):
                with self.assertRaises(ControlPlaneError):
                    ExternalRef(frontdesk, ticket)

    def test_request_rejects_bad_fields(self) -> None:
        ref = ExternalRef("dsh", "T-1")
        bad = (
            dict(issue_number=0),
            dict(base_sha="A" * 40),
            dict(base_sha="a" * 39),
            dict(agent_id="Bad"),
            dict(workspace="shared"),
            dict(workspace="controller"),
            dict(workspace="controller", worktree_path="relative/path"),
            dict(worktree_path="/abs"),
            dict(lease_seconds=10),
            dict(lease_seconds=10**7),
            dict(requested_by="bad login"),
            dict(branch_leaf=""),
            dict(branch_leaf="a/b"),
            dict(branch_leaf="a..b"),
            dict(branch_leaf="x.lock"),
            dict(branch_leaf="trailing."),
            dict(branch_leaf="-flag"),
            dict(branch_leaf=".hidden"),
            dict(branch_leaf="sp ace"),
            dict(branch_leaf="x" * 65),
        )
        for overrides in bad:
            fields = dict(ref=ref, issue_number=1, base_sha=BASE, agent_id="dsh")
            fields.update(overrides)
            with self.subTest(overrides=overrides):
                with self.assertRaises(AdmissionInputError):
                    AdmissionRequest(**fields)  # type: ignore[arg-type]

    def test_branch_slug(self) -> None:
        self.assertEqual(branch_for("dsh", 3, "Fix: README typo!"), "dsh/3-fix-readme-typo")
        self.assertEqual(branch_for("dsh", 3, "修复文档"), "dsh/3-change")
        self.assertEqual(branch_for("dsh", 3, None), "dsh/3-change")
        self.assertEqual(branch_for("dsh", 3, "ignored", "calm-otter"), "dsh/3/calm-otter")
        self.assertEqual(branch_for("dsh", 3, None, "T_1.v2"), "dsh/3/T_1.v2")
        with self.assertRaises(AdmissionInputError):
            branch_for("dsh", 3, None, "a/b")
        long_title = " ".join(["word"] * 30)
        self.assertLessEqual(len(branch_for("dsh", 3, long_title).split("-", 1)[1]), 40)


class IntakeParseTests(unittest.TestCase):
    def test_well_formed_report(self) -> None:
        parsed = report()
        self.assertEqual(parsed.verdict, "ADMISSIBLE")
        self.assertEqual(parsed.issue_number, 12)
        self.assertEqual(parsed.risk, "R1")
        self.assertEqual(len(parsed.digest), 64)

    def test_malformed_reports_fail_closed(self) -> None:
        text, _ = intake_text()
        for raw, code in (
            ("not json", 0),
            ("[]", 0),
            (text.replace('"schema_version": 1', '"schema_version": 2'), 0),
            (text, 1),
            (text.replace('"ADMISSIBLE"', '"MAYBE"'), 0),
            (intake_text(risk=None)[0], 0),
            (text.replace('"number": 12', '"number": "12"'), 0),
            (text.replace('"checks": [', '"checks": ["x", '), 0),
        ):
            with self.subTest(raw=raw[:40], code=code):
                parsed = IntakeReport.parse(raw, exit_code=code)
                self.assertEqual(parsed.verdict, "UNAVAILABLE")
                self.assertTrue(parsed.error)


if __name__ == "__main__":
    unittest.main()
