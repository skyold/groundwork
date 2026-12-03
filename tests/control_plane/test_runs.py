#!/usr/bin/env python3
"""Behavioural tests for the control-plane run record (E1 evidence 5, Issue #38).

These tests cover only the authorized run-record layer: the schema v2 migration,
the run/transition/artifact rows, version facts read from the database, the
claim/base-SHA consistency checks, append-only history, the six terminal
statuses, artifact idempotency, secret rejection, and three regressions that
prove the trim left claim, permission, and budget authority untouched.

The tests use only the standard library and temporary directories outside any
checkout.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from tests.policy_support import write_policy_fixture

from groundwork.control_plane import (
    MIGRATIONS,
    SCHEMA_VERSION,
    ClaimConflict,
    ClaimNotFound,
    ControlPlaneError,
    ControlStore,
    DuplicateRecord,
    InvalidRunTransition,
    UnknownRecord,
    UnsupportedSchemaVersion,
)

BASE_SHA = "b" * 40
HEAD_SHA = "a" * 40
PROMPT_DIGEST = "d" * 64
ARTIFACT_SHA = "e" * 64
OTHER_ARTIFACT_SHA = "f" * 64


class RunTestCase(unittest.TestCase):
    """Shared fixture: a migrated store with a claimed work item."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="control-plane-runs-")
        self.addCleanup(self._temporary.cleanup)
        root = Path(self._temporary.name)
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        self.state_directory = root / "state"
        self.state_directory.mkdir()
        self.policy_directory = root / "policy"
        self.policy_directory.mkdir()
        write_policy_fixture(self.policy_directory)
        self.database_path = self.state_directory / "control.db"
        self.store = self.open_store()
        self.addCleanup(self.store.close)
        self.store.migrate()
        self.seed()
        self.claim = self.new_claim("wi-1", run_id="run-1")

    def open_store(self, **kwargs: object) -> ControlStore:
        return ControlStore(
            self.database_path,
            checkout_root=self.checkout,
            policy_root=self.policy_directory,
            **kwargs,  # type: ignore[arg-type]
        )

    def new_claim(self, work_item_id: str, *, run_id: str):
        return self.store.claim(
            work_item_id,
            run_id=run_id,
            base_sha=BASE_SHA,
            branch="codex/38-run-records",
            worktree=str(self.checkout),
            lease_seconds=600,
        )

    def add_ready_item(self, item_id: str) -> None:
        self.store.add_work_item(
            item_id,
            graph_id="graph-38",
            title=item_id,
            issue_class="agent-implementation",
        )
        self.store.transition_work_item(item_id, "READY")

    def seed(self) -> None:
        self.store.record_requirement(
            "req-38",
            title="E1 run records",
            contract_digest="c" * 64,
            version=3,
        )
        self.store.register_envelope(
            "env-38",
            requirement_id="req-38",
            version=2,
            risk_ceiling="R2",
            max_work_items=8,
            allowed_issue_classes=("agent-implementation",),
            closure_authority="human",
            closure_policies=(),
            budget={"rounds": 2},
        )
        self.store.freeze_envelope("env-38")
        self.store.create_work_graph(
            "graph-38", requirement_id="req-38", envelope_id="env-38", version=2
        )
        self.add_ready_item("wi-1")

    def start(
        self,
        run_id: str = "run-1",
        *,
        claim_id: object = "default",
        base_sha: str = BASE_SHA,
        permissions: tuple[str, ...] = ("read_files", "write_worktree", "run_tests"),
        **overrides: object,
    ):
        values = {
            "work_item_id": "wi-1",
            "agent_role": "implementation",
            "engine_name": "deepseek-harness",
            "engine_version": "0.1.0",
            "model_identity": "deepseek/deepseek-v4",
            "role_package_version": "reviewer-2026-11",
            "toolset_version": "tools-2026-11",
            "prompt_digest": PROMPT_DIGEST,
            "allowed_permissions": permissions,
            "base_sha": base_sha,
            "issue_ref": "Issue #38",
        }
        values.update(overrides)
        if claim_id == "default":
            claim_id = self.claim.id
        return self.store.start_run(run_id, claim_id=claim_id, **values)  # type: ignore[arg-type]

    def raw(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.database_path))
        self.addCleanup(connection.close)
        return connection

    def expire(self, claim_id: str) -> None:
        with self.raw() as connection:
            connection.execute(
                "UPDATE claims SET lease_expires_at = '2000-01-01T00:00:00+00:00'"
                " WHERE id = ?",
                (claim_id,),
            )


