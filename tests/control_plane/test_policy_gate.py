"""The D-100 startup gate: runs carry the L2 policy they were started under (Issue #77)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.policy_support import (
    L2_PATHS,
    bundle_digest,
    edit_policy_file,
    read_entries,
    rewrite_bundle,
    write_lock,
    write_policy_fixture,
)
from groundwork.control_plane import ControlStore, PolicyGateRejected
from groundwork.control_plane.policy_gate import (
    PolicySnapshot,
    load_policy_digest,
    read_policy_snapshot,
)

ROOT = Path(__file__).resolve().parents[2]
BASE_SHA = "b" * 40


class PolicyGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="policy-gate-")
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.policy = self.root / "policy"
        self.policy.mkdir()
        self.digest = write_policy_fixture(self.policy)

    def test_a_sealed_bundle_is_accepted(self) -> None:
        snapshot = read_policy_snapshot(self.policy)
        self.assertIsInstance(snapshot, PolicySnapshot)
        self.assertEqual(snapshot.accepted_by, "sealed")
        self.assertEqual(snapshot.accepted_digest, self.digest)
        self.assertEqual(len(snapshot.files), len(L2_PATHS))

    def test_a_registered_pending_digest_is_accepted(self) -> None:
        edit_policy_file(self.policy, L2_PATHS[0], "next L2 content\n")
        next_digest = rewrite_bundle(self.policy, read_entries(self.policy))
        write_lock(self.policy, self.digest, pending=next_digest)
        snapshot = read_policy_snapshot(self.policy)
        self.assertEqual(snapshot.accepted_by, "pending")
        self.assertEqual(snapshot.accepted_digest, next_digest)
        self.assertEqual(snapshot.sealed_digest, self.digest)

    def test_a_pending_block_without_decision_refs_is_refused(self) -> None:
        edit_policy_file(self.policy, L2_PATHS[0], "next L2 content\n")
        next_digest = rewrite_bundle(self.policy, read_entries(self.policy))
        write_lock(self.policy, self.digest, pending=next_digest)
        lock_path = self.policy / ".agents/policy/l2-policy.lock.json"
        lock = json.loads(lock_path.read_text())
        lock["pending"]["decision_refs"] = []
        lock_path.write_text(json.dumps(lock))
        with self.assertRaises(PolicyGateRejected) as raised:
            read_policy_snapshot(self.policy)
        self.assertIn("decision_refs", str(raised.exception))

    def test_an_unregistered_change_is_refused(self) -> None:
        edit_policy_file(self.policy, L2_PATHS[0], "unregistered\n")
        rewrite_bundle(self.policy, read_entries(self.policy))
        with self.assertRaises(PolicyGateRejected) as raised:
            read_policy_snapshot(self.policy)
        self.assertIn("neither sealed", str(raised.exception))

    def test_a_bundle_that_drops_an_l2_file_is_refused(self) -> None:
        entries = read_entries(self.policy)
        entries.pop(L2_PATHS[-1])
        digest = rewrite_bundle(self.policy, entries)
        write_lock(self.policy, digest)
        with self.assertRaises(PolicyGateRejected):
            read_policy_snapshot(self.policy)

    def test_an_unknown_bundle_key_is_refused(self) -> None:
        bundle = json.loads(
            (self.policy / ".agents/policy/l2-policy.bundle.json").read_text()
        )
        bundle["extra"] = True
        (self.policy / ".agents/policy/l2-policy.bundle.json").write_text(
            json.dumps(bundle)
        )
        with self.assertRaises(PolicyGateRejected):
            read_policy_snapshot(self.policy)

    def test_a_boolean_schema_version_is_refused(self) -> None:
        bundle = json.loads(
            (self.policy / ".agents/policy/l2-policy.bundle.json").read_text()
        )
        bundle["schema_version"] = True
        (self.policy / ".agents/policy/l2-policy.bundle.json").write_text(
            json.dumps(bundle)
        )
        with self.assertRaises(PolicyGateRejected):
            read_policy_snapshot(self.policy)

    def test_a_float_schema_version_is_refused(self) -> None:
        bundle_path = self.policy / ".agents/policy/l2-policy.bundle.json"
        bundle = json.loads(bundle_path.read_text())
        bundle["schema_version"] = 1.0
        bundle_path.write_text(json.dumps(bundle))
        with self.assertRaises(PolicyGateRejected):
            read_policy_snapshot(self.policy)

    def test_a_float_lock_schema_version_is_refused(self) -> None:
        lock_path = self.policy / ".agents/policy/l2-policy.lock.json"
        lock = json.loads(lock_path.read_text())
        lock["schema_version"] = 2.0
        lock_path.write_text(json.dumps(lock))
        with self.assertRaises(PolicyGateRejected):
            read_policy_snapshot(self.policy)

    def test_a_traversing_bundle_path_is_refused(self) -> None:
        entries = read_entries(self.policy)
        entries["../escape"] = entries.pop(L2_PATHS[0])
        digest = rewrite_bundle(self.policy, entries)
        write_lock(self.policy, digest)
        with self.assertRaises(PolicyGateRejected):
            read_policy_snapshot(self.policy)

    def test_a_missing_bundle_is_refused(self) -> None:
        (self.policy / ".agents/policy/l2-policy.bundle.json").unlink()
        with self.assertRaises(PolicyGateRejected):
            read_policy_snapshot(self.policy)

    def test_the_gate_digest_matches_the_policy_checker(self) -> None:
        # Cross-check: the store's own digest must equal the script's output so
        # the two implementations cannot drift apart.
        completed = subprocess.run(
            [
                "python3",
                "-B",
                str(ROOT / ".agents/skills/deliver-change/scripts/check_l2_policy.py"),
                "--print-digest",
                "--json",
            ],
            check=True,
            capture_output=True,
            cwd=str(ROOT),
            text=True,
        )
        reported = json.loads(completed.stdout)["l2_policy_digest"]
        self.assertEqual(load_policy_digest(ROOT), reported)


class StartRunGateTests(unittest.TestCase):
    """start_run must record the accepted digest and refuse an unacceptable tree."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="policy-gate-run-")
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.policy = self.root / "policy"
        self.policy.mkdir()
        self.digest = write_policy_fixture(self.policy)
        self.database = self.root / "control.db"
        self.store = ControlStore(
            self.database, checkout_root=self.checkout, policy_root=self.policy
        )
        self.addCleanup(self.store.close)
        self.store.migrate()
        self.seed()

    def seed(self) -> None:
        self.store.record_requirement(
            "req-77", title="D-100 gate", contract_digest="c" * 64
        )
        self.store.register_envelope(
            "env-77",
            requirement_id="req-77",
            risk_ceiling="R2",
            max_work_items=8,
            allowed_issue_classes=("agent-implementation",),
            closure_authority="human",
            closure_policies=(),
            budget={"rounds": 2},
        )
        self.store.freeze_envelope("env-77")
        self.store.create_work_graph(
            "graph-77", requirement_id="req-77", envelope_id="env-77"
        )
        self.store.add_work_item(
            "wi-1", graph_id="graph-77", title="wi-1", issue_class="agent-implementation"
        )
        self.store.transition_work_item("wi-1", "READY")
        self.claim = self.store.claim(
            "wi-1",
            run_id="run-1",
            base_sha=BASE_SHA,
            branch="codex/77-l2-enforcement",
            worktree=str(self.checkout),
            lease_seconds=600,
        )

    def start(self, run_id: str = "run-1"):
        return self.store.start_run(
            run_id,
            work_item_id="wi-1",
            claim_id=self.claim.id,
            agent_role="implementation",
            engine_name="deepseek-harness",
            engine_version="0.1.0",
            model_identity="deepseek/deepseek-v4",
            role_package_version="reviewer-2026-11",
            toolset_version="tools-2026-11",
            prompt_digest="d" * 64,
            allowed_permissions=("read_files", "write_worktree", "run_tests"),
            base_sha=BASE_SHA,
        )

    def test_a_run_records_the_accepted_policy_digest(self) -> None:
        run = self.start()
        self.assertEqual(run.l2_policy_digest, self.digest)
        replay = self.store.run_record("run-1").run
        self.assertEqual(replay.l2_policy_digest, self.digest)
        events = [
            event
            for event in self.store.events()
            if event["kind"] == "run.started" and event["subject"] == "run:run-1"
        ]
        self.assertEqual(events[0]["payload"]["l2_policy_digest"], self.digest)
        self.assertEqual(events[0]["payload"]["l2_policy_accepted_by"], "sealed")
        self.assertEqual(events[0]["payload"]["l2_policy_source"], "detached")

    def test_a_detached_root_cannot_mask_a_checkout_with_its_own_policy(self) -> None:
        write_policy_fixture(self.checkout)
        with self.assertRaises(PolicyGateRejected) as raised:
            self.start()
        self.assertIn("detached policy root", str(raised.exception))

    def test_a_detached_root_is_refused_when_only_l2_files_remain(self) -> None:
        # Dropping the bundle must not be enough to enter detached mode.
        (self.checkout / L2_PATHS[0]).write_text("# leftovers\n", encoding="utf-8")
        with self.assertRaises(PolicyGateRejected) as raised:
            self.start()
        self.assertIn("L2 policy evidence", str(raised.exception))

    def test_the_checkout_bundle_governs_when_no_root_is_detached(self) -> None:
        write_policy_fixture(self.checkout)
        store = ControlStore(self.root / "checkout.db", checkout_root=self.checkout)
        self.addCleanup(store.close)
        snapshot = store._accepted_policy()
        self.assertEqual(snapshot.accepted_digest, self.digest)
        self.assertEqual(store._policy_source(), "checkout")

    def test_an_unacceptable_policy_writes_no_rows(self) -> None:
        edit_policy_file(self.policy, L2_PATHS[1], "tampered\n")
        with self.assertRaises(PolicyGateRejected):
            self.start()
        with sqlite3.connect(str(self.database)) as connection:
            rows = connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
            transitions = connection.execute(
                "SELECT COUNT(*) FROM run_transitions"
            ).fetchone()[0]
        self.assertEqual(rows, 0)
        self.assertEqual(transitions, 0)

    def test_a_digest_is_immutable_once_recorded(self) -> None:
        self.start()
        with sqlite3.connect(str(self.database)) as connection:
            with self.assertRaises(sqlite3.IntegrityError) as raised:
                connection.execute(
                    "UPDATE runs SET l2_policy_digest = ? WHERE id = 'run-1'",
                    ("0" * 64,),
                )
        self.assertIn("immutable", str(raised.exception))

    def test_a_policy_digest_must_be_lowercase_hex(self) -> None:
        self.start()
        with sqlite3.connect(str(self.database)) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO runs (id, requirement_id, requirement_version,"
                    " envelope_id, envelope_version, graph_id, graph_version,"
                    " work_item_id, agent_role, engine_name, engine_version,"
                    " model_identity, role_package_version, toolset_version,"
                    " prompt_digest, allowed_permissions_json, status, started_at,"
                    " l2_policy_digest)"
                    " SELECT 'run-x', requirement_id, requirement_version,"
                    " envelope_id, envelope_version, graph_id, graph_version,"
                    " work_item_id, agent_role, engine_name, engine_version,"
                    " model_identity, role_package_version, toolset_version,"
                    " prompt_digest, allowed_permissions_json, 'running',"
                    " '2026-01-01T00:00:00+00:00', 'NOT-A-DIGEST'"
                    " FROM runs WHERE id = 'run-1'"
                )


