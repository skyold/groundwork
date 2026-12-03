#!/usr/bin/env python3
"""Behavioural tests for the E1 control-plane state store (Issue #28).

The tests only use the standard library and a temporary directory outside any
checkout. They assert the acceptance oracles in Issue #28: schema migration,
single instance, immutable envelopes, unique claims, leases, atomic budgets,
closure policy, operation keys, append-only audit, and the no-network boundary.
"""

from __future__ import annotations

import ast
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from tests.policy_support import write_policy_fixture

from groundwork.control_plane import (
    CLOSABLE_STATES,
    MIGRATIONS,
    SCHEMA_VERSION,
    BudgetExhausted,
    BudgetLimitMismatch,
    ClaimConflict,
    ClaimExpired,
    ClaimNotFound,
    ClosureDenied,
    ClosureRequester,
    ControlPlaneError,
    ControlStore,
    ControllerInstance,
    ControllerInstanceLocked,
    DuplicateRecord,
    EnvelopeCapacityExceeded,
    EnvelopeNotFrozen,
    ImmutableEnvelope,
    InvalidWorkItemTransition,
    LeaseNotExpired,
    OperationConflict,
    OperationNotReconciled,
    SchemaMigrationError,
    UnknownRecord,
    UnsafeDatabasePath,
    UnsupportedSchemaVersion,
    close_preauthorized,
    resolve_database_path,
)

PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "src" / "groundwork" / "control_plane"
BASE_SHA = "b" * 40
EVIDENCE_DIGEST = "e" * 64
CONTRACT_DIGEST = "c" * 64
EVIDENCE = {
    "head_sha": BASE_SHA,
    "parent_pr": 28,
    "oracle_id": "issue-28:r2-receipt",
    "receipt_digest": EVIDENCE_DIGEST,
}