class MigrationTests(RunTestCase):
    def test_upgrades_a_v1_database_in_place_and_keeps_rows(self) -> None:
        legacy = self.state_directory / "legacy.db"
        old = ControlStore(
            legacy, checkout_root=self.checkout, migrations=MIGRATIONS[:1]
        )
        old.migrate()
        self.assertEqual(old.schema_version(), 1)
        old.record_requirement("req-old", title="old", contract_digest="c" * 64)
        old.close()
        upgraded = ControlStore(legacy, checkout_root=self.checkout)
        self.addCleanup(upgraded.close)
        self.assertEqual(upgraded.migrate(), SCHEMA_VERSION)
        self.assertEqual(upgraded.schema_version(), SCHEMA_VERSION)
        with sqlite3.connect(str(legacy)) as connection:
            versions = [
                row[0]
                for row in connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
            ]
            requirement = connection.execute(
                "SELECT title FROM requirements WHERE id = 'req-old'"
            ).fetchone()
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        self.assertEqual(versions, list(range(1, SCHEMA_VERSION + 1)))
        self.assertEqual(requirement[0], "old")
        self.assertTrue({"runs", "run_transitions", "run_artifacts"} <= tables)

    def test_v1_duplicate_claim_run_identities_still_migrate(self) -> None:
        """A run identity may hold claims on several work items, as before."""
        legacy = self.state_directory / "legacy-duplicates.db"
        old = ControlStore(
            legacy, checkout_root=self.checkout, migrations=MIGRATIONS[:1]
        )
        old.migrate()
        old.close()
        at = "2026-01-01T00:00:00+00:00"
        with sqlite3.connect(str(legacy)) as connection:
            connection.execute(
                "INSERT INTO requirements VALUES ('req-old', 1, 'old', ?, ?)",
                ("c" * 64, at),
            )
            connection.execute(
                "INSERT INTO envelopes (id, requirement_id, version, risk_ceiling,"
                " max_work_items, budget_json, allowed_issue_classes_json,"
                " closure_authority, closure_policies_json, frozen, created_at,"
                " frozen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "env-old",
                    "req-old",
                    1,
                    "R2",
                    8,
                    json.dumps({"rounds": 2}),
                    json.dumps(["agent-implementation"]),
                    "human",
                    "[]",
                    1,
                    at,
                    at,
                ),
            )
            connection.execute(
                "INSERT INTO work_graphs VALUES"
                " ('graph-old', 'req-old', 'env-old', 1, ?)",
                (at,),
            )
            for item in ("wi-a", "wi-b"):
                connection.execute(
                    "INSERT INTO work_items (id, graph_id, title, issue_class,"
                    " closure_authority, closure_policy, state, disposition,"
                    " updated_at) VALUES (?, 'graph-old', 'legacy',"
                    " 'agent-implementation', 'human', NULL, 'READY', NULL, ?)",
                    (item, at),
                )
            for claim_id, item in (("claim-a", "wi-a"), ("claim-b", "wi-b")):
                connection.execute(
                    "INSERT INTO claims (id, work_item_id, run_id, base_sha,"
                    " branch, worktree, state, lease_expires_at, created_at)"
                    " VALUES (?, ?, 'run-shared', ?, 'codex/x', 'wt', 'active',"
                    " '2099-01-01T00:00:00+00:00', ?)",
                    (claim_id, item, BASE_SHA, at),
                )
        upgraded = ControlStore(legacy, checkout_root=self.checkout)
        self.addCleanup(upgraded.close)
        self.assertEqual(upgraded.migrate(), SCHEMA_VERSION)
        with sqlite3.connect(str(legacy)) as connection:
            rows = connection.execute(
                "SELECT id, work_item_id FROM claims ORDER BY id"
            ).fetchall()
        # Two work items share one run identity, as they did in v1: the
        # migration adds no global run-identity uniqueness to claims.
        self.assertEqual(rows, [("claim-a", "wi-a"), ("claim-b", "wi-b")])

    def test_rejects_a_database_newer_than_the_code(self) -> None:
        newer = self.state_directory / "newer.db"
        ahead = ControlStore(
            newer,
            checkout_root=self.checkout,
            migrations=tuple(MIGRATIONS)
            + ((SCHEMA_VERSION + 1, ("CREATE TABLE later (id INTEGER PRIMARY KEY)",)),),
        )
        ahead.migrate()
        ahead.close()
        behind = ControlStore(newer, checkout_root=self.checkout)
        self.addCleanup(behind.close)
        with self.assertRaises(UnsupportedSchemaVersion):
            behind.migrate()
        self.assertEqual(behind.schema_version(), SCHEMA_VERSION + 1)

    def test_run_rows_stay_append_only(self) -> None:
        self.start()
        self.store.record_run_transition("run-1", state="implementing")
        self.store.record_run_artifact(
            "run-1", label="diff", kind="diff", sha256=ARTIFACT_SHA
        )
        self.store.finish_run("run-1", status="succeeded", head_sha=HEAD_SHA)
        with self.raw() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE runs SET status = 'failed' WHERE id = 'run-1'")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM runs WHERE id = 'run-1'")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT OR REPLACE INTO runs SELECT * FROM runs")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE run_transitions SET state = 'reviewing'")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM run_transitions")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE run_artifacts SET label = 'other'")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM run_artifacts")

    def test_the_schema_stayed_at_v2_until_the_d100_gate(self) -> None:
        """Issue #42 added no schema; Issue #77 added only the policy column."""
        self.assertEqual([version for version, _ in MIGRATIONS], [1, 2, 3])
        self.assertEqual(SCHEMA_VERSION, MIGRATIONS[-1][0])
        with self.raw() as connection:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(runs)")
            }
        self.assertIn("l2_policy_digest", columns)
        self.assertIn("head_sha", columns)

    def test_the_v2_schema_already_refuses_a_headless_success(self) -> None:
        """The v2 audit triggers, not a v3 rebuild, hold the run facts."""
        stamp = "2026-01-01T00:00:00+00:00"
        self.start()
        with self.raw() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO runs (id, requirement_id, requirement_version,"
                    " envelope_id, envelope_version, graph_id, graph_version,"
                    " work_item_id, issue_ref, claim_id, base_sha, agent_role,"
                    " engine_name, engine_version, model_identity,"
                    " role_package_version, toolset_version, prompt_digest,"
                    " allowed_permissions_json, status, head_sha, started_at,"
                    " finished_at)"
                    " SELECT 'run-headless', requirement_id, requirement_version,"
                    " envelope_id, envelope_version, graph_id, graph_version,"
                    " work_item_id, issue_ref, claim_id, base_sha, agent_role,"
                    " engine_name, engine_version, model_identity,"
                    " role_package_version, toolset_version, prompt_digest,"
                    " allowed_permissions_json, 'succeeded', NULL, started_at, ?"
                    " FROM runs WHERE id = 'run-1'",
                    (stamp,),
                )
            with self.assertRaises(sqlite3.IntegrityError) as raised:
                connection.execute(
                    "UPDATE runs SET status = 'succeeded', finished_at = ?"
                    " WHERE id = 'run-1'",
                    (stamp,),
                )
            self.assertIn("a succeeded run needs a head SHA", str(raised.exception))
            for column in (
                "model_identity",
                "role_package_version",
                "toolset_version",
            ):
                with self.subTest(column=column):
                    with self.assertRaises(sqlite3.IntegrityError) as raised:
                        connection.execute(
                            f"UPDATE runs SET {column} = 'rewritten'"
                            " WHERE id = 'run-1'"
                        )
                    self.assertIn(
                        "run identity columns are immutable", str(raised.exception)
                    )
            row = connection.execute(
                "SELECT status, head_sha, model_identity, role_package_version,"
                " toolset_version FROM runs WHERE id = 'run-1'"
            ).fetchone()
        self.assertEqual(row[0], "running")
        self.assertIsNone(row[1])
        self.assertEqual(
            row[2:], ("deepseek/deepseek-v4", "reviewer-2026-11", "tools-2026-11")
        )

    def test_append_only_guards_survive_raw_sql(self) -> None:
        stamp = "2026-01-01T00:00:00+00:00"
        self.start()
        self.store.record_run_artifact(
            "run-1", label="diff", kind="diff", sha256=ARTIFACT_SHA
        )
        with self.raw() as connection:
            connection.execute(
                "INSERT INTO run_transitions (run_id, seq, state, detail, at)"
                " VALUES ('run-1', 2, 'implementing', NULL, ?)",
                (stamp,),
            )
            for values in (
                ("run-1", 1, "implementing"),
                ("run-1", 4, "validating"),
                ("run-1", 3, "started"),
            ):
                with self.subTest(values):
                    with self.assertRaises(sqlite3.IntegrityError):
                        connection.execute(
                            "INSERT INTO run_transitions"
                            " (run_id, seq, state, detail, at)"
                            " VALUES (?, ?, ?, NULL, ?)",
                            values + (stamp,),
                        )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT OR REPLACE INTO run_transitions"
                    " SELECT * FROM run_transitions"
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO run_artifacts"
                    " (run_id, label, kind, sha256, created_at)"
                    " VALUES ('run-1', 'diff', 'diff', ?, ?)",
                    (ARTIFACT_SHA, stamp),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT OR REPLACE INTO run_artifacts"
                    " SELECT * FROM run_artifacts"
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO runs (id, requirement_id, requirement_version,"
                    " envelope_id, envelope_version, graph_id, graph_version,"
                    " work_item_id, issue_ref, claim_id, base_sha, agent_role,"
                    " engine_name, engine_version, model_identity,"
                    " role_package_version, toolset_version, prompt_digest,"
                    " allowed_permissions_json, status, head_sha, started_at,"
                    " finished_at)"
                    " SELECT 'run-terminal', requirement_id, requirement_version,"
                    " envelope_id, envelope_version, graph_id, graph_version,"
                    " work_item_id, issue_ref, claim_id, base_sha, agent_role,"
                    " engine_name, engine_version, model_identity,"
                    " role_package_version, toolset_version, prompt_digest,"
                    " allowed_permissions_json, 'succeeded', ?, started_at,"
                    " finished_at"
                    " FROM runs WHERE id = 'run-1'",
                    (HEAD_SHA,),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT OR REPLACE INTO runs SELECT * FROM runs")

        self.store.finish_run("run-1", status="succeeded", head_sha=HEAD_SHA)
        with self.raw() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE runs SET status = 'failed' WHERE id = 'run-1'")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM runs WHERE id = 'run-1'")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT OR REPLACE INTO runs SELECT * FROM runs")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO run_artifacts"
                    " (run_id, label, kind, sha256, created_at)"
                    " VALUES ('run-1', 'late', 'report', ?, ?)",
                    (OTHER_ARTIFACT_SHA, stamp),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO run_budgets"
                    " (run_id, kind, limit_amount, consumed, captured_at)"
                    " VALUES ('run-1', 'rounds', 2, 0, ?)",
                    (stamp,),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT OR REPLACE INTO run_budgets SELECT * FROM run_budgets"
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE run_budgets SET consumed = 1")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM run_budgets")