class LegacyRunTests(unittest.TestCase):
    """Runs recorded before schema 3 keep a NULL digest and stay readable."""

    def test_a_legacy_run_row_survives_the_upgrade(self) -> None:
        from groundwork.control_plane import MIGRATIONS

        with tempfile.TemporaryDirectory(prefix="policy-gate-legacy-") as temporary:
            root = Path(temporary)
            checkout = root / "checkout"
            checkout.mkdir()
            policy = root / "policy"
            policy.mkdir()
            write_policy_fixture(policy)
            database = root / "control.db"
            legacy = ControlStore(
                database,
                checkout_root=checkout,
                policy_root=policy,
                migrations=MIGRATIONS[:2],
            )
            self.addCleanup(legacy.close)
            legacy.migrate()
            legacy.record_requirement(
                "req-old", title="legacy", contract_digest="c" * 64
            )
            legacy.register_envelope(
                "env-old",
                requirement_id="req-old",
                risk_ceiling="R1",
                max_work_items=4,
                allowed_issue_classes=("agent-implementation",),
                closure_authority="human",
                closure_policies=(),
                budget={"rounds": 2},
            )
            legacy.freeze_envelope("env-old")
            legacy.create_work_graph(
                "graph-old", requirement_id="req-old", envelope_id="env-old"
            )
            legacy.add_work_item(
                "wi-old",
                graph_id="graph-old",
                title="wi-old",
                issue_class="agent-implementation",
            )
            legacy.transition_work_item("wi-old", "READY")
            claim = legacy.claim(
                "wi-old",
                run_id="run-old",
                base_sha=BASE_SHA,
                branch="codex/old",
                worktree=str(checkout),
                lease_seconds=600,
            )
            legacy.start_run(
                "run-old",
                work_item_id="wi-old",
                claim_id=claim.id,
                agent_role="implementation",
                engine_name="deepseek-harness",
                engine_version="0.1.0",
                model_identity="deepseek/deepseek-v4",
                role_package_version="reviewer-2026-11",
                toolset_version="tools-2026-11",
                prompt_digest="d" * 64,
                allowed_permissions=("read_files",),
                base_sha=BASE_SHA,
            )
            legacy.close()
            upgraded = ControlStore(database, checkout_root=checkout, policy_root=policy)
            self.addCleanup(upgraded.close)
            upgraded.migrate()
            kept = upgraded.run_record("run-old").run
            self.assertIsNone(kept.l2_policy_digest)
            self.assertEqual(kept.status, "running")


if __name__ == "__main__":
    unittest.main()
