#!/usr/bin/env python3
"""Behavioural tests for the READY_FOR_ACCEPTANCE handoff marker (Issue #52).

The marker is E1 evidence 12: the controller may create at most a draft pull
request and record that it is ready for acceptance; merging, deploying,
handling credentials and placing orders stay with humans. The tests only use
the standard library and a temporary state directory outside any checkout.

The public handoff entry is gated on persisted verification, Review and
Acceptance Packet facts and on the succeeded run row they point at. The
handoff itself is versioned: a lifecycle event retires the previous marker,
and a new candidate appends a new marker that supersedes it.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tests.policy_support import write_policy_fixture

from groundwork.control_plane import (
    ACCEPTANCE_PACKET_EVENT_KIND,
    HANDOFF_EVENT_KIND,
    HANDOFF_FACT_EVENT_KINDS,
    REVIEW_EVENT_KIND,
    VERIFICATION_EVENT_KIND,
    ClosureRequester,
    ControlPlaneError,
    ControlStore,
    HandoffConflict,
    HandoffRecord,
    UnknownRecord,
    close_preauthorized,
)

CONTRACT_DIGEST = "c" * 64
HEAD_SHA = "a" * 40
OTHER_HEAD_SHA = "b" * 40
PACKET_DIGEST = "d" * 64
OTHER_PACKET_DIGEST = "e" * 64
REPORT_DIGEST = "1" * 64
RECEIPT_DIGEST = "2" * 64
PR_URL = "https://github.com/skyold/groundwork/pull/52"
OTHER_PR_URL = "https://github.com/skyold/groundwork/pull/53"
CLOSURE_EVIDENCE_DIGEST = "f" * 64
CONTROLLER = ClosureRequester("controller", "dsh-controller")
CLOSURE_EVIDENCE = {
    "head_sha": HEAD_SHA,
    "parent_pr": 52,
    "oracle_id": "issue-52:acceptance-handoff",
    "receipt_digest": CLOSURE_EVIDENCE_DIGEST,
}


class HandoffTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="handoff-")
        self.addCleanup(self._temporary.cleanup)
        root = Path(self._temporary.name)
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        state = root / "state"
        state.mkdir()
        self.policy_directory = root / "policy"
        self.policy_directory.mkdir()
        write_policy_fixture(self.policy_directory)
        self.database_path = state / "control.db"
        self.store = ControlStore(
            self.database_path,
            checkout_root=self.checkout,
            policy_root=self.policy_directory,
        )
        self.addCleanup(self.store.close)
        self.store.migrate()
        self.seed()
        self.claim_id = self.setup_claim()
        if self.claim_id is None:
            self.transition("CLAIMED", "IN_PROGRESS", "VALIDATING")
        else:
            self.transition("IN_PROGRESS", "VALIDATING")

    def setup_claim(self) -> str | None:
        """Hook for tests that need a live claim before the item moves on."""
        return None

    def insert_legacy_handoff(self, run_id: str, *, marker: bool = True) -> None:
        """Write pre-hardening facts (and optionally a marker) straight into the log."""
        at = "2026-01-01T00:00:00.000000+00:00"
        facts = (
            (VERIFICATION_EVENT_KIND, "passed", RECEIPT_DIGEST),
            (REVIEW_EVENT_KIND, "accepted", REPORT_DIGEST),
            (ACCEPTANCE_PACKET_EVENT_KIND, "accepted", PACKET_DIGEST),
        )
        with sqlite3.connect(str(self.database_path)) as connection:
            for kind, status, digest in facts:
                payload = {
                    "kind": kind,
                    "run_id": run_id,
                    "head_sha": HEAD_SHA,
                    "status": status,
                    "digest": digest,
                    "recorded_at": at,
                }
                connection.execute(
                    "INSERT INTO events (at, kind, subject, payload_json)"
                    " VALUES (?, ?, ?, ?)",
                    (at, kind, "work_item:wi-52", json.dumps(payload, sort_keys=True)),
                )
            if marker:
                payload = {
                    "marker": "READY_FOR_ACCEPTANCE",
                    "pr_url": PR_URL,
                    "head_sha": HEAD_SHA,
                    "packet_digest": PACKET_DIGEST,
                    "marked_at": at,
                    "version": 1,
                }
                connection.execute(
                    "INSERT INTO events (at, kind, subject, payload_json)"
                    " VALUES (?, ?, ?, ?)",
                    (
                        at,
                        HANDOFF_EVENT_KIND,
                        "work_item:wi-52",
                        json.dumps(payload, sort_keys=True),
                    ),
                )

    def force_claim_expiry(self, claim_id: str) -> None:
        with sqlite3.connect(str(self.database_path)) as connection:
            connection.execute(
                "UPDATE claims SET lease_expires_at = ? WHERE id = ?",
                ("2000-01-01T00:00:00.000000+00:00", claim_id),
            )

    def seed(self) -> None:
        self.store.record_requirement(
            "req-52", title="E1 evidence 12", contract_digest=CONTRACT_DIGEST
        )
        self.store.register_envelope(
            "env-52",
            requirement_id="req-52",
            risk_ceiling="R2",
            max_work_items=4,
            allowed_issue_classes=("agent-implementation",),
            closure_authority="agent",
            closure_policies=("agent-implementation",),
            budget={"rounds": 2, "findings": 3},
        )
        self.store.freeze_envelope("env-52")
        self.store.create_work_graph(
            "graph-52", requirement_id="req-52", envelope_id="env-52"
        )
        self.store.add_work_item(
            "wi-52",
            graph_id="graph-52",
            title="acceptance handoff",
            issue_class="agent-implementation",
            closure_policy="agent-implementation",
        )
        self.store.transition_work_item("wi-52", "READY")

    def transition(self, *states: str) -> None:
        for state in states:
            self.store.transition_work_item("wi-52", state)

    def record_artifacts(
        self,
        run_id: str,
        packet_digest: str = PACKET_DIGEST,
        *,
        verification_kind: str = "receipt",
    ) -> None:
        self.store.record_run_artifact(
            run_id,
            label="verification-receipt",
            kind=verification_kind,
            sha256=RECEIPT_DIGEST,
        )
        self.store.record_run_artifact(
            run_id, label="review-report", kind="report", sha256=REPORT_DIGEST
        )
        self.store.record_run_artifact(
            run_id, label="acceptance-packet", kind="report", sha256=packet_digest
        )

    def start_succeeded_run(
        self,
        head_sha: str,
        *,
        run_id: str | None = None,
        packet_digest: str = PACKET_DIGEST,
        artifacts: bool = True,
        verification_kind: str = "receipt",
    ) -> str:
        run_id = run_id or f"run-52-{head_sha[:8]}-{packet_digest[:8]}"
        known = {run.id for run in self.store.runs_for_work_item("wi-52")}
        if run_id in known:
            return run_id
        self.store.start_run(
            run_id,
            work_item_id="wi-52",
            agent_role="implementation",
            engine_name="local-patch",
            engine_version="1",
            model_identity="test/model",
            role_package_version="role-1",
            toolset_version="tools-1",
            prompt_digest="a" * 64,
            allowed_permissions=("read_files", "write_worktree", "run_tests"),
            base_sha=head_sha,
        )
        if artifacts:
            self.record_artifacts(
                run_id, packet_digest, verification_kind=verification_kind
            )
        self.store.finish_run(run_id, status="succeeded", head_sha=head_sha)
        return run_id

    def record_facts(
        self,
        *,
        head_sha: str = HEAD_SHA,
        packet_digest: str = PACKET_DIGEST,
        verification: str = "passed",
        review: str = "accepted",
        acceptance: str = "accepted",
    ) -> str:
        run_id = self.start_succeeded_run(head_sha, packet_digest=packet_digest)
        self.store.record_verification_fact(
            "wi-52",
            run_id=run_id,
            head_sha=head_sha,
            outcome=verification,
            receipt_digest=RECEIPT_DIGEST,
        )
        self.store.record_review_fact(
            "wi-52",
            run_id=run_id,
            head_sha=head_sha,
            status=review,
            report_digest=REPORT_DIGEST,
        )
        self.store.record_acceptance_packet_fact(
            "wi-52",
            run_id=run_id,
            head_sha=head_sha,
            status=acceptance,
            packet_digest=packet_digest,
        )
        return run_id

    def arguments(self, **overrides: str) -> dict[str, str]:
        arguments = {
            "pr_url": PR_URL,
            "head_sha": HEAD_SHA,
            "packet_digest": PACKET_DIGEST,
        }
        arguments.update(overrides)
        return arguments

    def mark(self, **overrides: str):
        arguments = self.arguments(**overrides)
        self.record_facts(
            head_sha=arguments["head_sha"],
            packet_digest=arguments["packet_digest"],
        )
        return self.store.mark_ready_for_acceptance("wi-52", **arguments)

    def close(self, **overrides):
        """Close through the closure policy; the generic transition cannot."""
        arguments = {
            "policy": "agent-implementation",
            "evidence_digest": CLOSURE_EVIDENCE_DIGEST,
            "evidence": CLOSURE_EVIDENCE,
            "requester": CONTROLLER,
            "operation_key": "closure:wi-52:test-1",
        }
        arguments.update(overrides)
        return close_preauthorized(self.store, "wi-52", **arguments)

    def handoff_events(self) -> list[dict]:
        return [
            event
            for event in self.store.events()
            if event["kind"] == HANDOFF_EVENT_KIND
        ]

    def fact_events(self) -> list[dict]:
        return [
            event
            for event in self.store.events()
            if event["kind"] in HANDOFF_FACT_EVENT_KINDS
        ]


class MarkerTests(HandoffTestCase):
    def test_unknown_item_is_rejected(self) -> None:
        with self.assertRaises(UnknownRecord):
            self.store.mark_ready_for_acceptance(
                "wi-missing",
                pr_url=PR_URL,
                head_sha=HEAD_SHA,
                packet_digest=PACKET_DIGEST,
            )

    def test_marker_is_absent_before_marking(self) -> None:
        self.assertIsNone(self.store.handoff_record("wi-52"))

    def test_marker_records_bound_facts(self) -> None:
        record = self.mark()
        self.assertIsInstance(record, HandoffRecord)
        self.assertEqual(record.work_item_id, "wi-52")
        self.assertEqual(record.pr_url, PR_URL)
        self.assertEqual(record.head_sha, HEAD_SHA)
        self.assertEqual(record.packet_digest, PACKET_DIGEST)
        self.assertTrue(record.marked_at)
        self.assertEqual(record.version, 1)
        self.assertIsNone(record.supersedes)
        self.assertEqual(self.store.handoff_record("wi-52"), record)

    def test_marker_is_append_only_and_replayable(self) -> None:
        record = self.mark()
        events = self.handoff_events()
        self.assertEqual(len(events), 1)
        payload = events[0]["payload"]
        self.assertEqual(payload["marker"], "READY_FOR_ACCEPTANCE")
        self.assertEqual(payload["pr_url"], PR_URL)
        self.assertEqual(payload["head_sha"], HEAD_SHA)
        self.assertEqual(payload["packet_digest"], PACKET_DIGEST)
        self.assertEqual(payload["marked_at"], record.marked_at)
        self.assertEqual(payload["version"], 1)
        self.assertNotIn("supersedes", payload)
        self.assertEqual(
            sorted(payload),
            [
                "head_sha",
                "marked_at",
                "marker",
                "packet_digest",
                "pr_url",
                "version",
            ],
        )

    def test_marker_does_not_change_work_item_state(self) -> None:
        self.mark()
        self.assertEqual(self.store.work_item_state("wi-52"), "VALIDATING")

    def test_repeat_with_identical_facts_is_idempotent(self) -> None:
        first = self.mark()
        second = self.mark()
        self.assertEqual(first, second)
        self.assertEqual(len(self.handoff_events()), 1)

    def test_closing_invalidates_the_marker_and_refuses_a_replay(self) -> None:
        self.mark()
        self.transition("RESOLVED")
        self.close()
        self.assertEqual(self.store.work_item_state("wi-52"), "CLOSED")
        self.assertIsNone(self.store.handoff_record("wi-52"))
        with self.assertRaises(HandoffConflict):
            self.mark()
        self.assertEqual(len(self.handoff_events()), 1)

    def test_conflicting_head_is_rejected(self) -> None:
        self.mark()
        with self.assertRaises(HandoffConflict):
            self.mark(head_sha=OTHER_HEAD_SHA)
        self.assertEqual(len(self.handoff_events()), 1)
        self.assertEqual(self.store.handoff_record("wi-52").head_sha, HEAD_SHA)

    def test_conflicting_packet_is_rejected(self) -> None:
        self.mark()
        with self.assertRaises(HandoffConflict):
            self.mark(packet_digest=OTHER_PACKET_DIGEST)
        self.assertEqual(len(self.handoff_events()), 1)


class PersistedFactGateTests(HandoffTestCase):
    """Finding 3: caller-supplied status strings are never sufficient."""

    def test_caller_strings_alone_do_not_mark_ready(self) -> None:
        self.assertEqual(self.store.work_item_state("wi-52"), "VALIDATING")
        with self.assertRaises(HandoffConflict) as captured:
            self.store.mark_ready_for_acceptance(
                "wi-52",
                pr_url=PR_URL,
                head_sha=HEAD_SHA,
                packet_digest=PACKET_DIGEST,
            )
        self.assertIn("no recorded verification fact", str(captured.exception))
        self.assertIn("no recorded review fact", str(captured.exception))
        self.assertIn("no recorded acceptance packet fact", str(captured.exception))
        self.assertEqual(self.handoff_events(), [])
        self.assertIsNone(self.store.handoff_record("wi-52"))

    def test_failed_verification_fact_blocks_the_marker(self) -> None:
        self.record_facts(verification="failed")
        with self.assertRaises(HandoffConflict) as captured:
            self.store.mark_ready_for_acceptance(
                "wi-52",
                pr_url=PR_URL,
                head_sha=HEAD_SHA,
                packet_digest=PACKET_DIGEST,
            )
        self.assertIn("verification", str(captured.exception))
        self.assertEqual(self.handoff_events(), [])

    def test_unavailable_verification_fact_blocks_the_marker(self) -> None:
        self.record_facts(verification="unavailable")
        with self.assertRaises(HandoffConflict):
            self.store.mark_ready_for_acceptance(
                "wi-52",
                pr_url=PR_URL,
                head_sha=HEAD_SHA,
                packet_digest=PACKET_DIGEST,
            )
        self.assertEqual(self.handoff_events(), [])

    def test_rejected_review_fact_blocks_the_marker(self) -> None:
        self.record_facts(review="rejected")
        with self.assertRaises(HandoffConflict) as captured:
            self.store.mark_ready_for_acceptance(
                "wi-52",
                pr_url=PR_URL,
                head_sha=HEAD_SHA,
                packet_digest=PACKET_DIGEST,
            )
        self.assertIn("review", str(captured.exception))
        self.assertEqual(self.handoff_events(), [])

    def test_rejected_acceptance_fact_blocks_the_marker(self) -> None:
        self.record_facts(acceptance="rejected")
        with self.assertRaises(HandoffConflict) as captured:
            self.store.mark_ready_for_acceptance(
                "wi-52",
                pr_url=PR_URL,
                head_sha=HEAD_SHA,
                packet_digest=PACKET_DIGEST,
            )
        self.assertIn("acceptance packet", str(captured.exception))
        self.assertEqual(self.handoff_events(), [])

    def test_facts_for_another_head_do_not_authorize_this_head(self) -> None:
        self.record_facts(head_sha=HEAD_SHA)
        with self.assertRaises(HandoffConflict) as captured:
            self.store.mark_ready_for_acceptance(
                "wi-52",
                pr_url=PR_URL,
                head_sha=OTHER_HEAD_SHA,
                packet_digest=PACKET_DIGEST,
            )
        self.assertIn("another head SHA", str(captured.exception))
        self.assertEqual(self.handoff_events(), [])

    def test_facts_for_another_packet_do_not_authorize_this_packet(self) -> None:
        self.record_facts(packet_digest=OTHER_PACKET_DIGEST)
        with self.assertRaises(HandoffConflict) as captured:
            self.store.mark_ready_for_acceptance(
                "wi-52",
                pr_url=PR_URL,
                head_sha=HEAD_SHA,
                packet_digest=PACKET_DIGEST,
            )
        self.assertIn("another packet digest", str(captured.exception))
        self.assertEqual(self.handoff_events(), [])

    def test_facts_are_append_only_events_bound_to_the_run(self) -> None:
        run_id = self.record_facts()
        kinds = [event["kind"] for event in self.fact_events()]
        self.assertEqual(
            kinds,
            [
                VERIFICATION_EVENT_KIND,
                REVIEW_EVENT_KIND,
                ACCEPTANCE_PACKET_EVENT_KIND,
            ],
        )
        for event in self.fact_events():
            self.assertEqual(event["subject"], "work_item:wi-52")
            self.assertEqual(event["payload"]["run_id"], run_id)
            self.assertEqual(event["payload"]["head_sha"], HEAD_SHA)

    def test_fact_recorder_rejects_a_run_of_another_work_item(self) -> None:
        self.store.add_work_item(
            "wi-other",
            graph_id="graph-52",
            title="other item",
            issue_class="agent-implementation",
            closure_policy="agent-implementation",
        )
        self.store.transition_work_item("wi-other", "READY")
        self.store.transition_work_item("wi-other", "CLAIMED")
        self.store.transition_work_item("wi-other", "IN_PROGRESS")
        self.store.start_run(
            "run-other",
            work_item_id="wi-other",
            agent_role="implementation",
            engine_name="local-patch",
            engine_version="1",
            model_identity="test/model",
            role_package_version="role-1",
            toolset_version="tools-1",
            prompt_digest="a" * 64,
            allowed_permissions=("read_files",),
            base_sha=HEAD_SHA,
        )
        self.store.finish_run("run-other", status="succeeded", head_sha=HEAD_SHA)
        with self.assertRaises(HandoffConflict):
            self.store.record_verification_fact(
                "wi-52",
                run_id="run-other",
                head_sha=HEAD_SHA,
                outcome="passed",
                receipt_digest=RECEIPT_DIGEST,
            )
        self.assertEqual(self.fact_events(), [])

    def test_fact_recorder_rejects_a_run_at_another_head(self) -> None:
        other_run = self.start_succeeded_run(OTHER_HEAD_SHA)
        with self.assertRaises(HandoffConflict):
            self.store.record_verification_fact(
                "wi-52",
                run_id=other_run,
                head_sha=HEAD_SHA,
                outcome="passed",
                receipt_digest=RECEIPT_DIGEST,
            )
        self.assertEqual(self.fact_events(), [])

    def test_fact_recorder_rejects_a_non_succeeded_run(self) -> None:
        self.store.start_run(
            "run-running",
            work_item_id="wi-52",
            agent_role="implementation",
            engine_name="local-patch",
            engine_version="1",
            model_identity="test/model",
            role_package_version="role-1",
            toolset_version="tools-1",
            prompt_digest="a" * 64,
            allowed_permissions=("read_files",),
            base_sha=HEAD_SHA,
        )
        with self.assertRaises(HandoffConflict):
            self.store.record_verification_fact(
                "wi-52",
                run_id="run-running",
                head_sha=HEAD_SHA,
                outcome="passed",
                receipt_digest=RECEIPT_DIGEST,
            )
        self.assertEqual(self.fact_events(), [])

    def test_fact_recorder_rejects_an_unknown_outcome(self) -> None:
        run_id = self.start_succeeded_run(HEAD_SHA)
        with self.assertRaises(ControlPlaneError):
            self.store.record_verification_fact(
                "wi-52",
                run_id=run_id,
                head_sha=HEAD_SHA,
                outcome="probably",
                receipt_digest=RECEIPT_DIGEST,
            )
        self.assertEqual(self.fact_events(), [])


class SupersedingMarkerTests(HandoffTestCase):
    """Finding 4: a rejected candidate can hand off a newer candidate."""

    def test_lifecycle_event_retires_the_marker(self) -> None:
        self.mark()
        self.transition("CHANGES_REQUESTED")
        self.assertIsNone(self.store.handoff_record("wi-52"))

    def test_new_candidate_supersedes_the_rejected_one(self) -> None:
        first = self.mark()
        first_event_id = self.handoff_events()[0]["id"]
        self.transition("CHANGES_REQUESTED", "IN_PROGRESS", "VALIDATING")
        second = self.mark(
            pr_url=OTHER_PR_URL,
            head_sha=OTHER_HEAD_SHA,
            packet_digest=OTHER_PACKET_DIGEST,
        )
        self.assertEqual(second.version, 2)
        self.assertEqual(second.supersedes, str(first_event_id))
        self.assertEqual(second.head_sha, OTHER_HEAD_SHA)
        self.assertEqual(second.packet_digest, OTHER_PACKET_DIGEST)
        self.assertEqual(self.store.handoff_record("wi-52"), second)
        self.assertEqual(len(self.handoff_events()), 2)
        self.assertNotEqual(first, second)
        payload = self.handoff_events()[1]["payload"]
        self.assertEqual(payload["version"], 2)
        self.assertEqual(payload["supersedes"], str(first_event_id))

    def test_new_version_is_appended_even_with_identical_facts(self) -> None:
        self.mark()
        self.transition("CHANGES_REQUESTED", "IN_PROGRESS", "VALIDATING")
        second = self.mark()
        self.assertEqual(second.version, 2)
        self.assertEqual(second.head_sha, HEAD_SHA)
        self.assertEqual(len(self.handoff_events()), 2)
        self.assertEqual(self.store.handoff_record("wi-52"), second)

    def test_closing_after_a_new_version_retires_it(self) -> None:
        self.mark()
        self.transition("CHANGES_REQUESTED", "IN_PROGRESS", "VALIDATING")
        self.mark(
            pr_url=OTHER_PR_URL,
            head_sha=OTHER_HEAD_SHA,
            packet_digest=OTHER_PACKET_DIGEST,
        )
        self.transition("RESOLVED")
        self.close()
        self.assertIsNone(self.store.handoff_record("wi-52"))
        self.assertEqual(len(self.handoff_events()), 2)


class StateGateTests(HandoffTestCase):
    def test_ready_state_is_rejected(self) -> None:
        self.store.add_work_item(
            "wi-ready",
            graph_id="graph-52",
            title="ready item",
            issue_class="agent-implementation",
            closure_policy="agent-implementation",
        )
        self.store.transition_work_item("wi-ready", "READY")
        with self.assertRaises(HandoffConflict):
            self.store.mark_ready_for_acceptance(
                "wi-ready",
                pr_url=PR_URL,
                head_sha=HEAD_SHA,
                packet_digest=PACKET_DIGEST,
            )
        self.assertEqual(len(self.handoff_events()), 0)

    def test_resolved_state_is_accepted(self) -> None:
        self.transition("CHANGES_REQUESTED", "IN_PROGRESS", "VALIDATING", "RESOLVED")
        record = self.mark()
        self.assertEqual(record.head_sha, HEAD_SHA)


class InputValidationTests(HandoffTestCase):
    def assert_rejected(self, message: str, **overrides: str) -> None:
        with self.assertRaises(ControlPlaneError) as captured:
            self.store.mark_ready_for_acceptance(
                "wi-52", **self.arguments(**overrides)
            )
        self.assertIn(message, str(captured.exception))

    def test_http_url_is_rejected(self) -> None:
        self.assert_rejected(
            "pull request", pr_url="http://github.com/skyold/groundwork/pull/52"
        )

    def test_non_numeric_pull_number_is_rejected(self) -> None:
        self.assert_rejected(
            "pull request", pr_url="https://github.com/skyold/groundwork/pull/abc"
        )

    def test_zero_pull_number_is_rejected(self) -> None:
        self.assert_rejected(
            "pull request", pr_url="https://github.com/skyold/groundwork/pull/0"
        )

    def test_short_head_sha_is_rejected(self) -> None:
        self.assert_rejected("head_sha", head_sha="a" * 39)

    def test_non_hex_packet_digest_is_rejected(self) -> None:
        self.assert_rejected("packet_digest", packet_digest="z" * 64)

    def test_short_packet_digest_is_rejected(self) -> None:
        self.assert_rejected("packet_digest", packet_digest="d" * 63)

    def test_invalid_input_writes_no_event(self) -> None:
        with self.assertRaises(ControlPlaneError):
            self.store.mark_ready_for_acceptance(
                "wi-52", **self.arguments(head_sha="short")
            )
        self.assertEqual(len(self.handoff_events()), 0)

class FactArtifactBindingTests(HandoffTestCase):
    """Issue #59: a fact without its run artifact never authorizes anything."""

    def test_recorder_refuses_a_fact_without_its_run_artifact(self) -> None:
        run_id = self.start_succeeded_run(HEAD_SHA, artifacts=False)
        with self.assertRaises(HandoffConflict) as captured:
            self.store.record_verification_fact(
                "wi-52",
                run_id=run_id,
                head_sha=HEAD_SHA,
                outcome="passed",
                receipt_digest=RECEIPT_DIGEST,
            )
        self.assertIn(
            "has no run artifact 'verification-receipt'", str(captured.exception)
        )
        self.assertEqual(self.fact_events(), [])

    def test_recorder_refuses_an_artifact_of_the_wrong_kind(self) -> None:
        run_id = self.start_succeeded_run(HEAD_SHA, verification_kind="report")
        with self.assertRaises(HandoffConflict) as captured:
            self.store.record_verification_fact(
                "wi-52",
                run_id=run_id,
                head_sha=HEAD_SHA,
                outcome="passed",
                receipt_digest=RECEIPT_DIGEST,
            )
        self.assertIn("not receipt", str(captured.exception))
        self.assertEqual(self.fact_events(), [])

    def test_read_path_ignores_a_legacy_marker_without_artifact_facts(self) -> None:
        run_id = self.start_succeeded_run(HEAD_SHA, artifacts=False)
        self.insert_legacy_handoff(run_id)
        self.assertIsNone(self.store.handoff_record("wi-52"))

    def test_legacy_facts_without_artifacts_do_not_authorize_a_new_marker(self) -> None:
        run_id = self.start_succeeded_run(HEAD_SHA, artifacts=False)
        self.insert_legacy_handoff(run_id, marker=False)
        with self.assertRaises(HandoffConflict) as captured:
            self.store.mark_ready_for_acceptance("wi-52", **self.arguments())
        self.assertIn(
            "has no run artifact 'verification-receipt'", str(captured.exception)
        )
        self.assertEqual(self.handoff_events(), [])