class StartRunTests(RunTestCase):
    def test_records_versions_and_identities_from_the_database(self) -> None:
        run = self.start()
        self.assertEqual(run.requirement_version, 3)
        self.assertEqual(run.envelope_version, 2)
        self.assertEqual(run.graph_version, 2)
        self.assertEqual(run.work_item_id, "wi-1")
        self.assertEqual(run.issue_ref, "Issue #38")
        self.assertEqual(run.claim_id, self.claim.id)
        self.assertEqual(run.base_sha, BASE_SHA)
        self.assertEqual(run.allowed_permissions, ("read_files", "write_worktree", "run_tests"))
        self.assertEqual(run.status, "running")
        self.assertIsNone(run.head_sha)
        self.assertIsNone(run.finished_at)
        detail = self.store.run_record("run-1")
        self.assertEqual([item.seq for item in detail.transitions], [1])
        self.assertEqual(detail.transitions[0].state, "started")
        self.assertEqual(self.store.runs_for_work_item("wi-1"), (run,))

    def test_claim_must_be_active_and_match_the_work_item_and_base(self) -> None:
        with self.assertRaises(ClaimNotFound):
            self.start("run-x", claim_id="missing")
        self.add_ready_item("wi-2")
        other = self.new_claim("wi-2", run_id="run-2")
        with self.assertRaises(ClaimConflict):
            self.start("run-3", claim_id=other.id)
        with self.assertRaises(ClaimConflict):
            self.start("run-y", base_sha="c" * 40)
        with self.raw() as connection:
            connection.execute(
                "UPDATE claims SET state = 'expired' WHERE id = ?", (self.claim.id,)
            )
        with self.assertRaises(ClaimConflict):
            self.start()
        self.assertEqual(self.store.runs_for_work_item("wi-1"), ())

    def test_a_claim_cannot_start_a_different_run_identity(self) -> None:
        """A second run cannot borrow another run's claim to write a run row."""
        self.start()
        before = self.store.event_count()
        with self.assertRaises(ClaimConflict):
            self.start("run-2", claim_id=self.claim.id)
        self.assertEqual(
            [item.id for item in self.store.runs_for_work_item("wi-1")], ["run-1"]
        )
        with self.raw() as connection:
            transitions = connection.execute(
                "SELECT COUNT(*) FROM run_transitions WHERE run_id = 'run-2'"
            ).fetchone()[0]
            started = connection.execute(
                "SELECT COUNT(*) FROM events WHERE kind = 'run.started'"
                " AND subject = 'run:run-2'"
            ).fetchone()[0]
        self.assertEqual((transitions, started), (0, 0))
        self.assertEqual(self.store.event_count(), before)

    def test_rejects_invalid_identity_fields(self) -> None:
        bad = (
            {"base_sha": "HEAD"},
            {"base_sha": "B" * 40},
            {"prompt_digest": "d" * 63},
            {"allowed_permissions": ("read_files", "sudo")},
            {"allowed_permissions": ("none", "read_files")},
            {"allowed_permissions": ()},
            {"engine_name": "sk-live-abcdefgh"},
            {"engine_version": "ghp_" + "a" * 30},
            {"agent_role": "xoxb-1234567890-abcdef"},
            {"issue_ref": "AKIA" + "B" * 16},
        )
        for override in bad:
            with self.subTest(override=override):
                with self.assertRaises(ControlPlaneError):
                    self.start("run-bad", **override)
        self.assertEqual(self.store.runs_for_work_item("wi-1"), ())

    def test_registration_entry_points_refuse_secret_shaped_identities(self) -> None:
        secret = "ghp_" + "a" * 30
        before = self.store.event_count()
        with self.assertRaises(ControlPlaneError):
            self.store.record_requirement(secret, title="x", contract_digest="c" * 64)
        with self.assertRaises(ControlPlaneError):
            self.store.register_envelope(
                secret,
                requirement_id="req-38",
                risk_ceiling="R2",
                max_work_items=1,
                allowed_issue_classes=("agent-implementation",),
                closure_authority="human",
            )
        with self.assertRaises(ControlPlaneError):
            self.store.register_envelope(
                "env-x",
                requirement_id="req-38",
                risk_ceiling="R2",
                max_work_items=1,
                allowed_issue_classes=("agent-implementation",),
                closure_authority="human",
                budget={secret: 1},
            )
        with self.assertRaises(ControlPlaneError):
            self.store.increment_budget("env-38", run_id="run-1", kind=secret, amount=1)
        self.assertEqual(self.store.event_count(), before)

    def test_a_legacy_secret_shaped_identity_cannot_enter_a_run(self) -> None:
        secret = "ghp_" + "a" * 30
        raw = self.raw()
        raw.execute("PRAGMA foreign_keys = OFF")
        raw.execute("UPDATE requirements SET id = ? WHERE id = 'req-38'", (secret,))
        raw.execute(
            "UPDATE work_graphs SET requirement_id = ? WHERE id = 'graph-38'",
            (secret,),
        )
        raw.commit()
        with self.assertRaises(ControlPlaneError):
            self.start()
        self.assertEqual(self.store.runs_for_work_item("wi-1"), ())

    def test_unknown_work_item_and_duplicate_run_are_rejected(self) -> None:
        with self.assertRaises(UnknownRecord):
            self.start(work_item_id="missing")
        self.start()
        with self.assertRaises(DuplicateRecord):
            self.start()

    def test_a_claimless_run_is_recorded_as_a_factual_run(self) -> None:
        run = self.start(claim_id=None)
        self.assertIsNone(run.claim_id)
        self.assertEqual(run.status, "running")