class StoreTestCase(unittest.TestCase):
    """Shared fixture: a migrated store in a directory outside the checkout."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="control-plane-")
        self.addCleanup(self._temporary.cleanup)
        root = Path(self._temporary.name)
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        (self.checkout / "src").mkdir()
        self.state_directory = root / "state"
        self.state_directory.mkdir()
        self.policy_directory = root / "policy"
        self.policy_directory.mkdir()
        write_policy_fixture(self.policy_directory)
        self.database_path = self.state_directory / "control.db"
        self.store = self.open_store()
        self.addCleanup(self.store.close)
        self.store.migrate()

    def open_store(self, **kwargs: object) -> ControlStore:
        return ControlStore(
            self.database_path,
            checkout_root=self.checkout,
            policy_root=self.policy_directory,
            **kwargs,  # type: ignore[arg-type]
        )

    def seed(
        self,
        *,
        max_work_items: int = 8,
        closure_authority: str = "human",
        closure_policy: str | None = None,
        envelope_authority: str | None = None,
        envelope_policies: tuple[str, ...] = (),
    ) -> None:
        if envelope_authority is None:
            envelope_authority = closure_authority
        if envelope_authority == "agent" and not envelope_policies:
            envelope_policies = ("agent-implementation",)
        self.store.record_requirement(
            "req-28", title="E1 control store", contract_digest=CONTRACT_DIGEST
        )
        self.store.register_envelope(
            "env-28",
            requirement_id="req-28",
            risk_ceiling="R2",
            max_work_items=max_work_items,
            allowed_issue_classes=("agent-implementation",),
            closure_authority=envelope_authority,
            closure_policies=envelope_policies,
            budget={"rounds": 2, "findings": 3},
        )
        self.store.freeze_envelope("env-28")
        self.store.create_work_graph("graph-28", requirement_id="req-28", envelope_id="env-28")
        self.add_item(
            "wi-1",
            graph_id="graph-28",
            title="control store",
            issue_class="agent-implementation",
            closure_authority=closure_authority,
            closure_policy=closure_policy,
        )
        self.store.transition_work_item("wi-1", "READY")

    def add_item(
        self,
        item_id: str,
        *,
        graph_id: str = "graph-28",
        title: str = "work item",
        issue_class: str = "agent-implementation",
        closure_authority: str | None = None,
        closure_policy: str | None = None,
    ) -> None:
        self.store.add_work_item(
            item_id,
            graph_id=graph_id,
            title=title,
            issue_class=issue_class,
            closure_authority=closure_authority,
            closure_policy=closure_policy,
        )

    def claim(
        self,
        store: ControlStore | None = None,
        *,
        run_id: str = "run-1",
        item_id: str = "wi-1",
        lease_seconds: int = 60,
    ):
        target = store or self.store
        return target.claim(
            item_id,
            run_id=run_id,
            base_sha=BASE_SHA,
            branch=f"codex/28-{run_id}",
            worktree=str(self.checkout),
            lease_seconds=lease_seconds,
        )

    def force_expiry(self, claim_id: str) -> None:
        with sqlite3.connect(str(self.database_path)) as connection:
            connection.execute(
                "UPDATE claims SET lease_expires_at = '2000-01-01T00:00:00.000000+00:00'"
                " WHERE id = ?",
                (claim_id,),
            )

    def raw(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.database_path))
        self.addCleanup(connection.close)
        return connection


class MigrationTests(StoreTestCase):
    def test_migrates_empty_database_to_v1_and_is_idempotent(self) -> None:
        fresh = self.state_directory / "fresh.db"
        store = ControlStore(fresh, checkout_root=self.checkout)
        self.addCleanup(store.close)
        self.assertEqual(store.schema_version(), 0)
        self.assertEqual(store.migrate(), SCHEMA_VERSION)
        self.assertEqual(store.migrate(), SCHEMA_VERSION)
        self.assertEqual(store.schema_version(), SCHEMA_VERSION)
        with sqlite3.connect(str(fresh)) as connection:
            rows = connection.execute("SELECT version FROM schema_migrations").fetchall()
        self.assertEqual([row[0] for row in rows], [version for version, _ in MIGRATIONS])

    def test_schema_has_no_operation_key_column(self) -> None:
        # Merge resolution: the later run-record PR moved the schema to v2 and
        # the D-100 gate added v3; the closure-policy branch's point (no
        # operation_key column, operation keys correlated through
        # operations.result_json) still holds on the current schema.
        self.assertEqual(SCHEMA_VERSION, 3)
        self.assertEqual([version for version, _ in MIGRATIONS], [1, 2, 3])
        self.assertEqual(self.store.schema_version(), SCHEMA_VERSION)
        columns = {
            row[1] for row in self.raw().execute("PRAGMA table_info(closure_events)")
        }
        self.assertNotIn("operation_key", columns)

    def test_an_existing_v1_database_upgrades_to_current_schema(self) -> None:
        # Merge resolution: a legacy v1 database upgrades in place to the
        # current schema; the closure tables stay usable without a new
        # migration for closure policy.
        legacy = self.state_directory / "legacy.db"
        first = ControlStore(
            legacy, checkout_root=self.checkout, migrations=MIGRATIONS[:1]
        )
        try:
            self.assertEqual(first.migrate(), 1)
        finally:
            first.close()
        reopened = ControlStore(legacy, checkout_root=self.checkout)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.migrate(), SCHEMA_VERSION)
        self.assertEqual(reopened.schema_version(), SCHEMA_VERSION)
        self.assertEqual(len(reopened.closure_events()), 0)

    def test_rejects_database_newer_than_code(self) -> None:
        newer = self.state_directory / "newer.db"
        upgraded = ControlStore(
            newer,
            checkout_root=self.checkout,
            migrations=(
                (1, MIGRATIONS[0][1]),
                (2, ("CREATE TABLE later (id INTEGER PRIMARY KEY)",)),
                (3, ("CREATE TABLE later_three (id INTEGER PRIMARY KEY)",)),
                (4, ("CREATE TABLE later_four (id INTEGER PRIMARY KEY)",)),
            ),
        )
        self.addCleanup(upgraded.close)
        self.assertEqual(upgraded.migrate(), 4)
        downgraded = ClocklessStore(newer, checkout_root=self.checkout)
        self.addCleanup(downgraded.close)
        with self.assertRaises(UnsupportedSchemaVersion) as raised:
            downgraded.migrate()
        self.assertIn("newer than code schema", str(raised.exception))
        self.assertEqual(downgraded.schema_version(), 4)

    def test_failed_migration_rolls_back_every_statement(self) -> None:
        broken = self.state_directory / "broken.db"
        store = BrokenStore(broken, checkout_root=self.checkout)
        self.addCleanup(store.close)
        with self.assertRaises(SchemaMigrationError) as raised:
            store.migrate()
        self.assertIn("rolled back", str(raised.exception))
        self.assertEqual(store.schema_version(), 0)
        with sqlite3.connect(str(broken)) as connection:
            tables = {
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        self.assertNotIn("half_applied", tables)
        self.assertNotIn("schema_migrations", tables)


class SchemaVersionTests(StoreTestCase):
    def test_schema_version_three_keeps_intents_beside_it(self) -> None:
        # Merge resolution: the later run-record PR moved the schema to v2 and
        # the D-100 gate added v3; the worktree PR's hardening (intents live in
        # a sidecar journal, not a table) is kept unchanged.
        self.assertEqual(SCHEMA_VERSION, 3)
        self.assertEqual(self.store.schema_version(), SCHEMA_VERSION)
        with sqlite3.connect(str(self.database_path)) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        self.assertNotIn("worktree_intents", tables)
        self.seed()
        claim = self.claim()
        before = self.store.event_count()
        self.store.record_worktree_create_pending(
            claim.id,
            path=claim.worktree,
            branch=claim.branch,
            base_sha=claim.base_sha,
        )
        journal = Path(str(self.database_path) + ".worktree-intents")
        self.assertTrue(journal.is_dir())
        pending = sorted(journal.glob("*.json"))
        self.assertEqual(len(pending), 1)
        record = json.loads(pending[0].read_text(encoding="utf-8"))
        self.assertEqual(record["claim_id"], claim.id)
        self.assertEqual(record["kind"], "create")
        self.assertEqual(record["state"], "pending")
        self.assertEqual(record["target_path"], claim.worktree)
        self.assertEqual(record["branch"], claim.branch)
        self.assertEqual(record["base_sha"], claim.base_sha)
        # Recording an intent is journal state, not an audit event.
        self.assertEqual(self.store.event_count(), before)
        # Re-opening and migrating again leaves the schema and events alone.
        self.store.close()
        reopened = self.open_store()
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.migrate(), SCHEMA_VERSION)
        self.assertEqual(reopened.schema_version(), SCHEMA_VERSION)
        self.assertEqual(reopened.event_count(), before)
        self.assertEqual(len(reopened.worktree_intents(claim.id)), 1)

class ClocklessStore(ControlStore):
    """A store whose code only knows schema v1."""

    def __init__(self, database_path, *, checkout_root) -> None:
        super().__init__(database_path, checkout_root=checkout_root, migrations=MIGRATIONS[:1])


class BrokenStore(ControlStore):
    """A store whose v1 migration creates one table and then fails."""

    def __init__(self, database_path, *, checkout_root) -> None:
        super().__init__(
            database_path,
            checkout_root=checkout_root,
            migrations=(
                (
                    1,
                    (
                        "CREATE TABLE half_applied (id INTEGER PRIMARY KEY)",
                        "CREATE TABLE broken (",
                    ),
                ),
            ),
        )


class SingleInstanceTests(StoreTestCase):
    def test_second_instance_is_rejected_until_release(self) -> None:
        first = ControllerInstance(self.database_path, checkout_root=self.checkout)
        first.acquire()
        self.assertTrue(first.held)
        second = ControllerInstance(self.database_path, checkout_root=self.checkout)
        with self.assertRaises(ControllerInstanceLocked) as raised:
            second.acquire()
        self.assertIn("another controller instance", str(raised.exception))
        first.release()
        self.assertFalse(first.held)
        with ControllerInstance(self.database_path, checkout_root=self.checkout):
            pass

    def test_lock_file_lives_next_to_the_database_outside_the_checkout(self) -> None:
        instance = ControllerInstance(self.database_path, checkout_root=self.checkout)
        instance.acquire()
        try:
            self.assertEqual(instance.lock_path.parent.resolve(), self.state_directory.resolve())
            self.assertNotIn(self.checkout, instance.lock_path.parents)
            self.assertTrue(instance.lock_path.exists())
        finally:
            instance.release()

    def test_database_inside_checkout_or_relative_is_rejected(self) -> None:
        inside = self.checkout / "src" / "control.db"
        with self.assertRaises(UnsafeDatabasePath):
            ControlStore(inside, checkout_root=self.checkout)
        with self.assertRaises(UnsafeDatabasePath):
            ControllerInstance(self.checkout, checkout_root=self.checkout)
        with self.assertRaises(UnsafeDatabasePath):
            resolve_database_path("relative.db", self.checkout)
        self.assertEqual(
            resolve_database_path(self.database_path, self.checkout), self.database_path.resolve()
        )


class EnvelopeAndGraphTests(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.record_requirement(
            "req-28", title="E1 control store", contract_digest=CONTRACT_DIGEST
        )
        self.store.register_envelope(
            "env-28",
            requirement_id="req-28",
            risk_ceiling="R1",
            max_work_items=2,
            allowed_issue_classes=("agent-implementation",),
            closure_authority="human",
        )

    def test_risk_ceiling_updates_before_freeze(self) -> None:
        self.store.update_envelope_risk_ceiling("env-28", risk_ceiling="R2")
        with sqlite3.connect(str(self.database_path)) as connection:
            row = connection.execute(
                "SELECT risk_ceiling, frozen, frozen_at FROM envelopes WHERE id = 'env-28'"
            ).fetchone()
        self.assertEqual(row, ("R2", 0, None))

    def test_frozen_envelope_is_immutable_and_records_frozen_at(self) -> None:
        self.store.freeze_envelope("env-28")
        with sqlite3.connect(str(self.database_path)) as connection:
            frozen_at = connection.execute(
                "SELECT frozen_at FROM envelopes WHERE id = 'env-28'"
            ).fetchone()[0]
        self.assertTrue(frozen_at)
        with self.assertRaises(ImmutableEnvelope):
            self.store.update_envelope_risk_ceiling("env-28", risk_ceiling="R3")
        with self.assertRaises(ImmutableEnvelope):
            self.store.freeze_envelope("env-28")
        with sqlite3.connect(str(self.database_path)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT risk_ceiling FROM envelopes WHERE id = 'env-28'"
                ).fetchone()[0],
                "R1",
            )

    def test_work_graph_requires_frozen_envelope_of_the_same_requirement(self) -> None:
        with self.assertRaises(EnvelopeNotFrozen):
            self.store.create_work_graph("graph-1", requirement_id="req-28", envelope_id="env-28")
        self.store.freeze_envelope("env-28")
        self.store.record_requirement("req-other", title="other", contract_digest=CONTRACT_DIGEST)
        with self.assertRaises(ControlPlaneError):
            self.store.create_work_graph(
                "graph-2", requirement_id="req-other", envelope_id="env-28"
            )
        self.store.create_work_graph("graph-1", requirement_id="req-28", envelope_id="env-28")

    def test_work_item_capacity_is_enforced_by_the_envelope(self) -> None:
        self.store.freeze_envelope("env-28")
        self.store.create_work_graph("graph-1", requirement_id="req-28", envelope_id="env-28")
        self.add_item("wi-1", graph_id="graph-1", title="one")
        self.add_item("wi-2", graph_id="graph-1", title="two")
        with self.assertRaises(EnvelopeCapacityExceeded):
            self.add_item("wi-3", graph_id="graph-1", title="three")

    def test_invalid_transitions_keep_the_previous_state(self) -> None:
        self.store.freeze_envelope("env-28")
        self.store.create_work_graph("graph-1", requirement_id="req-28", envelope_id="env-28")
        self.add_item("wi-1", graph_id="graph-1", title="one")
        with self.assertRaises(InvalidWorkItemTransition):
            self.store.transition_work_item("wi-1", "CLOSED")
        with self.assertRaises(InvalidWorkItemTransition):
            self.store.transition_work_item("wi-1", "READY", expected_state="CLAIMED")
        with self.assertRaises(InvalidWorkItemTransition):
            self.store.transition_work_item("wi-1", "NOT_A_STATE")
        self.assertEqual(self.store.work_item_state("wi-1"), "PLANNED")
        self.assertEqual(self.store.transition_work_item("wi-1", "READY"), "READY")
        self.assertEqual(self.store.work_item_state("wi-1"), "READY")


class ClaimTests(StoreTestCase):
    def test_concurrent_claims_admit_exactly_one_winner(self) -> None:
        self.seed()
        barrier = threading.Barrier(6)
        outcomes: list[str] = []
        lock = threading.Lock()

        def attempt(index: int) -> None:
            store = self.open_store()
            try:
                barrier.wait()
                try:
                    claim = self.claim(store, run_id=f"run-{index}")
                except ClaimConflict:
                    with lock:
                        outcomes.append("conflict")
                else:
                    assert claim.id
                    with lock:
                        outcomes.append("claimed")
            finally:
                store.close()

        threads = [threading.Thread(target=attempt, args=(index,)) for index in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(outcomes), ["claimed"] + ["conflict"] * 5)
        with sqlite3.connect(str(self.database_path)) as connection:
            active = connection.execute(
                "SELECT COUNT(*) FROM claims WHERE work_item_id = 'wi-1' AND state = 'active'"
            ).fetchone()[0]
        self.assertEqual(active, 1)
        self.assertEqual(self.store.work_item_state("wi-1"), "CLAIMED")

    def test_second_run_cannot_claim_a_claimed_item(self) -> None:
        self.seed()
        first = self.claim()
        with self.assertRaises(ClaimConflict):
            self.claim(run_id="run-2")
        self.assertEqual(self.store.get_claim(first.id).state, "active")

    def test_repeat_claim_from_the_same_run_is_idempotent(self) -> None:
        self.seed()
        first = self.claim()
        before = self.store.event_count()
        again = self.claim()
        self.assertEqual(again.id, first.id)
        self.assertEqual(self.store.event_count(), before)
        with sqlite3.connect(str(self.database_path)) as connection:
            rows = connection.execute("SELECT COUNT(*) FROM claims").fetchone()[0]
        self.assertEqual(rows, 1)

    def test_claim_requires_a_registered_work_item(self) -> None:
        with self.assertRaises(UnknownRecord):
            self.claim(item_id="wi-missing")
        self.seed()
        self.claim()
        self.store.transition_work_item("wi-1", "IN_PROGRESS", expected_state="CLAIMED")
        with self.assertRaises(InvalidWorkItemTransition):
            self.store.transition_work_item("wi-1", "READY")
        self.assertEqual(self.store.work_item_state("wi-1"), "IN_PROGRESS")


class LeaseTests(StoreTestCase):
    def test_heartbeat_extends_the_lease(self) -> None:
        self.seed()
        claim = self.claim(lease_seconds=60)
        first = claim.lease_expires_at
        extended = self.store.heartbeat(claim.id, lease_seconds=600)
        self.assertGreater(extended, first)
        self.assertEqual(self.store.get_claim(claim.id).lease_expires_at, extended)

    def test_takeover_requires_an_expired_lease(self) -> None:
        self.seed()
        claim = self.claim(run_id="run-1")
        with self.assertRaises(LeaseNotExpired):
            self.store.take_over(
                claim.id,
                run_id="run-2",
                base_sha=BASE_SHA,
                branch="codex/28-run-2",
                worktree=str(self.checkout),
                lease_seconds=60,
            )
        with self.assertRaises(ClaimConflict):
            self.store.take_over(
                claim.id,
                run_id="run-1",
                base_sha=BASE_SHA,
                branch="codex/28-run-1",
                worktree=str(self.checkout),
                lease_seconds=60,
            )

    def test_expired_claim_can_be_taken_over_and_old_claim_is_expired(self) -> None:
        self.seed()
        claim = self.claim(run_id="run-1")
        self.force_expiry(claim.id)
        successor = self.store.take_over(
            claim.id,
            run_id="run-2",
            base_sha=BASE_SHA,
            branch="codex/28-run-2",
            worktree=str(self.checkout),
            lease_seconds=60,
        )
        self.assertNotEqual(successor.id, claim.id)
        self.assertEqual(self.store.get_claim(claim.id).state, "expired")
        self.assertEqual(self.store.get_claim(successor.id).state, "active")
        self.assertEqual(successor.run_id, "run-2")
        events = self.store.events()
        takeover_events = [event for event in events if event["kind"] == "claim.taken_over"]
        self.assertEqual(len(takeover_events), 1)
        self.assertEqual(
            takeover_events[0]["payload"]["previous_claim_id"], claim.id
        )
        self.assertEqual(takeover_events[0]["payload"]["previous_state"], "active")
        self.assertNotIn("claim.expired", [event["kind"] for event in events])

    def test_heartbeat_cannot_shorten_an_active_lease(self) -> None:
        self.seed()
        claim = self.claim(lease_seconds=600)
        before = self.store.get_claim(claim.id).lease_expires_at
        after = self.store.heartbeat(claim.id, lease_seconds=1)
        self.assertGreaterEqual(after, before)
        self.assertEqual(self.store.get_claim(claim.id).lease_expires_at, before)

    def test_expired_in_progress_claim_can_be_taken_over(self) -> None:
        self.seed()
        claim = self.claim(run_id="run-1")
        self.store.transition_work_item("wi-1", "IN_PROGRESS", expected_state="CLAIMED")
        self.force_expiry(claim.id)
        successor = self.store.take_over(
            claim.id,
            run_id="run-2",
            base_sha=BASE_SHA,
            branch="codex/28-run-2",
            worktree=str(self.checkout),
            lease_seconds=60,
        )
        self.assertEqual(self.store.work_item_state("wi-1"), "IN_PROGRESS")
        self.assertEqual(self.store.get_claim(claim.id).state, "expired")
        self.assertEqual(self.store.get_claim(successor.id).state, "active")

    def test_heartbeat_on_an_expired_lease_is_rejected_but_marks_expiry(self) -> None:
        self.seed()
        claim = self.claim()
        self.force_expiry(claim.id)
        with self.assertRaises(ClaimExpired):
            self.store.heartbeat(claim.id, lease_seconds=60)
        self.assertEqual(self.store.get_claim(claim.id).state, "expired")
        with self.assertRaises(ClaimExpired):
            self.store.heartbeat(claim.id, lease_seconds=60)

    def test_active_run_can_release_its_unexpired_claim(self) -> None:
        self.seed()
        claim = self.claim()
        released = self.store.release_claim(
            claim.id, run_id="run-1", reason="handoff"
        )
        self.assertEqual(released.state, "released")
        self.assertIsNone(self.store.active_claim("wi-1"))
        events = [
            event for event in self.store.events() if event["kind"] == "claim.released"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["reason"], "handoff")
        before = self.store.event_count()
        again = self.store.release_claim(claim.id, run_id="run-1", reason="retry")
        self.assertEqual(again.state, "released")
        self.assertEqual(self.store.event_count(), before)

    def test_release_claim_rejects_an_expired_lease_owned_by_the_same_run(self) -> None:
        self.seed()
        claim = self.claim(run_id="run-1")
        self.force_expiry(claim.id)
        before = self.store.event_count()
        with self.assertRaises(ClaimExpired):
            self.store.release_claim(claim.id, run_id="run-1", reason="late-exit")
        self.assertEqual(self.store.event_count(), before)
        # The stale row keeps its historical state until an explicit
        # controller/human cleanup retires it.
        self.assertEqual(self.store.get_claim(claim.id).state, "active")
        active = self.store.active_claim("wi-1")
        assert active is not None
        self.assertEqual(active.id, claim.id)

    def test_controller_cleanup_expires_a_stale_active_claim(self) -> None:
        self.seed()
        claim = self.claim(run_id="run-1")
        self.force_expiry(claim.id)
        controller = ClosureRequester("controller", "dsh-controller")
        cleaned = self.store._cleanup_expired_claim(
            claim.id, requester=controller, reason="stale-lease"
        )
        self.assertEqual(cleaned.state, "expired")
        self.assertIsNone(self.store.active_claim("wi-1"))
        events = [
            event for event in self.store.events() if event["kind"] == "claim.expired"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["reason"], "stale-lease")
        self.assertEqual(events[0]["payload"]["requested_by"], "dsh-controller")
        before = self.store.event_count()
        again = self.store._cleanup_expired_claim(
            claim.id, requester=controller, reason="retry"
        )
        self.assertEqual(again.state, "expired")
        self.assertEqual(self.store.event_count(), before)
        successor = self.store.take_over(
            claim.id,
            run_id="run-2",
            base_sha=BASE_SHA,
            branch="codex/28-run-2",
            worktree=str(self.checkout),
            lease_seconds=60,
        )
        self.assertEqual(successor.run_id, "run-2")
        self.assertEqual(self.store.get_claim(successor.id).state, "active")

    def test_claim_cleanup_requires_an_expired_lease_and_controller_or_human(self) -> None:
        self.seed()
        claim = self.claim()
        human = ClosureRequester("human", "skyold")
        with self.assertRaises(LeaseNotExpired):
            self.store._cleanup_expired_claim(
                claim.id, requester=human, reason="too-early"
            )
        self.force_expiry(claim.id)
        before = self.store.event_count()
        with self.assertRaises(ClosureDenied):
            self.store._cleanup_expired_claim(
                claim.id,
                requester=ClosureRequester("creator", "run-1"),
                reason="self-cleanup",
            )
        with self.assertRaises(ControlPlaneError):
            self.store._cleanup_expired_claim(
                claim.id, requester="dsh-controller", reason="no-requester"  # type: ignore[arg-type]
            )
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.get_claim(claim.id).state, "active")

    def test_unfrozen_envelope_cannot_spend_budget(self) -> None:
        self.store.record_requirement(
            "req-28", title="E1 control store", contract_digest=CONTRACT_DIGEST
        )
        self.store.register_envelope(
            "env-unfrozen",
            requirement_id="req-28",
            risk_ceiling="R1",
            max_work_items=1,
            allowed_issue_classes=("agent-implementation",),
            closure_authority="human",
            budget={"rounds": 1},
        )
        with self.assertRaises(EnvelopeNotFrozen):
            self.store.increment_budget("env-unfrozen", run_id="run-1", kind="rounds", amount=1)

    def test_unknown_claim_is_explained(self) -> None:
        with self.assertRaises(ClaimNotFound) as raised:
            self.store.get_claim("missing-claim")
        self.assertIn("does not exist", str(raised.exception))


class BudgetTests(StoreTestCase):
    def test_increment_above_limit_rolls_back_the_counter(self) -> None:
        self.seed()
        self.assertEqual(
            self.store.increment_budget("env-28", run_id="run-1", kind="rounds", amount=2),
            2,
        )
        with self.assertRaises(BudgetExhausted):
            self.store.increment_budget("env-28", run_id="run-1", kind="rounds", amount=1)
        self.assertEqual(self.store.budget_used("env-28", run_id="run-1", kind="rounds"), 2)

    def test_concurrent_increments_match_successful_calls(self) -> None:
        self.seed()
        barrier = threading.Barrier(8)
        outcomes: list[str] = []
        lock = threading.Lock()

        def attempt() -> None:
            store = self.open_store()
            try:
                barrier.wait()
                try:
                    store.increment_budget(
                        "env-28", run_id="run-race", kind="findings", amount=1
                    )
                except BudgetExhausted:
                    with lock:
                        outcomes.append("exhausted")
                else:
                    with lock:
                        outcomes.append("ok")
            finally:
                store.close()

        threads = [threading.Thread(target=attempt) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(outcomes.count("ok"), 3)
        self.assertEqual(outcomes.count("exhausted"), 5)
        self.assertEqual(self.store.budget_used("env-28", run_id="run-race", kind="findings"), 3)

    def test_budgets_are_isolated_per_run_and_kind(self) -> None:
        self.seed()
        self.store.increment_budget("env-28", run_id="run-1", kind="rounds", amount=1)
        self.store.increment_budget("env-28", run_id="run-2", kind="rounds", amount=2)
        self.store.increment_budget("env-28", run_id="run-1", kind="findings", amount=1)
        self.assertEqual(self.store.budget_used("env-28", run_id="run-1", kind="rounds"), 1)
        self.assertEqual(self.store.budget_used("env-28", run_id="run-2", kind="rounds"), 2)
        self.assertEqual(self.store.budget_used("env-28", run_id="run-1", kind="findings"), 1)
        with self.assertRaises(BudgetLimitMismatch):
            self.store.increment_budget("env-28", run_id="run-1", kind="tokens", amount=1)


class ClosurePolicyTests(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.seed(closure_authority="agent", closure_policy="agent-implementation")
        self.claim()
        self.store.transition_work_item("wi-1", "IN_PROGRESS", expected_state="CLAIMED")
        self.store.transition_work_item("wi-1", "VALIDATING")
        self._close_sequence = 0

    def close(self, **overrides: str):
        active = self.store.active_claim("wi-1")
        arguments = {
            "disposition": "completed",
            "policy": "agent-implementation",
            "evidence_digest": EVIDENCE_DIGEST,
            "evidence": EVIDENCE,
            "requester": ClosureRequester("controller", "dsh-controller"),
            "claim_id": None if active is None else active.id,
        }
        if "operation_key" not in overrides:
            self._close_sequence += 1
            arguments["operation_key"] = (
                f"closure:wi-1:test-{self._close_sequence}"
            )
        arguments.update(overrides)
        return close_preauthorized(self.store, "wi-1", **arguments)

    def test_agent_closure_writes_one_closure_event(self) -> None:
        event = self.close()
        self.assertEqual(event.work_item_id, "wi-1")
        self.assertEqual(event.closure_authority, "agent")
        self.assertEqual(self.store.work_item_state("wi-1"), "CLOSED")
        self.assertEqual(len(self.store.closure_events()), 1)
        self.assertEqual(self.store.closure_events()[0].evidence_digest, EVIDENCE_DIGEST)

    def test_denied_closures_write_nothing(self) -> None:
        cases = (
            {"policy": "unreviewed-automerge"},
            {"disposition": "abandoned"},
            {"evidence_digest": "   "},
            {"evidence": None},
            {"evidence": {**EVIDENCE, "head_sha": "z" * 40}},
            {"evidence": {**EVIDENCE, "parent_pr": 0}},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                before_events = self.store.event_count()
                with self.assertRaises(ClosureDenied):
                    self.close(**overrides)
                self.assertEqual(self.store.event_count(), before_events)
                self.assertEqual(self.store.work_item_state("wi-1"), "VALIDATING")
                self.assertEqual(self.store.closure_events(), [])

    def test_agent_ownership_requires_a_pre_authorized_policy(self) -> None:
        with self.assertRaises(ControlPlaneError) as missing:
            self.add_item(
                "wi-bad", graph_id="graph-28", title="bad", closure_authority="agent"
            )
        self.assertIn("pre-authorized", str(missing.exception))
        with self.assertRaises(ControlPlaneError) as unreviewed:
            self.add_item(
                "wi-bad",
                graph_id="graph-28",
                title="bad",
                closure_authority="agent",
                closure_policy="unreviewed-automerge",
            )
        self.assertIn("pre-authorized", str(unreviewed.exception))
        with self.assertRaises(ControlPlaneError):
            self.add_item(
                "wi-bad", graph_id="graph-28", title="bad", closure_authority="robot"
            )
        with self.assertRaises(ControlPlaneError):
            self.add_item(
                "wi-bad", graph_id="graph-28", title="bad", issue_class="requirement"
            )
        with self.assertRaises(ControlPlaneError):
            self.store.work_item_state("wi-bad")

    def test_human_envelope_rejects_delegating_agent_authority(self) -> None:
        self.store.record_requirement(
            "req-human", title="human envelope", contract_digest="sha256:req-human"
        )
        self.store.register_envelope(
            "env-human",
            requirement_id="req-human",
            risk_ceiling="R2",
            max_work_items=1,
            allowed_issue_classes=("agent-implementation",),
            closure_authority="human",
        )
        self.store.freeze_envelope("env-human")
        self.store.create_work_graph(
            "graph-human", requirement_id="req-human", envelope_id="env-human"
        )
        with self.assertRaises(ControlPlaneError) as raised:
            self.add_item(
                "wi-human-1",
                graph_id="graph-human",
                title="delegated",
                closure_authority="agent",
                closure_policy="agent-implementation",
            )
        self.assertIn("does not delegate", str(raised.exception))
        with self.assertRaises(ControlPlaneError) as policy:
            self.add_item(
                "wi-human-2",
                graph_id="graph-human",
                title="human with policy",
                closure_policy="agent-implementation",
            )
        self.assertIn("human-owned", str(policy.exception))

    def test_human_owned_item_cannot_be_closed_by_the_agent_path(self) -> None:
        self.add_item(
            "wi-2", graph_id="graph-28", title="human owned", closure_authority="human"
        )
        self.store.transition_work_item("wi-2", "READY")
        before = self.store.event_count()
        with self.assertRaises(ClosureDenied) as raised:
            close_preauthorized(
                self.store,
                "wi-2",
                disposition="completed",
                policy="agent-implementation",
                evidence_digest=EVIDENCE_DIGEST,
                evidence=EVIDENCE,
                requester=ClosureRequester("controller", "dsh-controller"),
                operation_key="closure:wi-2:human-1",
            )
        self.assertIn("human", str(raised.exception))
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-2"), "READY")
        self.assertEqual(self.store.closure_events(), [])

    def test_agent_owned_item_requires_its_registered_policy(self) -> None:
        with self.assertRaises(ClosureDenied):
            close_preauthorized(
                self.store,
                "wi-1",
                disposition="completed",
                policy="unreviewed-automerge",
                evidence_digest=EVIDENCE_DIGEST,
                evidence=EVIDENCE,
                requester=ClosureRequester("controller", "dsh-controller"),
                operation_key="closure:wi-1:policy-1",
            )
        self.assertEqual(self.store.work_item_state("wi-1"), "VALIDATING")

    def test_only_closable_states_may_close(self) -> None:
        self.add_item(
            "wi-2",
            graph_id="graph-28",
            title="still planned",
            closure_authority="agent",
            closure_policy="agent-implementation",
        )
        self.store.transition_work_item("wi-2", "READY")
        self.assertNotIn("READY", CLOSABLE_STATES)
        before = self.store.event_count()
        with self.assertRaises(ClosureDenied):
            close_preauthorized(
                self.store,
                "wi-2",
                disposition="completed",
                policy="agent-implementation",
                evidence_digest=EVIDENCE_DIGEST,
                evidence=EVIDENCE,
                requester=ClosureRequester("controller", "dsh-controller"),
                operation_key="closure:wi-2:ready-1",
            )
        self.assertEqual(self.store.work_item_state("wi-2"), "READY")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.closure_events(), [])

    def test_closed_items_cannot_be_closed_twice(self) -> None:
        self.close()
        with self.assertRaises(ClosureDenied):
            self.close()
        self.assertEqual(len(self.store.closure_events()), 1)


class OperationKeyTests(StoreTestCase):
    def test_same_key_and_payload_is_idempotent(self) -> None:
        payload = {"issue": 28, "action": "close"}
        first = self.store.begin_operation("close-28", kind="github-issue-close", payload=payload)
        before = self.store.event_count()
        again = self.store.begin_operation("close-28", kind="github-issue-close", payload=payload)
        self.assertEqual(first.status, "pending")
        self.assertEqual(again.payload_hash, first.payload_hash)
        self.assertEqual(self.store.event_count(), before)
        with sqlite3.connect(str(self.database_path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0], 1)

    def test_conflicting_payload_or_kind_is_rejected(self) -> None:
        self.store.begin_operation("close-28", kind="github-issue-close", payload={"issue": 28})
        with self.assertRaises(OperationConflict):
            self.store.begin_operation("close-28", kind="github-issue-close", payload={"issue": 29})
        with self.assertRaises(OperationConflict):
            self.store.begin_operation("close-28", kind="github-comment", payload={"issue": 28})

    def test_unknown_outcome_must_be_reconciled_before_completion(self) -> None:
        self.store.begin_operation("close-28", kind="github-issue-close", payload={"issue": 28})
        self.store.mark_operation_unknown("close-28")
        self.assertEqual(self.store.get_operation("close-28").status, "unknown")
        with self.assertRaises(OperationNotReconciled):
            self.store.complete_operation("close-28")
        reconciled = self.store.reconcile_operation("close-28", outcome="succeeded")
        self.assertEqual(reconciled.status, "reconciled")
        self.assertEqual(json.loads(str(reconciled.result)), {"outcome": "succeeded"})
        with self.assertRaises(OperationConflict):
            self.store.complete_operation("close-28")

    def test_pending_operation_completes_once(self) -> None:
        self.store.begin_operation("close-28", kind="github-issue-close", payload={"issue": 28})
        completed = self.store.complete_operation("close-28", result={"number": 28})
        self.assertEqual(completed.status, "succeeded")
        with self.assertRaises(OperationConflict):
            self.store.complete_operation("close-28")

    def test_unknown_key_is_explained(self) -> None:
        with self.assertRaises(UnknownRecord) as raised:
            self.store.get_operation("never-started")
        self.assertIn("does not exist", str(raised.exception))
        with sqlite3.connect(str(self.database_path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0], 0)


class AuditTests(StoreTestCase):
    def test_events_are_append_only_at_the_database_level(self) -> None:
        self.seed(closure_authority="agent", closure_policy="agent-implementation")
        self.claim()
        self.store.transition_work_item("wi-1", "IN_PROGRESS", expected_state="CLAIMED")
        self.store.transition_work_item("wi-1", "VALIDATING")
        close_preauthorized(
            self.store,
            "wi-1",
            disposition="completed",
            policy="agent-implementation",
            evidence_digest=EVIDENCE_DIGEST,
            evidence=EVIDENCE,
            requester=ClosureRequester("controller", "dsh-controller"),
            claim_id=self.store.active_claim("wi-1").id,
            operation_key="closure:wi-1:audit-1",
        )
        connection = self.raw()
        with self.assertRaises(sqlite3.DatabaseError):
            connection.execute("UPDATE events SET kind = 'tampered' WHERE id = 1")
        with self.assertRaises(sqlite3.DatabaseError):
            connection.execute("DELETE FROM events WHERE id = 1")
        with self.assertRaises(sqlite3.DatabaseError):
            connection.execute(
                "UPDATE envelopes SET risk_ceiling = 'R3' WHERE id = 'env-28'"
            )
        with self.assertRaises(sqlite3.DatabaseError):
            connection.execute("UPDATE closure_events SET policy = 'auto' WHERE id = 1")
        with self.assertRaises(sqlite3.DatabaseError):
            connection.execute("DELETE FROM closure_events WHERE id = 1")
        with self.assertRaises(sqlite3.DatabaseError):
            connection.execute("DELETE FROM envelopes WHERE id = 'env-28'")

    def test_each_successful_write_appends_exactly_one_event(self) -> None:
        self.seed()
        operations = (
            lambda: self.store.record_requirement(
                "req-2", title="second", contract_digest=CONTRACT_DIGEST
            ),
            lambda: self.store.register_envelope(
                "env-2",
                requirement_id="req-28",
                risk_ceiling="R1",
                max_work_items=1,
                allowed_issue_classes=("agent-implementation",),
                closure_authority="human",
            ),
            lambda: self.store.freeze_envelope("env-2"),
            lambda: self.add_item("wi-2", graph_id="graph-28", title="second"),
            lambda: self.store.transition_work_item("wi-2", "READY"),
            lambda: self.claim(),
        )
        for operation in operations:
            before = self.store.event_count()
            operation()
            self.assertEqual(self.store.event_count(), before + 1)

    def test_failed_writes_append_no_events_and_leave_no_rows(self) -> None:
        self.seed()
        self.claim()
        before = self.store.event_count()
        with self.assertRaises(DuplicateRecord):
            self.store.record_requirement(
                "req-28", title="duplicate", contract_digest=CONTRACT_DIGEST
            )
        with self.assertRaises(DuplicateRecord):
            self.add_item("wi-1", graph_id="graph-28", title="duplicate")
        with self.assertRaises(ClaimConflict):
            self.claim(run_id="run-2")
        with self.assertRaises(ImmutableEnvelope):
            self.store.update_envelope_risk_ceiling("env-28", risk_ceiling="R3")
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.work_item_state("wi-1"), "CLAIMED")


class BoundaryTests(StoreTestCase):
    NETWORK_MODULES = {
        "socket",
        "ssl",
        "http",
        "urllib",
        "urllib3",
        "requests",
        "httpx",
    }
    #: Modules that copy trees or start processes. Only `worktrees.py` may start
    #: the local git executable (through an argument array and a fixed
    #: environment); every other module must stay free of these capabilities.
    PROCESS_MODULES = {"subprocess", "asyncio", "multiprocessing", "shutil"}
    STATE_MODULES = ("__init__.py", "errors.py", "schema.py", "store.py")

    def imports_of(self, path: Path) -> set[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        return names

    def test_control_plane_package_has_no_network_capability(self) -> None:
        sources = sorted(PACKAGE_ROOT.glob("*.py"))
        self.assertTrue(sources)
        for path in sources:
            names = sorted(self.imports_of(path))
            self.assertFalse(
                self.NETWORK_MODULES & set(names),
                f"{path.name} imports a forbidden module: {names}",
            )

    def test_state_modules_have_no_process_or_tree_copy_capability(self) -> None:
        for name in self.STATE_MODULES:
            path = PACKAGE_ROOT / name
            names = sorted(self.imports_of(path))
            self.assertFalse(
                self.PROCESS_MODULES & set(names),
                f"{name} imports a forbidden module: {names}",
            )

    def test_control_plane_package_reads_no_environment_variables(self) -> None:
        for path in sorted(PACKAGE_ROOT.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr in {"environ", "getenv"}:
                    self.fail(f"{path.name} reads the process environment")
                if isinstance(node, ast.Name) and node.id in {"getenv"}:
                    self.fail(f"{path.name} reads the process environment")

    def test_the_package_imports_with_an_empty_path(self) -> None:
        root = PACKAGE_ROOT.parents[2]
        process = subprocess.run(
            [
                str(Path(sys.executable)),
                "-B",
                "-c",
                "import groundwork.control_plane as cp; print(len(cp.__all__))",
            ],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=60,
            env={"PYTHONPATH": str(root / "src"), "PATH": ""},
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertTrue(process.stdout.strip().isdigit())

    def test_canonical_payload_is_stable_and_order_independent(self) -> None:
        first = {"b": [1, 2], "a": {"y": 2, "x": 1}}
        second = {"a": {"x": 1, "y": 2}, "b": [1, 2]}
        from groundwork.control_plane import canonical_payload, payload_digest

        self.assertEqual(canonical_payload(first), canonical_payload(second))
        self.assertEqual(payload_digest(first), payload_digest(second))
        self.assertEqual(len(payload_digest(first)), 64)


class AppendOnlyStorageTests(StoreTestCase):
    """Raw SQL cannot rewrite frozen authorization or the audit trail."""

    def raw(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.database_path))
        connection.isolation_level = None
        self.addCleanup(connection.close)
        return connection

    def test_raw_replace_cannot_rewrite_an_existing_event(self) -> None:
        self.seed()
        first = self.store.events()[0]
        with self.assertRaises(sqlite3.IntegrityError) as raised:
            self.raw().execute(
                "INSERT OR REPLACE INTO events (id, at, kind, subject, payload_json)"
                " VALUES (?, ?, ?, ?, ?)",
                (first["id"], first["at"], "event.rewritten", first["subject"], "{}"),
            )
        self.assertIn("append-only", str(raised.exception))
        self.assertEqual(self.store.events()[0]["kind"], first["kind"])

    def test_raw_replace_cannot_rewrite_a_frozen_envelope(self) -> None:
        self.seed()
        with self.assertRaises(sqlite3.IntegrityError) as raised:
            self.raw().execute(
                "INSERT OR REPLACE INTO envelopes (id, requirement_id, version,"
                " risk_ceiling, max_work_items, budget_json,"
                " allowed_issue_classes_json, closure_authority,"
                " closure_policies_json, frozen, created_at, frozen_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL)",
                (
                    "env-28",
                    "req-28",
                    1,
                    "R3",
                    999,
                    "{}",
                    json.dumps(["agent-implementation"]),
                    "human",
                    "[]",
                    "2026-01-01T00:00:00Z",
                ),
            )
        self.assertIn("cannot be replaced", str(raised.exception))
        row = self.raw().execute(
            "SELECT risk_ceiling, max_work_items FROM envelopes WHERE id = ?",
            ("env-28",),
        ).fetchone()
        self.assertEqual(tuple(row), ("R2", 8))

    def test_raw_replace_cannot_rewrite_work_item_authorization(self) -> None:
        self.seed()
        with self.assertRaises(sqlite3.IntegrityError) as raised:
            self.raw().execute(
                "INSERT OR REPLACE INTO work_items (id, graph_id, title, issue_class,"
                " closure_authority, closure_policy, state, disposition, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                (
                    "wi-1",
                    "graph-28",
                    "control store",
                    "requirement",
                    "agent",
                    "agent-implementation",
                    "READY",
                    "2026-01-01T00:00:00Z",
                ),
            )
        self.assertIn("cannot be replaced", str(raised.exception))
        row = self.raw().execute(
            "SELECT issue_class, closure_authority FROM work_items WHERE id = ?",
            ("wi-1",),
        ).fetchone()
        self.assertEqual(tuple(row), ("agent-implementation", "human"))

    def test_raw_update_cannot_widen_work_item_authorization(self) -> None:
        self.seed()
        for column, value in (
            ("closure_authority", "agent"),
            ("closure_policy", "agent-implementation"),
            ("issue_class", "requirement"),
        ):
            statement = f"UPDATE work_items SET {column} = ? WHERE id = ?"
            with self.assertRaises(sqlite3.IntegrityError) as raised:
                self.raw().execute(statement, (value, "wi-1"))
            self.assertIn("authorization is immutable", str(raised.exception))

    def test_raw_replace_cannot_rewrite_a_closure_event(self) -> None:
        self.seed(closure_authority="agent", closure_policy="agent-implementation")
        self.store.transition_work_item("wi-1", "CLAIMED")
        self.store.transition_work_item("wi-1", "IN_PROGRESS")
        self.store.transition_work_item("wi-1", "VALIDATING")
        close_preauthorized(
            self.store,
            "wi-1",
            disposition="completed",
            policy="agent-implementation",
            evidence_digest=EVIDENCE_DIGEST,
            evidence=EVIDENCE,
            requester=ClosureRequester("controller", "dsh-controller"),
            operation_key="closure:wi-1:raw-1",
        )
        event = self.store.closure_events()[0]
        with self.assertRaises(sqlite3.IntegrityError) as raised:
            self.raw().execute(
                "INSERT OR REPLACE INTO closure_events (id, work_item_id,"
                " disposition, closure_authority, policy, evidence_digest,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    event.id,
                    "wi-1",
                    "completed",
                    "human",
                    "unreviewed-automerge",
                    EVIDENCE_DIGEST,
                    event.created_at,
                ),
            )
        self.assertIn("append-only", str(raised.exception))
        self.assertEqual(self.store.closure_events()[0].policy, "agent-implementation")

    def test_capacity_is_shared_across_graphs_of_one_envelope(self) -> None:
        self.seed(max_work_items=1)
        self.store.create_work_graph(
            "graph-28b", requirement_id="req-28", envelope_id="env-28"
        )
        with self.assertRaises(EnvelopeCapacityExceeded):
            self.add_item("wi-2", graph_id="graph-28b", title="second graph item")
        total = self.raw().execute("SELECT COUNT(*) FROM work_items").fetchone()[0]
        self.assertEqual(total, 1)



if __name__ == "__main__":
    unittest.main(verbosity=2)
