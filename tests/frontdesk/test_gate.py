#!/usr/bin/env python3
"""Behavioural tests of the gate and settle logic (ADR-016, Requirement #5 W3b).

A real migrated control store with a synthetic sealed L2 policy; admissions are
recorded through `admit` with canned intake. Nothing runs Git or touches GitHub.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from groundwork.control_plane import ControlPlaneError, ControlStore
from groundwork.control_plane.store import to_iso, utc_now
from groundwork.frontdesk import AdmissionRequest, ExternalRef, IntakeReport, admit
from groundwork.frontdesk import gate as fdgate

from tests.frontdesk.support import intake_text
from tests.policy_support import write_policy_fixture

BASE = "a" * 40
HEAD = "b" * 40
OTHER_HEAD = "c" * 40
DIGEST = "d" * 64
BRANCH = "dsh/12-fix-the-readme-typo"


def pr_data(**overrides: object) -> dict:
    data = {
        "number": 7,
        "url": "https://github.invalid/example/repo/pull/7",
        "state": "OPEN",
        "isDraft": True,
        "headRefName": BRANCH,
        "headRefOid": HEAD,
        "body": "Fix the typo.\n\nRefs #12\n",
        "createdAt": to_iso(utc_now()),
        "isCrossRepository": False,
    }
    data.update(overrides)
    return data


def pr(**overrides: object) -> fdgate.PullRequestFacts:
    return fdgate.PullRequestFacts.from_gh(pr_data(**overrides))


class GateFixture(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="frontdesk-gate-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        write_policy_fixture(self.checkout)
        (root / "state").mkdir()
        self.store = ControlStore(root / "state" / "control.db", checkout_root=self.checkout)
        self.addCleanup(self.store.close)
        self.store.migrate()

    def admit(self, ticket: str = "T-1") -> fdgate.Admission:
        text, code = intake_text(number=12)
        result = admit(
            self.store,
            AdmissionRequest(
                ref=ExternalRef("dsh", ticket),
                issue_number=12,
                base_sha=BASE,
                agent_id="dsh",
            ),
            intake=lambda: IntakeReport.parse(text, exit_code=code),
        )
        self.assertEqual(result.exit_code, 0, result.as_dict())
        admission = fdgate.find_admission(self.store, BRANCH)
        assert admission is not None
        return admission


class PullRequestFactsTests(unittest.TestCase):
    def test_parses_gh_json(self) -> None:
        facts = pr(state="open")
        self.assertEqual(facts.state, "OPEN")
        self.assertTrue(facts.is_draft)
        self.assertEqual(facts.head_sha, HEAD)

    def test_rejects_malformed_facts(self) -> None:
        for overrides in (
            {"number": True},
            {"number": 0},
            {"headRefOid": "B" * 40},
            {"headRefOid": "b" * 39},
            {"headRefName": ""},
            {"isDraft": "yes"},
            {"state": None},
            {"createdAt": "yesterday"},
            {"isCrossRepository": None},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(fdgate.GateInputError):
                    pr(**overrides)
        with self.assertRaises(fdgate.GateInputError):
            fdgate.PullRequestFacts.from_gh([])  # type: ignore[arg-type]

    def test_issue_references(self) -> None:
        self.assertTrue(fdgate.references_issue("Refs #12", 12))
        self.assertFalse(fdgate.references_issue("Refs #123", 12))
        self.assertFalse(fdgate.references_issue("Ref #12", 12))
        self.assertEqual(
            fdgate.closing_references("Closes #3, fixes: #4 and Resolved #5; refs #6"),
            (3, 4, 5),
        )
        self.assertEqual(fdgate.closing_references("Refs #12"), ())
        self.assertEqual(
            fdgate.closing_references(
                "Closes owner/repo#7\nFixes https://github.com/o/r/issues/8"
            ),
            (7, 8),
        )
        self.assertEqual(fdgate.closing_references("Fixes:#12 and fixes#13"), (12, 13))


class LookupAndPrecheckTests(GateFixture):
    def test_find_admission_by_branch(self) -> None:
        admission = self.admit()
        self.assertEqual(admission.issue, 12)
        self.assertEqual(admission.ref, ExternalRef("dsh", "T-1"))
        self.assertTrue(admission.external_workspace)
        self.assertIsNone(fdgate.find_admission(self.store, "dsh/99-other"))
        self.assertEqual(fdgate.admission_risk(self.store, admission), "R1")

    def test_precheck_matrix(self) -> None:
        admission = self.admit()
        self.assertEqual(fdgate.precheck(pr(), admission), fdgate.Precheck(None, ()))
        self.assertEqual(fdgate.precheck(pr(), None).decision, fdgate.REFUSED)
        self.assertEqual(fdgate.precheck(pr(state="CLOSED"), admission).decision, fdgate.REFUSED)
        escalation = fdgate.precheck(
            pr(isDraft=False, body="Closes #12\nFixes #13"), admission
        )
        self.assertEqual(escalation.decision, fdgate.NEEDS_HUMAN)
        self.assertEqual(len(escalation.reasons), 3)
        self.assertIn("#12, #13", escalation.reasons[2])

    def test_forks_and_older_pull_requests_are_refused(self) -> None:
        admission = self.admit()
        fork = fdgate.precheck(pr(isCrossRepository=True), admission)
        self.assertEqual(fork.decision, fdgate.REFUSED)
        self.assertIn("fork", fork.reasons[0])
        older = pr(createdAt="2000-01-01T00:00:00Z")
        self.assertFalse(fdgate.opened_after_claim(older, admission))
        self.assertEqual(fdgate.precheck(older, admission).decision, fdgate.REFUSED)
        self.assertEqual(
            fdgate.settle_precheck(pr(state="CLOSED", createdAt="2000-01-01T00:00:00Z"), admission).decision,
            fdgate.REFUSED,
        )

    def test_manifest_check_ids(self) -> None:
        manifest = {
            "checks": [
                {"id": "a", "required_for": ["R0", "R1"]},
                {"id": "b", "required_for": ["R2"]},
            ]
        }
        self.assertEqual(fdgate.manifest_check_ids(manifest, "R1"), ("a",))
        self.assertEqual(fdgate.manifest_check_ids(manifest, "R2"), ("b",))
        with self.assertRaises(fdgate.GateInputError):
            fdgate.manifest_check_ids({"checks": [{"id": "a"}]}, "R1")

    def test_released_or_lapsed_claims_are_refused(self) -> None:
        admission = self.admit()
        self.store._conn.execute(
            "UPDATE claims SET lease_expires_at = ? WHERE id = ?",
            (to_iso(utc_now() - timedelta(seconds=5)), admission.claim.id),
        )
        self.store._conn.commit()
        lapsed = fdgate.find_admission(self.store, BRANCH)
        check = fdgate.precheck(pr(), lapsed)
        self.assertEqual(check.decision, fdgate.REFUSED)
        self.assertIn("lease expired", check.reasons[0])


class RecordVerificationTests(GateFixture):
    def test_records_run_artifact_and_fact(self) -> None:
        admission = self.admit()
        recorded = fdgate.record_verification(
            self.store, admission, head_sha=HEAD, outcome="passed", receipt_digest=DIGEST
        )
        self.assertEqual(self.store.work_item_state(admission.work_item_id), "VALIDATING")
        run = self.store.run_record(recorded.run_id)
        self.assertEqual(run.run.status, "succeeded")
        self.assertEqual(run.run.head_sha, HEAD)
        self.assertEqual(run.run.engine_name, "dsh")
        self.assertEqual(run.run.model_identity, "unreported")
        self.assertEqual(
            [(a.kind, a.label, a.sha256) for a in run.artifacts],
            [("receipt", "verification-receipt", DIGEST)],
        )
        facts = [
            event["payload"]
            for event in self.store.events()
            if event["kind"] == "work_item.verification_recorded"
        ]
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["run_id"], recorded.run_id)

    def test_failure_requests_changes_and_a_new_head_validates_again(self) -> None:
        admission = self.admit()
        fdgate.record_verification(
            self.store, admission, head_sha=HEAD, outcome="failed", receipt_digest=DIGEST
        )
        self.assertEqual(self.store.work_item_state(admission.work_item_id), "CHANGES_REQUESTED")
        again = fdgate.record_verification(
            self.store, admission, head_sha=OTHER_HEAD, outcome="passed", receipt_digest="e" * 64
        )
        self.assertEqual(self.store.work_item_state(admission.work_item_id), "VALIDATING")
        self.assertTrue(again.run_id.endswith("-1"))

    def test_second_attempt_on_one_head_gets_a_new_run(self) -> None:
        admission = self.admit()
        first = fdgate.record_verification(
            self.store, admission, head_sha=HEAD, outcome="failed", receipt_digest=DIGEST
        )
        second = fdgate.record_verification(
            self.store, admission, head_sha=HEAD, outcome="passed", receipt_digest="e" * 64
        )
        self.assertNotEqual(first.run_id, second.run_id)

    def test_rejects_malformed_inputs(self) -> None:
        admission = self.admit()
        for kwargs in (
            {"head_sha": "short", "outcome": "passed", "receipt_digest": DIGEST},
            {"head_sha": HEAD, "outcome": "unknown", "receipt_digest": DIGEST},
            {"head_sha": HEAD, "outcome": "passed", "receipt_digest": "x"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ControlPlaneError):
                    fdgate.record_verification(self.store, admission, **kwargs)
        self.assertEqual(self.store.runs_for_work_item(admission.work_item_id), ())


class CommentAndNorthStarTests(GateFixture):
    def test_comment_is_deterministic_and_names_the_review_tier(self) -> None:
        admission = self.admit()
        result = fdgate.GateResult(
            fdgate.PASSED, (), pr=pr(), admission=admission, risk="R1", receipt_digest=DIGEST
        )
        body = fdgate.render_gate_comment(result)
        self.assertEqual(body, fdgate.render_gate_comment(result))
        self.assertIn(HEAD, body)
        self.assertIn(DIGEST, body)
        self.assertIn("I1", body)
        self.assertIn("READY_FOR_ACCEPTANCE", body)
        self.assertEqual(result.required_review, "I1")
        payload = fdgate.comment_payload(result)
        self.assertEqual(payload, {"pr": 7, "head_sha": HEAD, "decision": fdgate.PASSED})
        data = result.as_dict()
        self.assertEqual(data["exit_code"], 0)
        self.assertEqual(data["claim_id"], admission.claim.id)

    def test_surface_comment_lists_paths(self) -> None:
        admission = self.admit()
        result = fdgate.GateResult(
            fdgate.NEEDS_HUMAN,
            ("touches the surface",),
            pr=pr(),
            admission=admission,
            risk="R1",
            surface_changes=(".agents/verification/manifest.json",),
        )
        body = fdgate.render_gate_comment(result)
        self.assertIn("`.agents/verification/manifest.json`", body)
        self.assertEqual(result.exit_code, 3)
        with self.assertRaises(fdgate.GateInputError):
            fdgate.render_gate_comment(fdgate.GateResult(fdgate.REFUSED, ()))

    def test_northstar_record(self) -> None:
        admission = self.admit()
        record = fdgate.northstar_record(
            "gate",
            fdgate.PASSED,
            admission=admission,
            pr=pr(),
            human_action=fdgate.human_action_for("gate", fdgate.PASSED, "I1"),
            at="2026-12-05T00:00:00+00:00",
        )
        self.assertEqual(record["ticket"], "T-1")
        self.assertEqual(record["head_sha"], HEAD)
        self.assertEqual(record["human_action"], "review (I1) and accept")


class SettleTests(GateFixture):
    def test_settle_precheck_and_release(self) -> None:
        admission = self.admit()
        self.assertEqual(fdgate.settle_precheck(pr(), admission).decision, fdgate.REFUSED)
        self.assertEqual(fdgate.settle_precheck(pr(state="MERGED"), None).decision, fdgate.REFUSED)
        merged = pr(state="MERGED")
        self.assertEqual(fdgate.settle_precheck(merged, admission).decision, None)
        self.assertEqual(fdgate.release_admission(self.store, admission, merged), "released")
        self.assertEqual(self.store.get_claim(admission.claim.id).state, "released")
        self.assertEqual(fdgate.release_admission(self.store, admission, merged), "already")

    def test_lapsed_claim_is_reported(self) -> None:
        admission = self.admit()
        self.store._conn.execute(
            "UPDATE claims SET lease_expires_at = ? WHERE id = ?",
            (to_iso(utc_now() - timedelta(seconds=5)), admission.claim.id),
        )
        self.store._conn.commit()
        self.assertEqual(
            fdgate.release_admission(self.store, admission, pr(state="CLOSED")), "lapsed"
        )


if __name__ == "__main__":
    unittest.main()