class TransitionTests(RunTestCase):
    def test_transitions_are_sequential_and_stop_after_finish(self) -> None:
        self.start()
        second = self.store.record_run_transition(
            "run-1", state="implementing", detail="editing files"
        )
        third = self.store.record_run_transition("run-1", state="validating")
        self.assertEqual((second.seq, third.seq), (2, 3))
        self.store.finish_run("run-1", status="failed")
        with self.assertRaises(InvalidRunTransition):
            self.store.record_run_transition("run-1", state="reviewing")
        with self.assertRaises(InvalidRunTransition):
            self.store.record_run_transition("run-1", state="unknown")

    def test_phases_must_strictly_advance(self) -> None:
        self.start()
        skipped = self.store.record_run_transition("run-1", state="validating")
        self.assertEqual(skipped.seq, 2)
        for state in ("implementing", "validating", "started"):
            with self.assertRaises(InvalidRunTransition):
                self.store.record_run_transition("run-1", state=state)
        advanced = self.store.record_run_transition("run-1", state="handing_off")
        self.assertEqual(advanced.seq, 3)
        self.assertEqual(
            [item.state for item in self.store.run_record("run-1").transitions],
            ["started", "validating", "handing_off"],
        )

    def test_concurrent_transitions_keep_unique_sequential_numbers(self) -> None:
        self.start()
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def append() -> None:
            # SQLite connections are thread-affine: open one per thread.
            store = self.open_store(timeout_seconds=10.0)
            try:
                barrier.wait(timeout=10)
                store.record_run_transition("run-1", state="implementing")
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)
            finally:
                store.close()

        threads = [threading.Thread(target=append) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], InvalidRunTransition)
        detail = self.store.run_record("run-1")
        self.assertEqual([item.seq for item in detail.transitions], [1, 2])

    def test_transition_detail_must_not_carry_secrets(self) -> None:
        self.start()
        with self.assertRaises(ControlPlaneError):
            self.store.record_run_transition(
                "run-1", state="implementing", detail="token ghp_" + "a" * 30
            )