class ClaimBoundMarkerTests(HandoffTestCase):
    """Issue #59: a marker bound to a claim dies with the claim."""

    def setup_claim(self) -> str | None:
        record = self.store.claim(
            "wi-52",
            run_id="run-claim",
            base_sha=HEAD_SHA,
            branch="codex/59-handoff",
            worktree=str(self.checkout),
            lease_seconds=600,
        )
        return record.id

    def test_marker_records_the_live_claim(self) -> None:
        self.mark()
        payload = self.handoff_events()[0]["payload"]
        self.assertEqual(payload["claim_id"], self.claim_id)

    def test_released_claim_retires_the_marker(self) -> None:
        self.mark()
        self.store.release_claim(
            self.claim_id, run_id="run-claim", reason="handoff test"
        )
        self.assertIsNone(self.store.handoff_record("wi-52"))
        with self.assertRaises(HandoffConflict) as captured:
            self.store.mark_ready_for_acceptance("wi-52", **self.arguments())
        self.assertIn("needs a live claim", str(captured.exception))
        self.assertEqual(len(self.handoff_events()), 1)

    def test_elapsed_lease_retires_the_marker(self) -> None:
        self.mark()
        self.force_claim_expiry(self.claim_id)
        self.assertIsNone(self.store.handoff_record("wi-52"))
        with self.assertRaises(HandoffConflict) as captured:
            self.store.mark_ready_for_acceptance("wi-52", **self.arguments())
        self.assertIn("lease expired", str(captured.exception))

    def test_expired_claim_blocks_marking(self) -> None:
        self.force_claim_expiry(self.claim_id)
        self.record_facts()
        with self.assertRaises(HandoffConflict) as captured:
            self.store.mark_ready_for_acceptance("wi-52", **self.arguments())
        self.assertIn("lease expired", str(captured.exception))
        self.assertEqual(self.handoff_events(), [])

    def test_takeover_binds_the_new_marker_to_the_new_claim(self) -> None:
        self.mark()
        self.force_claim_expiry(self.claim_id)
        taken = self.store.take_over(
            self.claim_id,
            run_id="run-takeover",
            base_sha=HEAD_SHA,
            branch="codex/59-handoff",
            worktree=str(self.checkout),
            lease_seconds=600,
        )
        record = self.mark()
        self.assertEqual(record.version, 2)
        self.assertEqual(
            self.handoff_events()[-1]["payload"]["claim_id"], taken.id
        )


if __name__ == "__main__":
    unittest.main()
