#!/usr/bin/env python3
"""Behavioural tests for closure policy, reconciliation and reopen (Issue #54).

Evidence 9 requires automatic closure to be limited to pre-authorized classes,
the creator identity alone to be insufficient, unknown outcomes to be
reconciled first, and policy-driven reopen to keep the closure history. The
tests use only the standard library and a temporary state directory outside any
checkout.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from groundwork.control_plane import (
    CLOSURE_OPERATION_KIND,
    LOCAL_CLOSE_OPERATION_KIND,
    LOCAL_REOPEN_OPERATION_KIND,
    PREAUTHORIZED_ISSUE_CLASSES,
    REOPEN_OPERATION_KIND,
    REOPEN_POLICIES,
    ClaimConflict,
    ClosureDenied,
    ClosureRequester,
    ControlPlaneError,
    ControlStore,
    InvalidWorkItemTransition,
    OperationConflict,
    OperationNotReconciled,
    UnknownRecord,
    begin_closure_operation,
    close_preauthorized,
    closure_operation_payload,
    payload_digest,
    reconcile_closure,
    record_closure_unknown,
    reopen_work_item,
)

CONTRACT_DIGEST = "c" * 64
EVIDENCE_DIGEST = "e" * 64
CONTROLLER = ClosureRequester("controller", "dsh-controller")
HUMAN = ClosureRequester("human", "skyold")
EVIDENCE = {
    "head_sha": "a" * 40,
    "parent_pr": 54,
    "oracle_id": "issue-54:i2-receipt",
    "receipt_digest": EVIDENCE_DIGEST,
}
REVIEW_EVIDENCE = dict(EVIDENCE, review_receipt_digest="d" * 64)


class ClosureTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="closures-")
        self.addCleanup(self._temporary.cleanup)
        root = Path(self._temporary.name)
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        state = root / "state"
        state.mkdir()
        self.store = ControlStore(state / "control.db", checkout_root=self.checkout)
        self.addCleanup(self.store.close)
        self.store.migrate()
        self._close_sequence = 0
        self._reopen_sequence = 0
        self.seed()
        self.transition("wi-54", "CLAIMED", "IN_PROGRESS", "VALIDATING")

    def seed(self) -> None:
        self.store.record_requirement(
            "req-54", title="E1 evidence 9", contract_digest=CONTRACT_DIGEST
        )
        self.store.register_envelope(
            "env-54",
            requirement_id="req-54",
            risk_ceiling="R2",
            max_work_items=4,
            allowed_issue_classes=("agent-implementation", "requirement"),
            closure_authority="agent",
            closure_policies=("agent-implementation",),
            budget={"rounds": 2, "findings": 3},
        )
        self.store.freeze_envelope("env-54")
        self.store.create_work_graph(
            "graph-54", requirement_id="req-54", envelope_id="env-54"
        )
        for item_id, issue_class in (
            ("wi-54", "agent-implementation"),
            ("wi-bad", "requirement"),
        ):
            self.store.add_work_item(
                item_id,
                graph_id="graph-54",
                title=item_id,
                issue_class=issue_class,
                closure_policy="agent-implementation",
            )
            self.store.transition_work_item(item_id, "READY")

    def transition(self, item_id: str, *states: str) -> None:
        for state in states:
            self.store.transition_work_item(item_id, state)

    def close(self, item_id: str = "wi-54", **overrides):
        arguments = {
            "policy": "agent-implementation",
            "evidence_digest": EVIDENCE_DIGEST,
            "evidence": EVIDENCE,
            "requester": CONTROLLER,
        }
        if "operation_key" not in overrides:
            self._close_sequence += 1
            arguments["operation_key"] = (
                f"closure:{item_id}:test-{self._close_sequence}"
            )
        arguments.update(overrides)
        self.last_close_key = arguments["operation_key"]
        return close_preauthorized(self.store, item_id, **arguments)


class PreauthorizedClosureTests(ClosureTestCase):
    def test_controller_closes_preauthorized_class(self) -> None:
        event = self.close()
        self.assertEqual(event.work_item_id, "wi-54")
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(len(self.store.closure_events()), 1)
        operation = self.store.get_operation(self.last_close_key)
        self.assertEqual(operation.kind, LOCAL_CLOSE_OPERATION_KIND)
        self.assertEqual(operation.status, "succeeded")

    def test_close_without_an_operation_key_writes_nothing(self) -> None:
        before = self.store.event_count()
        with self.assertRaises(ClosureDenied):
            self.close(operation_key=None)
        with self.assertRaises(ClosureDenied):
            self.close(operation_key="   ")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
        self.assertEqual(self.store.closure_events(), [])
        self.assertEqual(self.store.operations_with_prefix("closure:wi-54:"), [])

    def test_same_close_key_retry_returns_the_original_event(self) -> None:
        first = self.close()
        key = self.last_close_key
        before = self.store.event_count()
        again = self.close(operation_key=key)
        self.assertEqual(again.id, first.id)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(len(self.store.closure_events()), 1)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(self.store.get_operation(key).status, "succeeded")
        closed = [
            item
            for item in self.store.events()
            if item["kind"] == "work_item.closed"
        ]
        self.assertEqual(len(closed), 1)

    def test_same_close_key_with_different_evidence_conflicts(self) -> None:
        self.close()
        key = self.last_close_key
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.close(operation_key=key, evidence_digest="f" * 64)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(len(self.store.closure_events()), 1)
        self.assertEqual(
            self.store.closure_events()[0].evidence_digest, EVIDENCE_DIGEST
        )

    def test_same_close_key_with_different_structured_evidence_conflicts(self) -> None:
        self.close()
        key = self.last_close_key
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.close(operation_key=key, evidence=REVIEW_EVIDENCE)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(len(self.store.closure_events()), 1)

    def test_close_without_structured_evidence_writes_nothing(self) -> None:
        before = self.store.event_count()
        with self.assertRaises(ClosureDenied):
            self.close(evidence=None)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
        self.assertEqual(self.store.closure_events(), [])
        self.assertEqual(self.store.operations_with_prefix("closure:wi-54:"), [])

    def test_close_rejects_malformed_evidence(self) -> None:
        cases = (
            {},
            {key: value for key, value in EVIDENCE.items() if key != "parent_pr"},
            dict(EVIDENCE, head_sha="A" * 40),
            dict(EVIDENCE, head_sha="a" * 39),
            dict(EVIDENCE, parent_pr=0),
            dict(EVIDENCE, parent_pr=True),
            dict(EVIDENCE, parent_pr="54"),
            dict(EVIDENCE, receipt_digest="e" * 40),
            dict(EVIDENCE, oracle_id="bad id"),
            dict(EVIDENCE, head_sha=123),
            dict(EVIDENCE, head_sha=[]),
            dict(EVIDENCE, head_sha=None),
            dict(EVIDENCE, review_receipt_digest="d" * 63),
            dict(EVIDENCE, extra="value"),
        )
        before = self.store.event_count()
        for evidence in cases:
            with self.subTest(evidence=evidence):
                with self.assertRaises(ClosureDenied):
                    self.close(evidence=evidence)
                self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
                self.assertEqual(self.store.closure_events(), [])
                self.assertEqual(
                    self.store.operations_with_prefix("closure:wi-54:"), []
                )
        self.assertEqual(self.store.event_count(), before)

    def test_close_rejects_non_string_evidence_field_names(self) -> None:
        """Malformed field names deny instead of leaking a TypeError (#54 I2 55l).

        A list cannot be a mapping key, so the list input is exercised as a
        field value above; int, None and mixed-type names cover the set sorting
        and join that previously escaped as TypeError.
        """
        cases = (
            {**EVIDENCE, 1: "value"},
            {**EVIDENCE, None: "value"},
            {**EVIDENCE, 1: "value", "extra": "value"},
        )
        before = self.store.event_count()
        for evidence in cases:
            with self.subTest(evidence=evidence):
                with self.assertRaises(ClosureDenied):
                    self.close(evidence=evidence)
                self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
                self.assertEqual(self.store.closure_events(), [])
                self.assertEqual(
                    self.store.operations_with_prefix("closure:wi-54:"), []
                )
        self.assertEqual(self.store.event_count(), before)

    def test_structured_evidence_is_bound_into_operation_and_audit(self) -> None:
        event = self.close(evidence=REVIEW_EVIDENCE)
        key = self.last_close_key
        closed = [
            item
            for item in self.store.events()
            if item["kind"] == "work_item.closed"
        ]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["payload"]["evidence"], REVIEW_EVIDENCE)
        self.assertEqual(closed[0]["payload"]["closure_event_id"], event.id)
        operation = self.store.get_operation(key)
        self.assertEqual(
            operation.payload_hash,
            payload_digest(
                closure_operation_payload(
                    "wi-54", "agent-implementation", REVIEW_EVIDENCE
                )
            ),
        )

    def test_close_event_and_audit_event_record_the_local_operation(self) -> None:
        event = self.close()
        key = self.last_close_key
        self.assertEqual(len(self.store.closure_events()), 1)
        closed = [
            item
            for item in self.store.events()
            if item["kind"] == "work_item.closed"
        ]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["payload"]["operation_key"], key)
        self.assertEqual(closed[0]["payload"]["closure_event_id"], event.id)
        operation = self.store.get_operation(key)
        self.assertEqual(operation.kind, LOCAL_CLOSE_OPERATION_KIND)
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(
            json.loads(str(operation.result))["local_consumption"]["event_id"],
            event.id,
        )

    def test_close_audit_records_the_authorized_requester(self) -> None:
        self.close(requester=HUMAN)
        closed = [
            item
            for item in self.store.events()
            if item["kind"] == "work_item.closed"
        ]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["payload"]["requested_by"], "skyold")
        self.assertEqual(closed[0]["payload"]["requester_kind"], "human")
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")

    def test_human_requester_may_close(self) -> None:
        self.close(requester=HUMAN)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")

    def test_creator_identity_alone_cannot_close(self) -> None:
        creator = ClosureRequester("creator", "requirement-author")
        with self.assertRaises(ClosureDenied):
            self.close(requester=creator)
        self.assertEqual(len(self.store.closure_events()), 0)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")

    def test_unlisted_class_cannot_be_closed_automatically(self) -> None:
        self.transition("wi-bad", "CLAIMED", "IN_PROGRESS", "VALIDATING")
        with self.assertRaises(ClosureDenied):
            self.close("wi-bad")
        self.assertEqual(len(self.store.closure_events()), 0)

    def test_unknown_policy_is_rejected(self) -> None:
        with self.assertRaises(ClosureDenied):
            self.close(policy="whatever")
        self.assertEqual(len(self.store.closure_events()), 0)

    def test_closure_before_validation_is_rejected(self) -> None:
        self.store.transition_work_item("wi-bad", "CLAIMED")
        with self.assertRaises(ClosureDenied):
            self.close("wi-bad")
        self.assertEqual(len(self.store.closure_events()), 0)

    def test_work_item_policy_reports_authorization(self) -> None:
        facts = self.store.work_item_policy("wi-54")
        self.assertEqual(facts.issue_class, "agent-implementation")
        self.assertEqual(facts.closure_authority, "agent")
        self.assertEqual(facts.closure_policy, "agent-implementation")
        self.assertEqual(facts.state, "VALIDATING")


class LocalOperationSeparationTests(ClosureTestCase):
    """A local transaction must not claim a GitHub write it never performed."""

    def reopen(self, **overrides):
        arguments = {
            "reason": "regression-evidence",
            "evidence_digest": EVIDENCE_DIGEST,
            "requester": CONTROLLER,
        }
        if "operation_key" not in overrides:
            self._reopen_sequence += 1
            arguments["operation_key"] = f"reopen:wi-54:test-{self._reopen_sequence}"
        arguments.update(overrides)
        self.last_reopen_key = arguments["operation_key"]
        return reopen_work_item(self.store, "wi-54", **arguments)

    def test_local_close_never_records_a_github_operation(self) -> None:
        self.close()
        operations = self.store.operations_with_prefix("closure:wi-54:")
        self.assertEqual(
            [record.kind for record in operations], [LOCAL_CLOSE_OPERATION_KIND]
        )
        self.assertEqual(operations[0].status, "succeeded")

    def test_local_reopen_never_records_a_github_operation(self) -> None:
        self.close()
        self.reopen()
        operations = self.store.operations_with_prefix("reopen:wi-54:")
        self.assertEqual(
            [record.kind for record in operations], [LOCAL_REOPEN_OPERATION_KIND]
        )
        self.assertEqual(operations[0].status, "succeeded")
        self.assertEqual(self.store.work_item_state("wi-54"), "READY")

    def test_public_operation_api_cannot_create_local_kinds(self) -> None:
        before = self.store.event_count()
        for kind in (LOCAL_CLOSE_OPERATION_KIND, LOCAL_REOPEN_OPERATION_KIND):
            with self.assertRaises(OperationConflict):
                self.store.begin_operation(
                    "closure:wi-54:forged-local", kind=kind, payload={"a": 1}
                )
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.operations_with_prefix("closure:wi-54:"), [])
        self.assertEqual(self.store.operations_with_prefix("reopen:wi-54:"), [])

    def test_a_succeeded_external_github_close_is_consumed_once(self) -> None:
        key = "closure:wi-54:github-succeeded-1"
        begin_closure_operation(
            self.store,
            "wi-54",
            policy="agent-implementation",
            operation_key=key,
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        self.store.complete_operation(key)
        event = self.close(operation_key=key)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        operation = self.store.get_operation(key)
        self.assertEqual(operation.kind, CLOSURE_OPERATION_KIND)
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(
            json.loads(str(operation.result))["local_consumption"]["event_id"],
            event.id,
        )
        again = self.close(operation_key=key)
        self.assertEqual(again.id, event.id)
        self.assertEqual(len(self.store.closure_events()), 1)

    def test_a_consumed_external_close_keeps_the_remote_result(self) -> None:
        key = "closure:wi-54:github-remote-1"
        begin_closure_operation(
            self.store,
            "wi-54",
            policy="agent-implementation",
            operation_key=key,
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        remote = {
            "outcome": "succeeded",
            "github_issue_number": 54,
            "github_state": "closed",
            "github_query": "GET /repos/skyold/groundwork/issues/54",
        }
        self.store.complete_operation(key, result=remote)
        event = self.close(operation_key=key)
        result = json.loads(str(self.store.get_operation(key).result))
        self.assertEqual(result["outcome"], "succeeded")
        self.assertNotIn("closure_event_id", result)
        self.assertEqual(result["local_consumption"]["event_id"], event.id)
        self.assertEqual(result["work_item_id"], "wi-54")
        self.assertEqual(result["external_result"], remote)

    def test_consuming_an_external_receipt_with_another_digest_is_rejected(self) -> None:
        key = "closure:wi-54:github-digest-1"
        begin_closure_operation(
            self.store,
            "wi-54",
            policy="agent-implementation",
            operation_key=key,
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        self.store.complete_operation(key)
        before = self.store.event_count()
        with self.assertRaises(ClosureDenied):
            self.close(operation_key=key, evidence_digest="f" * 64)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
        self.assertEqual(self.store.closure_events(), [])
        self.assertEqual(self.store.get_operation(key).status, "succeeded")
        event = self.close(operation_key=key)
        self.assertEqual(event.evidence_digest, EVIDENCE_DIGEST)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")

    def test_local_close_requires_the_digest_to_match_the_receipt(self) -> None:
        before = self.store.event_count()
        with self.assertRaises(ClosureDenied):
            self.close(evidence_digest="f" * 64)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
        self.assertEqual(self.store.closure_events(), [])
        self.assertEqual(self.store.operations_with_prefix("closure:wi-54:"), [])

    def test_a_forged_closure_event_id_in_an_external_result_is_ignored(self) -> None:
        key = "closure:wi-54:github-forged-1"
        begin_closure_operation(
            self.store,
            "wi-54",
            policy="agent-implementation",
            operation_key=key,
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        self.store.complete_operation(
            key,
            result={
                "outcome": "succeeded",
                "github_state": "closed",
                "closure_event_id": 999_999,
            },
        )
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.close(operation_key="closure:wi-54:local-after-forged")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
        self.assertEqual(self.store.closure_events(), [])
        event = self.close(operation_key=key)
        result = json.loads(str(self.store.get_operation(key).result))
        self.assertNotIn("closure_event_id", result)
        self.assertEqual(result["local_consumption"]["event_id"], event.id)
        self.assertEqual(result["local_consumption"]["event_kind"], "closure_event")
        self.assertEqual(result["local_consumption"]["operation_key"], key)
        self.assertEqual(result["external_result"]["closure_event_id"], 999_999)
        self.assertEqual(len(self.store.closure_events()), 1)

    def test_a_forged_local_marker_from_another_work_item_is_ignored(self) -> None:
        self.store.add_work_item(
            "wi-other",
            graph_id="graph-54",
            title="wi-other",
            issue_class="agent-implementation",
            closure_policy="agent-implementation",
        )
        self.store.transition_work_item("wi-other", "READY")
        self.transition("wi-other", "CLAIMED", "IN_PROGRESS", "VALIDATING")
        other_event = close_preauthorized(
            self.store,
            "wi-other",
            policy="agent-implementation",
            evidence_digest=EVIDENCE_DIGEST,
            evidence=EVIDENCE,
            requester=CONTROLLER,
            operation_key="closure:wi-other:test-1",
        )
        key = "closure:wi-54:github-forged-local-1"
        begin_closure_operation(
            self.store,
            "wi-54",
            policy="agent-implementation",
            operation_key=key,
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        self.store.complete_operation(
            key,
            result={
                "outcome": "succeeded",
                "local_consumption": {
                    "version": 1,
                    "event_id": other_event.id,
                    "event_kind": "closure_event",
                    "operation_key": key,
                },
            },
        )
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.close(operation_key="closure:wi-54:local-after-forged-local")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
        self.assertEqual(len(self.store.closure_events()), 1)
        event = self.close(operation_key=key)
        self.assertEqual(event.work_item_id, "wi-54")
        self.assertNotEqual(event.id, other_event.id)
        self.assertEqual(len(self.store.closure_events()), 2)

    def test_an_external_github_close_still_must_be_written_first(self) -> None:
        key = "closure:wi-54:github-pending-1"
        begin_closure_operation(
            self.store,
            "wi-54",
            policy="agent-implementation",
            operation_key=key,
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.close(operation_key=key)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")


    def test_an_unconsumed_succeeded_external_close_blocks_a_new_key(self) -> None:
        key = "closure:wi-54:github-unconsumed-1"
        begin_closure_operation(
            self.store,
            "wi-54",
            policy="agent-implementation",
            operation_key=key,
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        self.store.complete_operation(key)
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.close(operation_key="closure:wi-54:new-after-external")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
        self.assertEqual(self.store.closure_events(), [])
        event = self.close(operation_key=key)
        self.assertEqual(event.work_item_id, "wi-54")
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(len(self.store.closure_events()), 1)

    def test_an_unconsumed_reconciled_external_close_blocks_a_new_key(self) -> None:
        key = "closure:wi-54:github-unconsumed-2"
        begin_closure_operation(
            self.store,
            "wi-54",
            policy="agent-implementation",
            operation_key=key,
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        record_closure_unknown(
            self.store, "wi-54", key, requester=CONTROLLER, evidence=EVIDENCE
        )
        reconcile_closure(
            self.store,
            "wi-54",
            key,
            outcome="succeeded",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.close(operation_key="closure:wi-54:new-after-reconciled")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
        self.assertEqual(self.store.closure_events(), [])
        self.close(operation_key=key)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")

    def test_replay_rejects_a_lifecycle_that_names_another_operation_key(self) -> None:
        first = self.close()
        key = self.last_close_key
        payload = {
            "closure_event_id": first.id,
            "policy": "agent-implementation",
            "operation_key": "closure:wi-54:forged-lifecycle",
            "requested_by": "dsh-controller",
            "requester_kind": "controller",
            "evidence": EVIDENCE,
        }
        self.store._conn.execute(
            "INSERT INTO events (at, kind, subject, payload_json)"
            " VALUES (?, ?, ?, ?)",
            (
                "2026-11-11T00:00:00+00:00",
                "work_item.closed",
                "work_item:wi-54",
                json.dumps(payload, sort_keys=True),
            ),
        )
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.close(operation_key=key)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")



class OperationReconciliationTests(ClosureTestCase):
    def begin(self, key: str = "closure:wi-54:close-1"):
        return begin_closure_operation(
            self.store,
            "wi-54",
            policy="agent-implementation",
            operation_key=key,
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )

    def test_pending_operation_cannot_close(self) -> None:
        self.begin()
        with self.assertRaises(OperationConflict):
            self.close(operation_key="closure:wi-54:close-1")
        self.assertEqual(len(self.store.closure_events()), 0)

    def test_unknown_operation_must_be_reconciled_first(self) -> None:
        self.begin()
        record_closure_unknown(
            self.store,
            "wi-54",
            "closure:wi-54:close-1",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        with self.assertRaises(OperationNotReconciled):
            self.close(operation_key="closure:wi-54:close-1")
        self.assertEqual(len(self.store.closure_events()), 0)
        reconcile_closure(
            self.store,
            "wi-54",
            "closure:wi-54:close-1",
            outcome="succeeded",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        self.close(operation_key="closure:wi-54:close-1")
        self.assertEqual(len(self.store.closure_events()), 1)
        self.assertEqual(
            self.store.get_operation("closure:wi-54:close-1").status, "succeeded"
        )

    def test_failed_reconciliation_cannot_close(self) -> None:
        self.begin(key="closure:wi-54:close-2")
        record_closure_unknown(
            self.store,
            "wi-54",
            "closure:wi-54:close-2",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        reconcile_closure(
            self.store,
            "wi-54",
            "closure:wi-54:close-2",
            outcome="failed",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        with self.assertRaises(ClosureDenied):
            self.close(operation_key="closure:wi-54:close-2")
        self.assertEqual(len(self.store.closure_events()), 0)

    def test_operation_key_must_be_namespaced_by_work_item(self) -> None:
        with self.assertRaises(ControlPlaneError):
            self.begin(key="some-other-key")

    def test_closure_operation_records_its_kind(self) -> None:
        self.begin(key="closure:wi-54:close-3")
        record = self.store.get_operation("closure:wi-54:close-3")
        self.assertEqual(record.kind, CLOSURE_OPERATION_KIND)

    def test_begin_retry_after_a_successful_close_returns_the_operation(self) -> None:
        key = "closure:wi-54:close-1"
        started = self.begin(key=key)
        self.store.complete_operation(key, result={"outcome": "succeeded"})
        closed = self.close(operation_key=key)
        recorded = self.store.get_operation(key)
        before = self.store.event_count()
        retried = self.begin(key=key)
        self.assertEqual(retried, recorded)
        self.assertEqual(retried.key, started.key)
        self.assertEqual(retried.status, "succeeded")
        self.assertEqual(
            json.loads(str(retried.result))["local_consumption"]["event_id"],
            closed.id,
        )
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(len(self.store.closure_events()), 1)

    def test_begin_after_a_close_with_a_new_key_is_still_denied(self) -> None:
        key = "closure:wi-54:close-1"
        self.begin(key=key)
        self.store.complete_operation(key)
        self.close(operation_key=key)
        before = self.store.event_count()
        with self.assertRaises(ClosureDenied):
            self.begin(key="closure:wi-54:close-2")
        self.assertEqual(self.store.event_count(), before)
        with self.assertRaises(UnknownRecord):
            self.store.get_operation("closure:wi-54:close-2")

    def test_begin_retry_with_different_evidence_still_conflicts(self) -> None:
        key = "closure:wi-54:close-1"
        self.begin(key=key)
        self.store.complete_operation(key)
        self.close(operation_key=key)
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            begin_closure_operation(
                self.store,
                "wi-54",
                policy="agent-implementation",
                operation_key=key,
                requester=CONTROLLER,
                evidence=REVIEW_EVIDENCE,
            )
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")

    def test_begin_retry_after_a_reopen_conflicts(self) -> None:
        key = "closure:wi-54:close-1"
        self.begin(key=key)
        self.store.complete_operation(key)
        self.close(operation_key=key)
        reopen_work_item(
            self.store,
            "wi-54",
            reason="regression-evidence",
            evidence_digest=EVIDENCE_DIGEST,
            requester=CONTROLLER,
            operation_key="reopen:wi-54:test-1",
        )
        self.assertEqual(self.store.work_item_state("wi-54"), "READY")
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.begin(key=key)
        self.assertEqual(self.store.event_count(), before)

    def test_omitted_key_cannot_bypass_an_unknown_operation(self) -> None:
        self.begin(key="closure:wi-54:close-4")
        record_closure_unknown(
            self.store,
            "wi-54",
            "closure:wi-54:close-4",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        with self.assertRaises(ClosureDenied):
            self.close(operation_key=None)
        self.assertEqual(len(self.store.closure_events()), 0)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")

    def test_omitted_key_cannot_bypass_a_failed_reconciliation(self) -> None:
        self.begin(key="closure:wi-54:close-5")
        record_closure_unknown(
            self.store,
            "wi-54",
            "closure:wi-54:close-5",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        reconcile_closure(
            self.store,
            "wi-54",
            "closure:wi-54:close-5",
            outcome="failed",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        with self.assertRaises(ClosureDenied):
            self.close(operation_key=None)
        self.assertEqual(len(self.store.closure_events()), 0)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")

    def test_failed_history_does_not_block_a_new_succeeded_operation(self) -> None:
        self.begin(key="closure:wi-54:failed-1")
        record_closure_unknown(
            self.store,
            "wi-54",
            "closure:wi-54:failed-1",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        reconcile_closure(
            self.store,
            "wi-54",
            "closure:wi-54:failed-1",
            outcome="failed",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        with self.assertRaises(ClosureDenied):
            self.close(operation_key="closure:wi-54:failed-1")
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
        self.assertEqual(self.store.closure_events(), [])
        self.begin(key="closure:wi-54:good-1")
        record_closure_unknown(
            self.store,
            "wi-54",
            "closure:wi-54:good-1",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        reconcile_closure(
            self.store,
            "wi-54",
            "closure:wi-54:good-1",
            outcome="succeeded",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        event = self.close(operation_key="closure:wi-54:good-1")
        self.assertEqual(event.work_item_id, "wi-54")
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(len(self.store.closure_events()), 1)

    def test_a_failed_attempt_with_stale_evidence_does_not_block(self) -> None:
        stale = dict(EVIDENCE, head_sha="b" * 40, receipt_digest="1" * 64)
        key = "closure:wi-54:failed-stale-1"
        begin_closure_operation(
            self.store,
            "wi-54",
            policy="agent-implementation",
            operation_key=key,
            requester=CONTROLLER,
            evidence=stale,
        )
        record_closure_unknown(
            self.store, "wi-54", key, requester=CONTROLLER, evidence=stale
        )
        reconcile_closure(
            self.store,
            "wi-54",
            key,
            outcome="failed",
            requester=CONTROLLER,
            evidence=stale,
        )
        # A failed attempt is terminal history; its older payload digest must
        # not block the close that carries the current evidence.
        event = self.close()
        self.assertEqual(event.work_item_id, "wi-54")
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(len(self.store.closure_events()), 1)

    def test_explicit_key_cannot_bypass_another_unknown_operation(self) -> None:
        self.begin(key="closure:wi-54:close-6")
        self.begin(key="closure:wi-54:close-7")
        record_closure_unknown(
            self.store,
            "wi-54",
            "closure:wi-54:close-6",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        record_closure_unknown(
            self.store,
            "wi-54",
            "closure:wi-54:close-7",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        reconcile_closure(
            self.store,
            "wi-54",
            "closure:wi-54:close-7",
            outcome="succeeded",
            requester=CONTROLLER,
            evidence=EVIDENCE,
        )
        with self.assertRaises(OperationNotReconciled):
            self.close(operation_key="closure:wi-54:close-7")
        self.assertEqual(len(self.store.closure_events()), 0)

    def test_reconciliation_rejects_a_foreign_operation_kind(self) -> None:
        self.store.begin_operation(
            "closure:wi-54:not-a-closure", kind="other-operation", payload={"a": 1}
        )
        with self.assertRaises(OperationConflict):
            record_closure_unknown(
                self.store,
                "wi-54",
                "closure:wi-54:not-a-closure",
                requester=CONTROLLER,
                evidence=EVIDENCE,
            )

    def test_operation_key_cannot_embed_another_work_item(self) -> None:
        with self.assertRaises(ControlPlaneError):
            self.close(operation_key="closure:wi-54:xclosure:wi-bad:y")
        with self.assertRaises(ControlPlaneError):
            self.begin(key="closure:wi-54:yclosure:wi-bad:z")
        self.assertEqual(len(self.store.closure_events()), 0)

    def test_reconciliation_rejects_a_payload_for_another_work_item(self) -> None:
        self.store.begin_operation(
            "closure:wi-54:forged",
            kind=CLOSURE_OPERATION_KIND,
            payload={"work_item_id": "wi-bad", "policy": "agent-implementation"},
        )
        with self.assertRaises(OperationConflict):
            record_closure_unknown(
                self.store,
                "wi-54",
                "closure:wi-54:forged",
                requester=CONTROLLER,
                evidence=EVIDENCE,
            )
        self.assertEqual(
            self.store.get_operation("closure:wi-54:forged").status, "pending"
        )

    def test_forged_payload_cannot_be_reconciled_into_a_closure(self) -> None:
        self.store.begin_operation(
            "closure:wi-54:forged-2",
            kind=CLOSURE_OPERATION_KIND,
            payload={"work_item_id": "wi-54", "policy": "unreviewed-automerge"},
        )
        self.store.mark_operation_unknown(
            "closure:wi-54:forged-2", kind=CLOSURE_OPERATION_KIND
        )
        self.store.reconcile_operation(
            "closure:wi-54:forged-2", outcome="succeeded", kind=CLOSURE_OPERATION_KIND
        )
        with self.assertRaises(OperationConflict):
            self.close(operation_key="closure:wi-54:forged-2")
        with self.assertRaises(OperationConflict):
            self.close()
        self.assertEqual(len(self.store.closure_events()), 0)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")


class LowLevelStoreTests(ClosureTestCase):
    def test_the_store_has_no_unchecked_public_close_entry(self) -> None:
        self.assertFalse(hasattr(self.store, "close_work_item"))

    def test_internal_store_entry_still_enforces_authority_and_class(self) -> None:
        self.transition("wi-bad", "CLAIMED", "IN_PROGRESS", "VALIDATING")
        with self.assertRaises(ClosureDenied):
            self.store._close_preauthorized_work_item(
                "wi-bad",
                disposition="completed",
                policy="agent-implementation",
                evidence_digest=EVIDENCE_DIGEST,
                evidence=EVIDENCE,
                requester=CONTROLLER,
                operation_key="closure:wi-bad:low-1",
            )
        with self.assertRaises(ClosureDenied):
            self.store._close_preauthorized_work_item(
                "wi-54",
                disposition="completed",
                policy="agent-implementation",
                evidence_digest=EVIDENCE_DIGEST,
                evidence=EVIDENCE,
                requester=ClosureRequester("creator", "requirement-author"),
                operation_key="closure:wi-54:low-2",
            )
        self.assertEqual(self.store.work_item_state("wi-bad"), "VALIDATING")
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
        self.assertEqual(len(self.store.closure_events()), 0)


class ReopenTests(ClosureTestCase):
    def close_item(self) -> None:
        self.close()

    def reopen(self, **overrides):
        arguments = {
            "reason": "regression-evidence",
            "evidence_digest": EVIDENCE_DIGEST,
            "requester": CONTROLLER,
        }
        if "operation_key" not in overrides:
            self._reopen_sequence += 1
            arguments["operation_key"] = f"reopen:wi-54:test-{self._reopen_sequence}"
        arguments.update(overrides)
        return reopen_work_item(self.store, "wi-54", **arguments)

    def test_reopen_returns_to_ready_and_keeps_history(self) -> None:
        self.close_item()
        self.assertEqual(self.reopen(), "READY")
        self.assertEqual(self.store.work_item_state("wi-54"), "READY")
        events = self.store.closure_events()
        self.assertEqual(len(events), 1)
        reopened = [
            event
            for event in self.store.events()
            if event["kind"] == "work_item.reopened"
        ]
        self.assertEqual(len(reopened), 1)
        self.assertEqual(reopened[0]["payload"]["closure_event_id"], events[0].id)
        self.assertEqual(reopened[0]["payload"]["reason"], "regression-evidence")

    def test_parent_candidate_rejection_is_a_reopen_policy(self) -> None:
        self.assertEqual(REOPEN_POLICIES, ("parent-candidate-rejected", "regression-evidence"))
        self.close_item()
        self.reopen(reason="parent-candidate-rejected")
        self.assertEqual(self.store.work_item_state("wi-54"), "READY")

    def test_reopen_requires_a_closed_item(self) -> None:
        with self.assertRaises(ControlPlaneError):
            self.reopen()
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")

    def test_unknown_reopen_reason_is_rejected(self) -> None:
        self.close_item()
        with self.assertRaises(ClosureDenied):
            self.reopen(reason="because")
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")

    def test_reopen_requires_evidence(self) -> None:
        self.close_item()
        with self.assertRaises(ClosureDenied):
            self.reopen(evidence_digest="  ")
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")

    def test_creator_cannot_reopen(self) -> None:
        self.close_item()
        with self.assertRaises(ClosureDenied):
            self.reopen(requester=ClosureRequester("creator", "author"))
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")

    def test_reopen_without_an_operation_key_writes_nothing(self) -> None:
        self.close_item()
        before = self.store.event_count()
        with self.assertRaises(ClosureDenied):
            self.reopen(operation_key=None)
        with self.assertRaises(ClosureDenied):
            self.reopen(operation_key="   ")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(self.store.operations_with_prefix("reopen:wi-54:"), [])

    def test_same_reopen_key_retry_appends_nothing(self) -> None:
        key = "reopen:wi-54:retry-1"
        self.close_item()
        self.assertEqual(self.reopen(operation_key=key), "READY")
        reopened = [
            event
            for event in self.store.events()
            if event["kind"] == "work_item.reopened"
        ]
        self.assertEqual(len(reopened), 1)
        before = self.store.event_count()
        self.assertEqual(self.reopen(operation_key=key), "READY")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(
            len(
                [
                    event
                    for event in self.store.events()
                    if event["kind"] == "work_item.reopened"
                ]
            ),
            1,
        )
        self.assertEqual(reopened[0]["payload"]["operation_key"], key)
        self.assertEqual(reopened[0]["payload"]["requested_by"], "dsh-controller")
        self.assertEqual(reopened[0]["payload"]["requester_kind"], "controller")

    def test_replaying_a_close_key_after_a_reopen_conflicts(self) -> None:
        key = "closure:wi-54:stale-close-1"
        self.close(operation_key=key)
        self.reopen()
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.close(operation_key=key)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "READY")
        self.assertEqual(len(self.store.closure_events()), 1)

    def test_replaying_a_reopen_key_after_a_reclose_conflicts(self) -> None:
        key = "reopen:wi-54:stale-1"
        self.close_item()
        self.assertEqual(self.reopen(operation_key=key), "READY")
        claim = self.claim()
        self.transition("wi-54", "IN_PROGRESS", "VALIDATING")
        self.close(claim_id=claim.id)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.reopen(operation_key=key)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")

    def test_replaying_a_reopen_key_after_a_later_transition_conflicts(self) -> None:
        key = "reopen:wi-54:stale-2"
        self.close_item()
        self.assertEqual(self.reopen(operation_key=key), "READY")
        self.claim()
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.reopen(operation_key=key)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLAIMED")

    def test_replaying_a_reopen_key_after_a_ready_round_trip_conflicts(self) -> None:
        key = "reopen:wi-54:stale-round-trip"
        self.close_item()
        self.assertEqual(self.reopen(operation_key=key), "READY")
        self.transition("wi-54", "PLANNED", "READY")
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.reopen(operation_key=key)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "READY")

    def test_a_consumed_external_reopen_keeps_the_remote_result(self) -> None:
        self.close_item()
        key = "reopen:wi-54:github-remote-1"
        self.store.begin_operation(
            key,
            kind=REOPEN_OPERATION_KIND,
            payload={
                "work_item_id": "wi-54",
                "reason": "regression-evidence",
                "evidence_digest": EVIDENCE_DIGEST,
            },
        )
        remote = {
            "outcome": "succeeded",
            "github_issue_number": 54,
            "github_state": "open",
            "github_query": "GET /repos/skyold/groundwork/issues/54",
        }
        self.store.complete_operation(key, result=remote)
        self.assertEqual(self.reopen(operation_key=key), "READY")
        operation = self.store.get_operation(key)
        self.assertEqual(operation.kind, REOPEN_OPERATION_KIND)
        self.assertEqual(operation.status, "succeeded")
        result = json.loads(str(operation.result))
        reopened = [
            event
            for event in self.store.events()
            if event["kind"] == "work_item.reopened"
        ]
        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(
            result["local_consumption"]["event_id"], reopened[0]["id"]
        )
        self.assertEqual(result["work_item_id"], "wi-54")
        self.assertEqual(result["reason"], "regression-evidence")
        self.assertEqual(result["external_result"], remote)
        before = self.store.event_count()
        self.assertEqual(self.reopen(operation_key=key), "READY")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(
            json.loads(str(self.store.get_operation(key).result))["external_result"],
            remote,
        )

    def test_a_forged_reopen_event_id_in_an_external_result_is_ignored(self) -> None:
        self.close_item()
        key = "reopen:wi-54:github-forged-1"
        self.store.begin_operation(
            key,
            kind=REOPEN_OPERATION_KIND,
            payload={
                "work_item_id": "wi-54",
                "reason": "regression-evidence",
                "evidence_digest": EVIDENCE_DIGEST,
            },
        )
        self.store.complete_operation(
            key,
            result={
                "outcome": "succeeded",
                "github_state": "open",
                "reopen_event_id": 999_999,
            },
        )
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.reopen(operation_key="reopen:wi-54:local-after-forged")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(
            [
                event
                for event in self.store.events()
                if event["kind"] == "work_item.reopened"
            ],
            [],
        )
        self.assertEqual(self.reopen(operation_key=key), "READY")
        result = json.loads(str(self.store.get_operation(key).result))
        self.assertNotIn("reopen_event_id", result)
        self.assertEqual(result["local_consumption"]["event_kind"], "reopen_event")
        self.assertEqual(result["local_consumption"]["operation_key"], key)
        self.assertEqual(result["external_result"]["reopen_event_id"], 999_999)

    def test_same_reopen_key_with_different_reason_conflicts(self) -> None:
        key = "reopen:wi-54:conflict-1"
        self.close_item()
        self.reopen(operation_key=key)
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.reopen(operation_key=key, reason="parent-candidate-rejected")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "READY")

    def test_same_reopen_key_with_different_evidence_conflicts(self) -> None:
        key = "reopen:wi-54:conflict-2"
        self.close_item()
        self.reopen(operation_key=key)
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.reopen(operation_key=key, evidence_digest="f" * 64)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "READY")

    def test_a_reclose_after_reopen_accepts_new_evidence(self) -> None:
        first = self.close()
        self.assertEqual(self.reopen(), "READY")
        claim = self.claim()
        self.transition("wi-54", "IN_PROGRESS", "VALIDATING")
        fresh = dict(EVIDENCE, head_sha="b" * 40, receipt_digest="1" * 64)
        second = self.close(
            evidence=fresh,
            evidence_digest="1" * 64,
            claim_id=claim.id,
        )
        # The earlier consumed close carries older evidence; it is history and
        # must not veto a re-close that names the new head and receipt.
        self.assertNotEqual(second.id, first.id)
        self.assertEqual(second.evidence_digest, "1" * 64)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(len(self.store.closure_events()), 2)

    def test_an_unknown_external_reopen_blocks_a_local_new_key(self) -> None:
        self.close_item()
        key = "reopen:wi-54:github-unknown-1"
        self.store.begin_operation(
            key,
            kind=REOPEN_OPERATION_KIND,
            payload={
                "work_item_id": "wi-54",
                "reason": "regression-evidence",
                "evidence_digest": EVIDENCE_DIGEST,
            },
        )
        self.store.mark_operation_unknown(key, kind=REOPEN_OPERATION_KIND)
        before = self.store.event_count()
        with self.assertRaises(OperationNotReconciled):
            self.reopen(operation_key="reopen:wi-54:local-blocked-1")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(self.store.operations_with_prefix("reopen:wi-54:local"), [])

    def test_an_unconsumed_external_reopen_blocks_a_local_new_key(self) -> None:
        self.close_item()
        key = "reopen:wi-54:github-succeeded-1"
        self.store.begin_operation(
            key,
            kind=REOPEN_OPERATION_KIND,
            payload={
                "work_item_id": "wi-54",
                "reason": "regression-evidence",
                "evidence_digest": EVIDENCE_DIGEST,
            },
        )
        self.store.complete_operation(key)
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.reopen(operation_key="reopen:wi-54:local-blocked-2")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(self.reopen(operation_key=key), "READY")
        self.assertEqual(self.store.work_item_state("wi-54"), "READY")

    def test_reopen_payload_binds_the_evidence_digest(self) -> None:
        self.close_item()
        key = "reopen:wi-54:github-evidence-1"
        self.store.begin_operation(
            key,
            kind=REOPEN_OPERATION_KIND,
            payload={
                "work_item_id": "wi-54",
                "reason": "regression-evidence",
                "evidence_digest": EVIDENCE_DIGEST,
            },
        )
        self.store.complete_operation(key)
        before = self.store.event_count()
        with self.assertRaises(OperationConflict):
            self.reopen(operation_key=key, evidence_digest="f" * 64)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(self.reopen(operation_key=key), "READY")

    def test_a_new_reopen_key_after_a_consumed_reopen_succeeds(self) -> None:
        self.close_item()
        first_key = "reopen:wi-54:cycle-1"
        self.assertEqual(self.reopen(operation_key=first_key), "READY")
        claim = self.claim()
        self.transition("wi-54", "IN_PROGRESS", "VALIDATING")
        self.close(claim_id=claim.id)
        self.assertEqual(self.reopen(operation_key="reopen:wi-54:cycle-2"), "READY")
        self.assertEqual(self.store.work_item_state("wi-54"), "READY")

    def test_double_reopen_is_rejected(self) -> None:
        self.close_item()
        self.reopen()
        with self.assertRaises(InvalidWorkItemTransition):
            self.reopen()
        self.assertEqual(len(self.store.closure_events()), 1)

    def test_a_low_level_reopen_needs_a_policy_and_a_requester(self) -> None:
        self.close_item()
        self.assertFalse(hasattr(self.store, "reopen_closed_work_item"))
        before = self.store.event_count()
        with self.assertRaises(ClosureDenied):
            self.store._reopen_closed_work_item(
                "wi-54",
                reason="an arbitrary excuse",
                evidence_digest=EVIDENCE_DIGEST,
                requester=CONTROLLER,
                operation_key="reopen:wi-54:low-1",
            )
        with self.assertRaises(ClosureDenied):
            self.store._reopen_closed_work_item(
                "wi-54",
                reason="regression-evidence",
                evidence_digest=EVIDENCE_DIGEST,
                requester=ClosureRequester("creator", "author"),
                operation_key="reopen:wi-54:low-2",
            )
        with self.assertRaises(ControlPlaneError):
            self.store._reopen_closed_work_item(
                "wi-54",
                reason="regression-evidence",
                evidence_digest=EVIDENCE_DIGEST,
                requester="dsh-controller",
                operation_key="reopen:wi-54:low-3",
            )
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(self.store.operations_with_prefix("reopen:wi-54:"), [])
        self.assertEqual(
            [
                event
                for event in self.store.events()
                if event["kind"] == "work_item.reopened"
            ],
            [],
        )

    def claim(self):
        return self.store.claim(
            "wi-54",
            run_id="run-54",
            base_sha="a" * 40,
            branch="codex/54-closure-policy",
            worktree=str(self.checkout),
            lease_seconds=600,
        )

    def test_claim_work_close_release_reopen_lifecycle(self) -> None:
        self.close_item()
        self.reopen()
        claim = self.claim()
        self.transition("wi-54", "IN_PROGRESS", "VALIDATING")
        self.close(claim_id=claim.id)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertIsNone(self.store.active_claim("wi-54"))
        released = [
            event
            for event in self.store.events()
            if event["kind"] == "claim.released"
        ]
        self.assertEqual(len(released), 1)
        self.assertEqual(released[0]["payload"]["reason"], "work-item-closed")
        again = self.store.release_claim(
            claim.id, run_id="run-54", reason="controller-retry"
        )
        self.assertEqual(again.state, "released")
        self.assertEqual(
            len(
                [
                    event
                    for event in self.store.events()
                    if event["kind"] == "claim.released"
                ]
            ),
            1,
        )
        self.reopen()
        self.assertEqual(self.store.work_item_state("wi-54"), "READY")

    def test_close_refuses_a_held_active_claim_without_claim_id(self) -> None:
        self.close_item()
        self.reopen()
        claim = self.claim()
        self.transition("wi-54", "IN_PROGRESS", "VALIDATING")
        with self.assertRaises(ClaimConflict):
            self.close()
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
        self.assertIsNotNone(self.store.active_claim("wi-54"))
        self.assertEqual(len(self.store.closure_events()), 1)
        with self.assertRaises(ClaimConflict):
            self.store.release_claim(claim.id, run_id="run-other", reason="wrong-run")

    def test_close_rejects_an_expired_but_still_active_claim(self) -> None:
        self.close_item()
        self.reopen()
        claim = self.claim()
        self.transition("wi-54", "IN_PROGRESS", "VALIDATING")
        self.store._conn.execute(
            "UPDATE claims SET lease_expires_at = '2000-01-01T00:00:00.000000+00:00'"
            " WHERE id = ?",
            (claim.id,),
        )
        before = self.store.event_count()
        with self.assertRaises(ClaimConflict):
            self.close(claim_id=claim.id)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "VALIDATING")
        self.assertEqual(self.store.get_claim(claim.id).state, "active")
        self.assertEqual(len(self.store.closure_events()), 1)

    def test_close_accepts_an_unexpired_active_claim(self) -> None:
        self.close_item()
        self.reopen()
        claim = self.claim()
        self.transition("wi-54", "IN_PROGRESS", "VALIDATING")
        event = self.close(claim_id=claim.id)
        self.assertEqual(event.work_item_id, "wi-54")
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(self.store.get_claim(claim.id).state, "released")

    def test_a_held_active_claim_still_blocks_reopening(self) -> None:
        self.close_item()
        self.reopen()
        self.claim()
        self.store._conn.execute(
            "UPDATE work_items SET state = 'CLOSED' WHERE id = 'wi-54'"
        )
        with self.assertRaises(InvalidWorkItemTransition):
            self.reopen()
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")

    def test_generic_transition_cannot_enter_closed(self) -> None:
        self.store.transition_work_item("wi-54", "RESOLVED")
        before = self.store.event_count()
        with self.assertRaises(InvalidWorkItemTransition):
            self.store.transition_work_item("wi-54", "CLOSED")
        self.assertEqual(self.store.work_item_state("wi-54"), "RESOLVED")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.closure_events(), [])

    def test_closed_item_without_closure_event_cannot_reopen(self) -> None:
        self.store._conn.execute(
            "UPDATE work_items SET state = 'CLOSED' WHERE id = 'wi-54'"
        )
        before = self.store.event_count()
        with self.assertRaises(ClosureDenied):
            self.reopen()
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(self.store.operations_with_prefix("reopen:wi-54:"), [])

    def test_reopen_rejects_a_lifecycle_that_is_not_a_controlled_close(self) -> None:
        self.close_item()
        self.reopen()
        self.store._conn.execute(
            "UPDATE work_items SET state = 'CLOSED' WHERE id = 'wi-54'"
        )
        before = self.store.event_count()
        with self.assertRaises(ClosureDenied):
            self.reopen()
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")

    def test_reopen_rejects_a_newer_closure_event_without_its_lifecycle(self) -> None:
        self.close_item()
        event = self.store.closure_events()[0]
        self.store._conn.execute(
            "INSERT INTO closure_events (work_item_id, disposition,"
            " closure_authority, policy, evidence_digest, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                "wi-54",
                "completed",
                "agent",
                "agent-implementation",
                EVIDENCE_DIGEST,
                event.created_at,
            ),
        )
        self.assertEqual(len(self.store.closure_events()), 2)
        before = self.store.event_count()
        with self.assertRaises(ClosureDenied):
            self.reopen()
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")


class NamespaceIsolationTests(ClosureTestCase):
    def test_colon_work_item_namespace_does_not_block_a_sibling(self) -> None:
        self.store.add_work_item(
            "wi-54:sub",
            graph_id="graph-54",
            title="colon item",
            issue_class="agent-implementation",
            closure_policy="agent-implementation",
        )
        self.store.transition_work_item("wi-54:sub", "READY")
        self.transition("wi-54:sub", "CLAIMED", "IN_PROGRESS", "VALIDATING")
        for item_id, key in (
            ("wi-54", "closure:wi-54:colon-parent"),
            ("wi-54:sub", "closure:wi-54:sub:colon-child"),
        ):
            begin_closure_operation(
                self.store,
                item_id,
                policy="agent-implementation",
                operation_key=key,
                requester=CONTROLLER,
                evidence=EVIDENCE,
            )
            record_closure_unknown(
                self.store, item_id, key, requester=CONTROLLER,
                evidence=EVIDENCE,
            )
            reconcile_closure(
                self.store,
                item_id,
                key,
                outcome="succeeded",
                requester=CONTROLLER,
                evidence=EVIDENCE,
            )
        parent_event = self.close(
            "wi-54", operation_key="closure:wi-54:colon-parent"
        )
        child_event = self.close(
            "wi-54:sub", operation_key="closure:wi-54:sub:colon-child"
        )
        self.assertEqual(parent_event.work_item_id, "wi-54")
        self.assertEqual(child_event.work_item_id, "wi-54:sub")
        self.assertEqual(self.store.work_item_state("wi-54"), "CLOSED")
        self.assertEqual(self.store.work_item_state("wi-54:sub"), "CLOSED")
        self.assertEqual(len(self.store.closure_events()), 2)


if __name__ == "__main__":
    unittest.main()