class FinishRunTests(RunTestCase):
    def test_success_requires_a_head_sha(self) -> None:
        self.start()
        with self.assertRaises(ControlPlaneError):
            self.store.finish_run("run-1", status="succeeded")
        with self.assertRaises(ControlPlaneError):
            self.store.finish_run("run-1", status="succeeded", head_sha="HEAD")
        finished = self.store.finish_run("run-1", status="succeeded", head_sha=HEAD_SHA)
        self.assertEqual(finished.status, "succeeded")
        self.assertEqual(finished.head_sha, HEAD_SHA)
        self.assertIsNotNone(finished.finished_at)

    def test_every_terminal_status_is_accepted_once(self) -> None:
        for index, status in enumerate(
            ("succeeded", "failed", "cancelled", "timed_out", "crashed", "partial")
        ):
            with self.subTest(status=status):
                run_id = f"run-{index}"
                item_id = f"wi-status-{index}"
                self.add_ready_item(item_id)
                claim = self.new_claim(item_id, run_id=run_id)
                head = HEAD_SHA if status == "succeeded" else None
                self.start(run_id, claim_id=claim.id, work_item_id=item_id)
                self.store.finish_run(run_id, status=status, head_sha=head)
                with self.assertRaises(InvalidRunTransition):
                    self.store.finish_run(run_id, status="failed")

    def test_finish_captures_a_passive_budget_snapshot(self) -> None:
        self.start()
        self.store.increment_budget("env-38", run_id="run-1", kind="rounds", amount=1)
        self.store.finish_run("run-1", status="succeeded", head_sha=HEAD_SHA)
        budgets = self.store.run_record("run-1").budgets
        self.assertEqual(
            [(item.kind, item.limit_amount, item.consumed) for item in budgets],
            [("rounds", 2, 1)],
        )
        with self.raw() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE run_budgets SET consumed = 0")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO run_budgets"
                    " (run_id, kind, limit_amount, consumed, captured_at)"
                    " VALUES ('run-1', 'rounds', 2, 1, '2026-01-01T00:00:00+00:00')"
                )


class ArtifactTests(RunTestCase):
    def test_artifacts_are_idempotent_per_label_and_hash(self) -> None:
        self.start()
        recorded = self.store.record_run_artifact(
            "run-1", label="diff", kind="diff", sha256=ARTIFACT_SHA
        )
        replayed = self.store.record_run_artifact(
            "run-1", label="diff", kind="diff", sha256=ARTIFACT_SHA
        )
        self.assertEqual(replayed, recorded)
        second = self.store.record_run_artifact(
            "run-1", label="diff", kind="patch", sha256=OTHER_ARTIFACT_SHA
        )
        self.assertNotEqual(second.id, recorded.id)
        with self.assertRaises(ControlPlaneError):
            self.store.record_run_artifact(
                "run-1", label="diff", kind="report", sha256=ARTIFACT_SHA
            )
        self.assertEqual(
            [item.sha256 for item in self.store.run_record("run-1").artifacts],
            [ARTIFACT_SHA, OTHER_ARTIFACT_SHA],
        )

    def test_artifacts_validate_kind_and_hash(self) -> None:
        self.start()
        with self.assertRaises(ControlPlaneError):
            self.store.record_run_artifact(
                "run-1", label="diff", kind="unknown", sha256=ARTIFACT_SHA
            )
        with self.assertRaises(ControlPlaneError):
            self.store.record_run_artifact(
                "run-1", label="diff", kind="diff", sha256="short"
            )
        with self.assertRaises(ControlPlaneError):
            self.store.record_run_artifact(
                "run-1", label="diff", kind="diff", sha256=ARTIFACT_SHA.upper()
            )

    def test_a_finished_run_freezes_its_artifacts(self) -> None:
        self.start()
        self.store.finish_run("run-1", status="failed")
        with self.assertRaises(InvalidRunTransition):
            self.store.record_run_artifact(
                "run-1", label="diff", kind="diff", sha256=ARTIFACT_SHA
            )


class TrimRegressionTests(RunTestCase):
    """The trim restores a357ede authority semantics around the run record."""

    def test_take_over_does_not_terminate_the_previous_run(self) -> None:
        self.start()
        self.store.record_run_transition("run-1", state="implementing")
        before = self.store.run_record("run-1")
        self.expire(self.claim.id)
        successor = self.store.take_over(
            self.claim.id,
            run_id="run-2",
            base_sha=BASE_SHA,
            branch="codex/38-run-records",
            worktree=str(self.checkout),
            lease_seconds=600,
        )
        after = self.store.run_record("run-1")
        self.assertEqual(after.run.status, "running")
        self.assertIsNone(after.run.finished_at)
        self.assertEqual(after.run, before.run)
        self.assertEqual(after.transitions, before.transitions)
        self.assertEqual(after.artifacts, ())
        with self.raw() as connection:
            finished = connection.execute(
                "SELECT COUNT(*) FROM events WHERE kind = 'run.finished'"
                " AND subject = 'run:run-1'"
            ).fetchone()[0]
        self.assertEqual(finished, 0)
        # The takeover records only itself: no successor run exists yet, and
        # the previous run stays open until it is finished on its own.
        self.assertEqual(
            [item.id for item in self.store.runs_for_work_item("wi-1")], ["run-1"]
        )
        self.start("run-2", claim_id=successor.id)
        self.assertEqual(self.store.run_record("run-2").run.status, "running")
        self.assertEqual(
            [item.id for item in self.store.runs_for_work_item("wi-1")],
            ["run-1", "run-2"],
        )

    def test_a_run_identity_may_hold_claims_on_several_work_items(self) -> None:
        self.add_ready_item("wi-2")
        self.claim = self.new_claim("wi-2", run_id="run-1")
        self.assertEqual(self.claim.run_id, "run-1")
        with self.raw() as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM claims WHERE run_id = 'run-1'"
            ).fetchone()[0]
        self.assertEqual(count, 2)

    def test_a_factual_run_identity_can_still_be_claimed(self) -> None:
        self.start("run-fact", claim_id=None)
        self.add_ready_item("wi-2")
        claim = self.new_claim("wi-2", run_id="run-fact")
        self.assertEqual(claim.run_id, "run-fact")

    def test_an_expired_claim_keeps_its_budget_authority(self) -> None:
        self.expire(self.claim.id)
        used = self.store.increment_budget(
            "env-38", run_id="run-1", kind="rounds", amount=1
        )
        self.assertEqual(used, 1)

    def test_budget_counters_are_not_bound_to_a_run_envelope(self) -> None:
        self.store.register_envelope(
            "env-other",
            requirement_id="req-38",
            version=1,
            risk_ceiling="R2",
            max_work_items=1,
            allowed_issue_classes=("agent-implementation",),
            closure_authority="human",
            budget={"rounds": 3},
        )
        self.store.freeze_envelope("env-other")
        self.start()
        used = self.store.increment_budget(
            "env-other", run_id="run-1", kind="rounds", amount=1
        )
        self.assertEqual(used, 1)
        self.assertEqual(
            self.store.budget_used("env-38", run_id="run-1", kind="rounds"), 0
        )

    def test_permissions_are_recorded_not_delegated(self) -> None:
        run = self.start(
            permissions=("read_files", "write_worktree", "run_tests", "run_git", "network")
        )
        self.assertEqual(
            run.allowed_permissions,
            ("read_files", "write_worktree", "run_tests", "run_git", "network"),
        )


if __name__ == "__main__":
    unittest.main()
