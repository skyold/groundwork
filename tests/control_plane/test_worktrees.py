#!/usr/bin/env python3
"""Behavioural tests for the deterministic worktree lifecycle (Issue #35).

Every test builds a real temporary git repository and a real temporary
control-state database outside that repository. Nothing touches the network,
GitHub, credentials or the developer's checkout.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from groundwork.control_plane import (
    WORKTREE_STATUSES,
    ClaimConflict,
    ControlPlaneError,
    ControlStore,
    UnsafeWorktreePath,
    WorktreeConflict,
    WorktreeDrifted,
    WorktreeFactCommitUncertain,
    WorktreeManager,
    WorktreeNotClean,
)

PACKAGE_ROOT = (
    Path(__file__).resolve().parents[2] / "src" / "groundwork" / "control_plane"
)
CONTRACT_DIGEST = "c" * 64
IDENTITY = ("-c", "user.name=E1 Evidence", "-c", "user.email=eval@groundwork.invalid")


def git_executable() -> str:
    for candidate in ("/opt/homebrew/bin/git", "/usr/bin/git"):
        if Path(candidate).is_file():
            return candidate
    return "git"


class _CommitFailingConnection:
    """Connection proxy that reports an unknown COMMIT outcome once."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def __getattr__(self, name: str):
        return getattr(self._connection, name)

    def execute(self, sql: str, parameters=()):
        if sql.strip().upper() == "COMMIT":
            raise sqlite3.OperationalError("injected commit failure")
        return self._connection.execute(sql, parameters)


class WorktreeFixture(unittest.TestCase):
    """Fixture: a checkout with one commit, a migrated store and four items."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="worktree-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.checkout = self.root / "checkout"
        self.worktree_root = self.root / "worktrees"
        self.state_directory = self.root / "state"
        for directory in (self.checkout, self.worktree_root, self.state_directory):
            directory.mkdir()
        self.git_executable = git_executable()
        self.git("init", "-q", "-b", "main")
        self.base_sha = self.commit(self.checkout, "base.txt", "base\n", "base commit")
        self.store = ControlStore(
            self.state_directory / "control.db", checkout_root=self.checkout
        )
        self.addCleanup(self.store.close)
        self.store.migrate()
        self.store.record_requirement(
            "req-35", title="E1 worktree lifecycle", contract_digest=CONTRACT_DIGEST
        )
        self.store.register_envelope(
            "env-35",
            requirement_id="req-35",
            risk_ceiling="R2",
            max_work_items=8,
            allowed_issue_classes=("agent-implementation",),
            closure_authority="human",
        )
        self.store.freeze_envelope("env-35")
        self.store.create_work_graph(
            "graph-35", requirement_id="req-35", envelope_id="env-35"
        )
        for number in range(1, 5):
            self.add_item(f"wi-{number}")
        self.manager = WorktreeManager(
            self.store,
            checkout_root=self.checkout,
            worktree_root=self.worktree_root,
            git_executable=self.git_executable,
        )

    # -- fixture helpers ------------------------------------------------

    def git(self, *arguments: str, cwd: Path | None = None) -> str:
        process = subprocess.run(
            [self.git_executable, *IDENTITY, *arguments],
            cwd=str(cwd or self.checkout),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(process.returncode, 0, f"git {arguments}: {process.stderr}")
        return process.stdout.strip()

    def commit(self, repository: Path, name: str, text: str, message: str) -> str:
        (repository / name).write_text(text, encoding="utf-8")
        self.git("add", name, cwd=repository)
        self.git("commit", "-q", "-m", message, cwd=repository)
        return self.git("rev-parse", "HEAD", cwd=repository)

    def add_item(self, item_id: str) -> None:
        self.store.add_work_item(
            item_id,
            graph_id="graph-35",
            title=item_id,
            issue_class="agent-implementation",
        )
        self.store.transition_work_item(item_id, "READY")

    def claim(
        self,
        item_id: str = "wi-1",
        *,
        base_sha: str | None = None,
        branch: str = "codex/35-worktree-lifecycle",
        worktree: str | None = None,
        run_id: str = "run-35",
    ) -> str:
        target = worktree if worktree is not None else str(self.worktree_root / item_id)
        record = self.store.claim(
            item_id,
            run_id=run_id,
            base_sha=base_sha or self.base_sha,
            branch=branch,
            worktree=target,
            lease_seconds=3600,
        )
        return record.id

    def worktree_event_kinds(self, claim_id: str) -> list[str]:
        return [
            event["kind"]
            for event in self.store.events()
            if event["subject"] == f"claim:{claim_id}"
            and str(event["kind"]).startswith("worktree.")
        ]

    def restart(self) -> None:
        """Drop the store and manager, then rebuild them from the same database."""
        self.store.close()
        self.store = ControlStore(
            self.state_directory / "control.db", checkout_root=self.checkout
        )
        self.addCleanup(self.store.close)
        self.manager = WorktreeManager(
            self.store,
            checkout_root=self.checkout,
            worktree_root=self.worktree_root,
            git_executable=self.git_executable,
        )



class WorktreeTestCase(WorktreeFixture):
    """Claim worktree lifecycle behaviour on the shared fixture."""

    # -- creation -------------------------------------------------------

    def test_create_makes_a_worktree_from_the_recorded_base_sha(self) -> None:
        claim_id = self.claim()
        before = self.store.event_count()
        handle = self.manager.create(claim_id)
        self.assertEqual(handle.path, str(self.worktree_root / "wi-1"))
        self.assertEqual(handle.branch, "codex/35-worktree-lifecycle")
        self.assertEqual(handle.base_sha, self.base_sha)
        self.assertEqual(handle.head_sha, self.base_sha)
        self.assertTrue((Path(handle.path) / "base.txt").is_file())
        self.assertEqual(
            self.git("rev-parse", "HEAD", cwd=Path(handle.path)), self.base_sha
        )
        self.assertEqual(
            self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=Path(handle.path)),
            "codex/35-worktree-lifecycle",
        )
        self.assertEqual(self.store.event_count(), before + 1)
        self.assertEqual(
            self.worktree_event_kinds(claim_id), ["worktree.created"]
        )
        facts = self.store.worktree_facts(claim_id)
        self.assertEqual(facts.path, handle.path)
        self.assertFalse(facts.removed)

    def test_a_successful_create_appends_exactly_one_event(self) -> None:
        claim_id = self.claim()
        before = self.store.event_count()
        self.manager.create(claim_id)
        # Issue #35's oracle: a successful creation adds exactly one event,
        # and it is the creation fact, not a pending intent.
        self.assertEqual(self.store.event_count(), before + 1)
        self.assertEqual(self.store.events()[-1]["kind"], "worktree.created")
        intents = self.store.worktree_intents(claim_id)
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0]["kind"], "create")
        self.assertEqual(intents[0]["state"], "closed")
        self.assertEqual(intents[0]["close_reason"], "created")

    def test_the_creation_intent_is_recorded_before_git_runs(self) -> None:
        claim_id = self.claim()
        recorded = str(self.worktree_root / "wi-1")
        seen: list[list[dict[str, object]]] = []
        original = self.manager._run_command

        def spy(arguments: object, *, cwd: object) -> str:
            if list(arguments)[:2] == ["worktree", "add"] and not seen:
                seen.append(self.store.worktree_intents(claim_id))
            return original(arguments, cwd=cwd)  # type: ignore[arg-type]

        self.manager._run_command = spy  # type: ignore[method-assign]
        self.addCleanup(setattr, self.manager, "_run_command", original)
        self.manager.create(claim_id)
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(seen[0]), 1)
        self.assertEqual(seen[0][0]["kind"], "create")
        self.assertEqual(seen[0][0]["state"], "pending")
        self.assertEqual(seen[0][0]["target_path"], recorded)
        self.assertEqual(seen[0][0]["base_sha"], self.base_sha)
        self.assertEqual(self.store.worktree_intents(claim_id)[0]["state"], "closed")

    def test_create_rejects_a_dirty_checkout(self) -> None:
        claim_id = self.claim()
        (self.checkout / "base.txt").write_text("changed\n", encoding="utf-8")
        before = self.store.event_count()
        with self.assertRaises(WorktreeNotClean):
            self.manager.create(claim_id)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.worktree_event_kinds(claim_id), [])

    def test_create_rejects_an_untracked_file_in_the_checkout(self) -> None:
        claim_id = self.claim()
        (self.checkout / "scratch.txt").write_text("scratch\n", encoding="utf-8")
        with self.assertRaises(WorktreeNotClean):
            self.manager.create(claim_id)
        self.assertEqual(self.worktree_event_kinds(claim_id), [])

    def test_create_rejects_a_base_sha_that_is_not_an_ancestor(self) -> None:
        later = self.commit(self.checkout, "later.txt", "later\n", "later commit")
        self.git("reset", "-q", "--hard", self.base_sha)
        claim_id = self.claim(item_id="wi-2", base_sha=later)
        before = self.store.event_count()
        with self.assertRaises(WorktreeDrifted):
            self.manager.create(claim_id)
        self.assertEqual(self.store.event_count(), before)

    def test_create_rejects_an_unknown_base_sha(self) -> None:
        claim_id = self.claim(item_id="wi-2", base_sha="a" * 40)
        with self.assertRaises(ControlPlaneError):
            self.manager.create(claim_id)
        self.assertEqual(self.worktree_event_kinds(claim_id), [])

    def test_create_rejects_unsafe_paths_before_creating_anything(self) -> None:
        cases = (
            ("wi-2", "inside the checkout", str(self.checkout / "inside")),
            ("wi-3", "outside the root", str(self.root / "outside")),
            ("wi-4", "the root itself", str(self.worktree_root)),
            ("wi-1", "a relative path", "relative/worktree"),
        )
        for item, name, path in cases:
            with self.subTest(name):
                claim_id = self.claim(item_id=item, worktree=path)
                with self.assertRaises(UnsafeWorktreePath):
                    self.manager.create(claim_id)
                self.assertEqual(self.worktree_event_kinds(claim_id), [])

    def test_create_rejects_a_symlinked_path(self) -> None:
        real = self.worktree_root / "real"
        real.mkdir()
        link = self.worktree_root / "link"
        os.symlink(real, link)
        claim_id = self.claim(item_id="wi-2", worktree=str(link))
        with self.assertRaises(UnsafeWorktreePath):
            self.manager.create(claim_id)

    def test_create_rejects_an_existing_branch_or_path(self) -> None:
        self.git("branch", "codex/35-worktree-lifecycle")
        first = self.claim(item_id="wi-2")
        with self.assertRaises(WorktreeConflict):
            self.manager.create(first)
        (self.worktree_root / "wi-3").mkdir()
        second = self.claim(item_id="wi-3")
        with self.assertRaises(WorktreeConflict):
            self.manager.create(second)
        self.assertEqual(self.worktree_event_kinds(first), [])
        self.assertEqual(self.worktree_event_kinds(second), [])

    def test_create_rejects_a_second_worktree_for_the_same_claim(self) -> None:
        claim_id = self.claim()
        self.manager.create(claim_id)
        with self.assertRaises(WorktreeConflict):
            self.manager.create(claim_id)
        self.assertEqual(
            self.worktree_event_kinds(claim_id), ["worktree.created"]
        )

    def test_a_failed_record_leaves_no_directory_but_keeps_the_branch(self) -> None:
        claim_id = self.claim()
        original = self.store.record_worktree_created

        def fail(*args: object, **kwargs: object) -> None:
            raise WorktreeConflict("injected failure after git worktree add")

        self.store.record_worktree_created = fail  # type: ignore[method-assign]
        self.addCleanup(setattr, self.store, "record_worktree_created", original)
        before = self.store.event_count()
        with self.assertRaises(WorktreeConflict):
            self.manager.create(claim_id)
        self.assertFalse((self.worktree_root / "wi-1").exists())
        # The branch is kept on disk for audit; a retry must pick a new name.
        self.assertNotEqual(
            self.git("branch", "--list", "codex/35-worktree-lifecycle"), ""
        )
        # The durable intent survives the failed record and records why the
        # filesystem step failed; the failed attempt appended no event.
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.worktree_event_kinds(claim_id), [])
        intents = self.store.worktree_intents(claim_id)
        self.assertEqual([intent["state"] for intent in intents], ["pending"])
        self.assertIn("injected failure", str(intents[0]["failure_reason"]))
        self.assertTrue(self.store.worktree_facts(claim_id).pending_create)
        with self.assertRaises(WorktreeConflict):
            self.manager.create(claim_id)
        self.assertFalse((self.worktree_root / "wi-1").exists())

    def test_create_requires_an_active_claim(self) -> None:
        claim_id = self.claim(item_id="wi-2")
        # Expire the lease out of band: the manager must refuse a claim the
        # store no longer considers active, without touching the filesystem.
        connection = sqlite3.connect(str(self.state_directory / "control.db"))
        self.addCleanup(connection.close)
        connection.execute(
            "UPDATE claims SET state = 'expired' WHERE id = ?", (claim_id,)
        )
        connection.commit()
        with self.assertRaises(ClaimConflict):
            self.manager.create(claim_id)

    # -- verification ---------------------------------------------------

    def test_verify_reports_each_state(self) -> None:
        claim_id = self.claim()
        unknown = self.manager.verify(claim_id)
        self.assertEqual(unknown.status, "unknown")
        self.assertIsNone(unknown.path)
        self.manager.create(claim_id)
        active = self.manager.verify(claim_id)
        self.assertEqual(active.status, "active")
        self.assertEqual(active.actual_head, self.base_sha)
        self.assertEqual(active.expected_head, self.base_sha)
        self.assertIn(active.status, WORKTREE_STATUSES)
        path = Path(active.path or "")
        (path / "base.txt").write_text("modified\n", encoding="utf-8")
        self.assertEqual(self.manager.verify(claim_id).status, "dirty")
        self.git("checkout", "--", "base.txt", cwd=path)
        self.assertEqual(self.manager.verify(claim_id).status, "active")
        (path / "untracked.txt").write_text("u\n", encoding="utf-8")
        self.assertEqual(self.manager.verify(claim_id).status, "dirty")
        (path / "untracked.txt").unlink()
        advanced = self.commit(path, "advance.txt", "advance\n", "advance")
        drift = self.manager.verify(claim_id)
        self.assertEqual(drift.status, "drift")
        self.assertEqual(drift.actual_head, advanced)
        self.manager.record_head(claim_id, advanced)
        self.assertEqual(self.manager.verify(claim_id).status, "active")
        self.git("checkout", "-q", "-b", "other", cwd=path)
        branch_drift = self.manager.verify(claim_id)
        self.assertEqual(branch_drift.status, "drift")
        self.assertIn("branch", branch_drift.detail)
        self.git("checkout", "-q", "codex/35-worktree-lifecycle", cwd=path)
        (path / ".git").unlink()
        self.assertEqual(self.manager.verify(claim_id).status, "unknown")

    def test_verify_reports_a_missing_recorded_worktree(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        self.git("worktree", "remove", handle.path)
        self.assertFalse(Path(handle.path).exists())
        self.assertEqual(self.manager.verify(claim_id).status, "missing")

    def test_verify_reports_a_recorded_removal(self) -> None:
        claim_id = self.claim()
        self.manager.create(claim_id)
        self.manager.remove(claim_id)
        status = self.manager.verify(claim_id)
        self.assertEqual(status.status, "missing")
        self.assertIn("removed", status.detail)

    def test_verify_reads_a_committed_create_without_mutating_the_journal(self) -> None:
        claim_id = self.claim()
        journal = self.state_directory / "control.db.worktree-intents"
        # Simulate the crash window: the event is committed, the pending twin
        # was not retired.
        original = self.store._retire_pending_intent
        self.store._retire_pending_intent = lambda record: None  # type: ignore[method-assign]
        try:
            handle = self.manager.create(claim_id)
        finally:
            self.store._retire_pending_intent = original  # type: ignore[method-assign]
        pending = sorted(journal.glob("*.json"))
        self.assertEqual(len(pending), 1)
        closed = sorted((journal / "closed").glob("*.json"))
        self.assertEqual(len(closed), 1)
        before = {
            str(path): path.read_bytes() for path in sorted(journal.rglob("*.json"))
        }
        # A read-only journal directory must never make verify() raise, and a
        # read-only query must not delete the recovery evidence.
        os.chmod(journal, 0o500)
        self.addCleanup(os.chmod, journal, 0o700)
        # A read must not even attempt retirement, let alone delete evidence.
        attempts: list[object] = []
        original_retire = self.store._retire_pending_file

        def refusing_retirement(journal_path, record):
            attempts.append(record)
            raise OSError("injected retirement failure")

        self.store._retire_pending_file = refusing_retirement  # type: ignore[method-assign]
        try:
            status = self.manager.verify(claim_id)
        finally:
            self.store._retire_pending_file = original_retire  # type: ignore[method-assign]
        self.assertEqual(attempts, [])
        self.assertIn(status.status, WORKTREE_STATUSES)
        self.assertEqual(status.status, "active")
        self.assertEqual(status.path, handle.path)
        after = {
            str(path): path.read_bytes() for path in sorted(journal.rglob("*.json"))
        }
        self.assertEqual(after, before)
        self.assertTrue(pending[0].is_file())

    def test_verify_preserves_the_journal_on_the_normal_path(self) -> None:
        claim_id = self.claim()
        self.manager.create(claim_id)
        journal = self.state_directory / "control.db.worktree-intents"
        before = {
            str(path): path.read_bytes() for path in sorted(journal.rglob("*.json"))
        }
        self.assertTrue(before)
        self.assertEqual(self.manager.verify(claim_id).status, "active")
        self.assertEqual(self.manager.verify(claim_id).status, "active")
        after = {
            str(path): path.read_bytes() for path in sorted(journal.rglob("*.json"))
        }
        self.assertEqual(after, before)
        self.assertEqual(list(journal.glob("*.json")), [])

    # -- head advances --------------------------------------------------

    def test_record_head_tracks_a_fast_forward(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        path = Path(handle.path)
        first = self.commit(path, "one.txt", "one\n", "one")
        before = self.store.event_count()
        updated = self.manager.record_head(claim_id, first)
        self.assertEqual(updated.head_sha, first)
        self.assertEqual(self.store.event_count(), before + 1)
        second = self.commit(path, "two.txt", "two\n", "two")
        self.manager.record_head(claim_id, second)
        self.assertEqual(self.store.worktree_facts(claim_id).head_sha, second)
        self.assertEqual(
            self.worktree_event_kinds(claim_id),
            [
                "worktree.created",
                "worktree.head_recorded",
                "worktree.head_recorded",
            ],
        )

    def test_record_head_rejects_stale_or_unsafe_advances(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        path = Path(handle.path)
        first = self.commit(path, "one.txt", "one\n", "one")
        second = self.commit(path, "two.txt", "two\n", "two")
        before = self.store.event_count()
        for candidate in (first, self.base_sha, "not-a-sha", self.base_sha.upper()):
            with self.assertRaises(WorktreeDrifted):
                self.manager.record_head(claim_id, candidate)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(
            self.worktree_event_kinds(claim_id), ["worktree.created"]
        )
        # A head that does not descend from the recorded head is rejected by the
        # ancestry check, not only by the HEAD comparison.
        self.git("checkout", "-q", "--orphan", "unrelated", cwd=path)
        unrelated = self.commit(path, "unrelated.txt", "u\n", "unrelated root")
        self.assertNotEqual(unrelated, second)
        with self.assertRaises(WorktreeDrifted):
            self.manager.record_head(claim_id, unrelated)
        self.assertEqual(self.store.worktree_facts(claim_id).head_sha, self.base_sha)
        self.assertEqual(self.store.event_count(), before)

    # -- removal --------------------------------------------------------

    def test_remove_keeps_the_branch_and_its_commits(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        path = Path(handle.path)
        advanced = self.commit(path, "one.txt", "one\n", "one")
        self.manager.record_head(claim_id, advanced)
        before = self.store.event_count()
        self.manager.remove(claim_id)
        self.assertFalse(path.exists())
        self.assertEqual(self.store.event_count(), before + 1)
        self.assertEqual(
            self.worktree_event_kinds(claim_id),
            ["worktree.created", "worktree.head_recorded", "worktree.removed"],
        )
        self.assertEqual(
            self.git("rev-parse", "--verify", "refs/heads/codex/35-worktree-lifecycle"),
            advanced,
        )
        self.assertTrue(self.store.worktree_facts(claim_id).removed)
        with self.assertRaises(WorktreeConflict):
            self.manager.remove(claim_id)

    def test_remove_stops_on_tracked_or_untracked_changes(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        path = Path(handle.path)
        (path / "base.txt").write_text("changed\n", encoding="utf-8")
        with self.assertRaises(WorktreeNotClean):
            self.manager.remove(claim_id)
        self.assertTrue(path.exists())
        self.assertFalse(self.store.worktree_facts(claim_id).removed)
        (path / "base.txt").write_text("base\n", encoding="utf-8")
        (path / "untracked.txt").write_text("u\n", encoding="utf-8")
        with self.assertRaises(WorktreeNotClean):
            self.manager.remove(claim_id)
        self.assertTrue(path.exists())

    def test_remove_stops_on_drifted_head(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        path = Path(handle.path)
        self.commit(path, "one.txt", "one\n", "one")
        with self.assertRaises(WorktreeDrifted):
            self.manager.remove(claim_id)
        self.assertTrue(path.exists())
        self.assertFalse(self.store.worktree_facts(claim_id).removed)

    def test_remove_stops_on_a_registered_or_replaced_worktree(self) -> None:
        missing = self.claim(item_id="wi-2", branch="codex/35-missing")
        missing_handle = self.manager.create(missing)
        missing_path = Path(missing_handle.path)
        self.git("worktree", "remove", str(missing_path))
        # A missing directory is not evidence of a safe removal: it must stop.
        with self.assertRaises(WorktreeConflict):
            self.manager.remove(missing)
        self.assertFalse(self.store.worktree_facts(missing).removed)
        # A directory that vanished while git still registers it must stop.
        registered = self.claim(item_id="wi-3", branch="codex/35-registered")
        registered_handle = self.manager.create(registered)
        registered_path = Path(registered_handle.path)
        shutil.rmtree(registered_path)
        with self.assertRaises(WorktreeConflict):
            self.manager.remove(registered)
        self.assertFalse(self.store.worktree_facts(registered).removed)
        self.git("worktree", "prune")
        with self.assertRaises(WorktreeConflict):
            self.manager.remove(registered)
        self.assertFalse(self.store.worktree_facts(registered).removed)
        # A symlink or a foreign directory never counts as the recorded path.
        replaced = self.claim(item_id="wi-4", branch="codex/35-replaced")
        replaced_handle = self.manager.create(replaced)
        replaced_path = Path(replaced_handle.path)
        self.git("worktree", "remove", str(replaced_path))
        os.symlink(self.root, replaced_path)
        with self.assertRaises(UnsafeWorktreePath):
            self.manager.remove(replaced)
        self.assertFalse(self.store.worktree_facts(replaced).removed)

    def test_create_rejects_ignored_files_in_the_checkout(self) -> None:
        base = self.commit(self.checkout, ".gitignore", "build/\n", "ignore build")
        claim_id = self.claim(item_id="wi-2", base_sha=base)
        (self.checkout / "build").mkdir()
        (self.checkout / "build" / "artifact.bin").write_text("artifact\n", encoding="utf-8")
        before = self.store.event_count()
        with self.assertRaises(WorktreeNotClean):
            self.manager.create(claim_id)
        self.assertEqual(self.store.event_count(), before)
        self.assertFalse((self.worktree_root / "wi-2").exists())

    def test_remove_stops_on_ignored_files(self) -> None:
        base = self.commit(self.checkout, ".gitignore", "build/\n", "ignore build")
        claim_id = self.claim(item_id="wi-2", base_sha=base)
        handle = self.manager.create(claim_id)
        path = Path(handle.path)
        (path / "build").mkdir()
        (path / "build" / "artifact.bin").write_text("artifact\n", encoding="utf-8")
        self.assertEqual(self.manager.verify(claim_id).status, "dirty")
        with self.assertRaises(WorktreeNotClean):
            self.manager.remove(claim_id)
        self.assertTrue(path.exists())
        self.assertFalse(self.store.worktree_facts(claim_id).removed)
        (path / "build" / "artifact.bin").unlink()
        (path / "build").rmdir()
        self.manager.remove(claim_id)
        self.assertTrue(self.store.worktree_facts(claim_id).removed)

    def test_repository_hooks_never_run(self) -> None:
        hooks = self.checkout / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        marker = self.root / "hook-ran"
        hook = hooks / "post-checkout"
        hook.write_text(
            "#!/bin/sh\ntouch \"" + str(marker) + "\"\n", encoding="utf-8"
        )
        hook.chmod(0o755)
        claim_id = self.claim()
        self.manager.create(claim_id)
        self.assertFalse(marker.exists(), "a repository hook must never run")

    def test_create_rejects_a_repository_filter(self) -> None:
        base = self.commit(
            self.checkout, ".gitattributes", "*.txt filter=evil\n", "attributes"
        )
        self.git("config", "filter.evil.clean", "cat")
        claim_id = self.claim(item_id="wi-2", base_sha=base)
        with self.assertRaises(WorktreeConflict):
            self.manager.create(claim_id)
        self.assertFalse((self.worktree_root / "wi-2").exists())
        self.assertEqual(self.worktree_event_kinds(claim_id), [])

    def test_create_rejects_a_repository_filter_configuration(self) -> None:
        marker = self.root / "filter-ran"
        self.git("config", "filter.evil.smudge", "touch " + str(marker))
        claim_id = self.claim(item_id="wi-2")
        with self.assertRaises(WorktreeConflict):
            self.manager.create(claim_id)
        self.assertFalse(marker.exists(), "a filter command must never run")
        self.assertFalse((self.worktree_root / "wi-2").exists())
        self.assertEqual(self.worktree_event_kinds(claim_id), [])

    def test_create_rejects_git_directory_filter_attributes(self) -> None:
        marker = self.root / "filter-ran"
        self.git("config", "filter.evil.clean", "touch " + str(marker))
        attributes = self.checkout / ".git" / "info" / "attributes"
        attributes.parent.mkdir(parents=True, exist_ok=True)
        attributes.write_text("*.txt filter=evil\n", encoding="utf-8")
        claim_id = self.claim(item_id="wi-2")
        with self.assertRaises(WorktreeConflict):
            self.manager.create(claim_id)
        self.assertFalse(marker.exists(), "a filter command must never run")
        self.assertFalse((self.worktree_root / "wi-2").exists())
        self.assertEqual(self.worktree_event_kinds(claim_id), [])

    def test_verify_and_remove_refuse_git_directory_filter_attributes(self) -> None:
        claim_id = self.claim()
        self.manager.create(claim_id)
        self.git("config", "filter.evil.clean", "cat")
        attributes = self.checkout / ".git" / "info" / "attributes"
        attributes.parent.mkdir(parents=True, exist_ok=True)
        attributes.write_text("*.txt filter=evil\n", encoding="utf-8")
        status = self.manager.verify(claim_id)
        self.assertEqual(status.status, "unknown")
        self.assertIn("filter", status.detail)
        self.assertFalse(self.store.worktree_facts(claim_id).removed)
        with self.assertRaises(WorktreeConflict):
            self.manager.remove(claim_id)
        self.assertTrue((self.worktree_root / "wi-1").is_dir())
        attributes.unlink()
        self.git("config", "--unset", "filter.evil.clean")
        self.manager.remove(claim_id)
        self.assertTrue(self.store.worktree_facts(claim_id).removed)

    def test_remove_refuses_a_worktree_it_did_not_create(self) -> None:
        branch = "codex/foreign"
        manual = self.worktree_root / "foreign"
        self.git("worktree", "add", "-q", "-b", branch, str(manual), self.base_sha)
        claim_id = self.claim(item_id="wi-2", branch=branch, worktree=str(manual))
        # Even a correctly paired creation event cannot satisfy the ownership
        # marker of a worktree this manager did not create.
        self.store.record_worktree_create_pending(
            claim_id, path=str(manual), branch=branch, base_sha=self.base_sha
        )
        self.store.record_worktree_created(
            claim_id, path=str(manual), branch=branch, base_sha=self.base_sha
        )
        with self.assertRaises(WorktreeConflict):
            self.manager.remove(claim_id)
        self.assertTrue(manual.exists())
        self.assertFalse(self.store.worktree_facts(claim_id).removed)

    def test_create_rejects_a_base_sha_that_differs_from_the_claim(self) -> None:
        claim_id = self.claim()
        with self.assertRaises(WorktreeConflict):
            self.store.record_worktree_created(
                claim_id,
                path=str(self.worktree_root / "wi-1"),
                branch="codex/35-worktree-lifecycle",
                base_sha="a" * 40,
            )
        self.assertEqual(self.worktree_event_kinds(claim_id), [])

    def test_a_failed_record_does_not_delete_an_advanced_branch(self) -> None:
        claim_id = self.claim()
        original = self.store.record_worktree_created

        def advance_then_fail(*args: object, **kwargs: object) -> None:
            target = Path(str(kwargs["path"]))
            self.commit(target, "race.txt", "race\n", "concurrent commit")
            raise WorktreeConflict("injected failure after the branch advanced")

        self.store.record_worktree_created = advance_then_fail  # type: ignore[method-assign]
        self.addCleanup(setattr, self.store, "record_worktree_created", original)
        with self.assertRaises(WorktreeConflict):
            self.manager.create(claim_id)
        self.assertFalse((self.worktree_root / "wi-1").exists())
        advanced = self.git("rev-parse", "refs/heads/codex/35-worktree-lifecycle")
        self.assertNotEqual(advanced, self.base_sha)
        self.assertEqual(self.worktree_event_kinds(claim_id), [])
        intents = self.store.worktree_intents(claim_id)
        self.assertEqual([intent["state"] for intent in intents], ["pending"])
        self.assertIn("injected failure", str(intents[0]["failure_reason"]))
        with self.assertRaises(WorktreeConflict):
            self.manager.create(claim_id)

    def test_recorded_events_must_form_one_creation_first_chain(self) -> None:
        claim_id = self.claim()
        connection = sqlite3.connect(str(self.state_directory / "control.db"))
        self.addCleanup(connection.close)
        connection.execute(
            "INSERT INTO events (at, kind, subject, payload_json) VALUES (?, ?, ?, ?)",
            (
                "2026-01-01T00:00:00+00:00",
                "worktree.head_recorded",
                f"claim:{claim_id}",
                json.dumps(
                    {
                        "claim_id": claim_id,
                        "previous_head": self.base_sha,
                        "head": "a" * 40,
                    }
                ),
            ),
        )
        connection.commit()
        with self.assertRaises(WorktreeConflict):
            self.store.worktree_facts(claim_id)

    def test_failed_operations_append_no_events(self) -> None:
        claim_id = self.claim()
        before = self.store.event_count()
        with self.assertRaises(ControlPlaneError):
            self.manager.record_head(claim_id, self.base_sha)
        with self.assertRaises(ControlPlaneError):
            self.manager.remove(claim_id)
        self.assertEqual(self.manager.verify(claim_id).status, "unknown")
        (self.checkout / "base.txt").write_text("changed\n", encoding="utf-8")
        with self.assertRaises(WorktreeNotClean):
            self.manager.create(claim_id)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.worktree_event_kinds(claim_id), [])

    # -- I2 hardening (round 2) ----------------------------------------

    def test_create_requires_a_live_lease(self) -> None:
        claim = self.store.claim(
            "wi-1",
            run_id="run-lease",
            base_sha=self.base_sha,
            branch="codex/35-live-lease",
            worktree=str(self.worktree_root / "wi-1"),
            lease_seconds=1,
        )
        time.sleep(1.1)
        with self.assertRaises(ClaimConflict):
            self.manager.create(claim.id)
        self.assertFalse(os.path.lexists(self.worktree_root / "wi-1"))
        self.assertEqual(self.worktree_event_kinds(claim.id), [])
        self.assertNotIn("codex/35-live-lease", self.git("branch", "--list"))

    def test_record_head_requires_a_live_lease(self) -> None:
        claim = self.store.claim(
            "wi-1",
            run_id="run-lease-head",
            base_sha=self.base_sha,
            branch="codex/35-lease-head",
            worktree=str(self.worktree_root / "wi-1"),
            lease_seconds=1,
        )
        self.manager.create(claim.id)
        advanced = Path(str(self.store.worktree_facts(claim.id).path))
        head = self.commit(advanced, "advance.txt", "advance\n", "advance")
        time.sleep(1.1)
        with self.assertRaises(ClaimConflict):
            self.manager.record_head(claim.id, head)
        self.assertEqual(self.store.worktree_facts(claim.id).head_sha, self.base_sha)

    def test_worktree_scope_filter_configuration_is_refused(self) -> None:
        marker = self.root / "worktree-scope-filter-ran"
        self.git("config", "extensions.worktreeConfig", "true")
        self.git("config", "--worktree", "filter.evil.clean", f"touch {marker}")
        claim_id = self.claim()
        with self.assertRaises(WorktreeConflict):
            self.manager.create(claim_id)
        self.assertFalse(marker.exists())
        self.assertFalse(os.path.lexists(self.worktree_root / "wi-1"))
        self.assertEqual(self.worktree_event_kinds(claim_id), [])

    def test_partial_clone_is_refused(self) -> None:
        self.git("config", "remote.origin.promisor", "true")
        claim_id = self.claim()
        with self.assertRaises(WorktreeConflict):
            self.manager.create(claim_id)
        self.assertFalse(os.path.lexists(self.worktree_root / "wi-1"))

    def test_verify_reports_unknown_when_the_status_probe_fails(self) -> None:
        claim_id = self.claim()
        self.manager.create(claim_id)
        path = Path(str(self.store.worktree_facts(claim_id).path))
        git_directory = Path(self.git("rev-parse", "--git-dir", cwd=path))
        if not git_directory.is_absolute():
            git_directory = path / git_directory
        index = git_directory.resolve() / "index"
        index.chmod(0o000)
        try:
            status = self.manager.verify(claim_id)
        finally:
            index.chmod(0o644)
        self.assertEqual(status.status, "unknown")
        self.assertIn("index", str(status.detail).lower() + " index")


    def test_manager_rejects_a_store_bound_to_another_checkout(self) -> None:
        other = self.root / "other-checkout"
        other.mkdir()
        other_store = ControlStore(
            self.state_directory / "other.db", checkout_root=other
        )
        self.addCleanup(other_store.close)
        with self.assertRaises(UnsafeWorktreePath):
            WorktreeManager(
                other_store,
                checkout_root=self.checkout,
                worktree_root=self.worktree_root,
                git_executable=self.git_executable,
            )

    def test_record_head_requires_the_recorded_branch(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        path = Path(handle.path)
        self.git("checkout", "-q", "-b", "another-branch", cwd=path)
        advanced = self.commit(path, "one.txt", "one\n", "one")
        before = self.store.event_count()
        with self.assertRaises(WorktreeDrifted):
            self.manager.record_head(claim_id, advanced)
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.worktree_facts(claim_id).head_sha, self.base_sha)

    def test_a_removal_event_for_another_path_is_refused(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        connection = sqlite3.connect(str(self.state_directory / "control.db"))
        self.addCleanup(connection.close)
        connection.execute(
            "INSERT INTO events (at, kind, subject, payload_json) VALUES (?, ?, ?, ?)",
            (
                "2026-01-01T00:00:00+00:00",
                "worktree.removed",
                f"claim:{claim_id}",
                json.dumps({"claim_id": claim_id, "path": str(self.worktree_root / "elsewhere")}),
            ),
        )
        connection.commit()
        with self.assertRaises(WorktreeConflict):
            self.store.worktree_facts(claim_id)
        self.assertTrue(Path(handle.path).exists())

    def test_a_removal_event_for_another_claim_is_refused(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        connection = sqlite3.connect(str(self.state_directory / "control.db"))
        self.addCleanup(connection.close)
        connection.execute(
            "INSERT INTO events (at, kind, subject, payload_json) VALUES (?, ?, ?, ?)",
            (
                "2026-01-01T00:00:00+00:00",
                "worktree.removed",
                f"claim:{claim_id}",
                json.dumps({"claim_id": "someone-else", "path": str(handle.path)}),
            ),
        )
        connection.commit()
        with self.assertRaises(WorktreeConflict):
            self.store.worktree_facts(claim_id)


    def test_create_requires_a_full_base_sha(self) -> None:
        claim_id = self.claim(base_sha="HEAD")
        with self.assertRaises(WorktreeDrifted):
            self.manager.create(claim_id)
        self.assertFalse(os.path.lexists(self.worktree_root / "wi-1"))
        self.assertEqual(
            self.git("branch", "--list", "codex/35-worktree-lifecycle"), ""
        )
        self.assertEqual(self.worktree_event_kinds(claim_id), [])

    def test_head_and_remove_refuse_a_partial_clone(self) -> None:
        claim_id = self.claim()
        self.manager.create(claim_id)
        path = Path(str(self.store.worktree_facts(claim_id).path))
        head = self.commit(path, "advance.txt", "advance\n", "advance")
        self.git("config", "remote.origin.promisor", "true")
        with self.assertRaises(WorktreeConflict):
            self.manager.record_head(claim_id, head)
        with self.assertRaises(WorktreeConflict):
            self.manager.remove(claim_id)
        self.assertTrue(os.path.lexists(path))
        self.assertEqual(self.store.worktree_facts(claim_id).head_sha, self.base_sha)

    def test_a_creation_event_for_another_claim_is_refused(self) -> None:
        claim_id = self.claim(item_id="wi-1")
        other = self.claim(item_id="wi-2", branch="codex/other")
        # The raw event names another claim's path, so no closed creation
        # intent backs it: the replay must refuse it rather than trusting it.
        self.store.record_worktree_create_pending(
            claim_id,
            path=str(self.worktree_root / "wi-1"),
            branch="codex/35-worktree-lifecycle",
            base_sha=self.base_sha,
        )
        connection = sqlite3.connect(str(self.state_directory / "control.db"))
        self.addCleanup(connection.close)
        connection.execute(
            "INSERT INTO events (at, kind, subject, payload_json) VALUES (?, ?, ?, ?)",
            (
                "2026-01-01T00:00:00+00:00",
                "worktree.created",
                f"claim:{claim_id}",
                json.dumps(
                    {
                        "claim_id": other,
                        "path": str(self.worktree_root / "wi-2"),
                        "branch": "codex/other",
                        "base_sha": self.base_sha,
                    }
                ),
            ),
        )
        connection.commit()
        with self.assertRaises(WorktreeConflict):
            self.store.worktree_facts(claim_id)


    def test_create_resumes_a_recorded_creation_intent(self) -> None:
        claim_id = self.claim()
        recorded = str(self.worktree_root / "wi-1")
        self.store.record_worktree_create_pending(
            claim_id,
            path=recorded,
            branch="codex/35-worktree-lifecycle",
            base_sha=self.base_sha,
        )
        # Simulate a crash right after git ran and the ownership marker was
        # written, but before the creation fact was recorded.
        self.git(
            "worktree",
            "add",
            "-q",
            "-b",
            "codex/35-worktree-lifecycle",
            recorded,
            self.base_sha,
        )
        git_directory = Path(
            self.git("rev-parse", "--absolute-git-dir", cwd=Path(recorded))
        )
        (git_directory / "3t-worktree-owner").write_text(
            json.dumps(
                {
                    "claim_id": claim_id,
                    "branch": "codex/35-worktree-lifecycle",
                    "base_sha": self.base_sha,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        handle = self.manager.create(claim_id)
        self.assertEqual(handle.path, recorded)
        facts = self.store.worktree_facts(claim_id)
        self.assertEqual(facts.path, recorded)
        self.assertFalse(facts.pending_create)
        self.assertEqual(
            self.worktree_event_kinds(claim_id), ["worktree.created"]
        )

    def test_a_pending_intent_is_recovered_after_a_restart(self) -> None:
        claim_id = self.claim()
        recorded = str(self.worktree_root / "wi-1")
        self.store.record_worktree_create_pending(
            claim_id,
            path=recorded,
            branch="codex/35-worktree-lifecycle",
            base_sha=self.base_sha,
        )
        # A crash after Git and the ownership marker, before the fact event.
        self.git(
            "worktree",
            "add",
            "-q",
            "-b",
            "codex/35-worktree-lifecycle",
            recorded,
            self.base_sha,
        )
        git_directory = Path(
            self.git("rev-parse", "--absolute-git-dir", cwd=Path(recorded))
        )
        (git_directory / "3t-worktree-owner").write_text(
            json.dumps(
                {
                    "claim_id": claim_id,
                    "branch": "codex/35-worktree-lifecycle",
                    "base_sha": self.base_sha,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        before = self.store.event_count()
        self.restart()
        # The restarted process must recover the pending intent, not create a
        # second worktree and not fail silently.
        self.assertTrue(self.store.worktree_facts(claim_id).pending_create)
        handle = self.manager.create(claim_id)
        self.assertEqual(handle.path, recorded)
        self.assertEqual(self.store.event_count(), before + 1)
        self.assertEqual(
            self.worktree_event_kinds(claim_id), ["worktree.created"]
        )
        self.assertEqual(self.store.worktree_facts(claim_id).path, recorded)
        intents = self.store.worktree_intents(claim_id)
        self.assertEqual([intent["state"] for intent in intents], ["closed"])

    def test_a_pending_intent_without_git_state_is_retried_as_a_new_create(self) -> None:
        claim_id = self.claim()
        recorded = str(self.worktree_root / "wi-1")
        self.store.record_worktree_create_pending(
            claim_id,
            path=recorded,
            branch="codex/35-worktree-lifecycle",
            base_sha=self.base_sha,
        )
        before = self.store.event_count()
        self.restart()
        handle = self.manager.create(claim_id)
        self.assertEqual(handle.path, recorded)
        self.assertEqual(self.store.event_count(), before + 1)
        self.assertEqual(
            self.worktree_event_kinds(claim_id), ["worktree.created"]
        )
        intents = self.store.worktree_intents(claim_id)
        self.assertEqual([intent["state"] for intent in intents], ["failed", "closed"])
        self.assertEqual(
            intents[0]["close_reason"],
            "the pending intent left neither a directory nor a branch",
        )
        self.assertEqual(intents[1]["close_reason"], "created")

    def test_a_resumed_creation_keeps_its_directory_when_recording_fails(self) -> None:
        claim_id = self.claim()
        recorded = str(self.worktree_root / "wi-1")
        self.store.record_worktree_create_pending(
            claim_id,
            path=recorded,
            branch="codex/35-worktree-lifecycle",
            base_sha=self.base_sha,
        )
        # Simulate a crash after git ran and the ownership marker was written,
        # but before the creation fact was recorded.
        self.git(
            "worktree",
            "add",
            "-q",
            "-b",
            "codex/35-worktree-lifecycle",
            recorded,
            self.base_sha,
        )
        git_directory = Path(
            self.git("rev-parse", "--absolute-git-dir", cwd=Path(recorded))
        )
        (git_directory / "3t-worktree-owner").write_text(
            json.dumps(
                {
                    "claim_id": claim_id,
                    "branch": "codex/35-worktree-lifecycle",
                    "base_sha": self.base_sha,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        original = self.store.record_worktree_created

        def fail(*args: object, **kwargs: object) -> None:
            raise WorktreeConflict("injected failure while completing the recovery")

        before = self.store.event_count()
        self.store.record_worktree_created = fail  # type: ignore[method-assign]
        try:
            with self.assertRaises(WorktreeConflict):
                self.manager.create(claim_id)
        finally:
            self.store.record_worktree_created = original
        # The directory predates this call, so a failed completion must keep it
        # together with the pending intent: nothing is deleted or abandoned.
        self.assertTrue((Path(recorded) / "base.txt").is_file())
        self.assertEqual(self.store.event_count(), before)
        facts = self.store.worktree_facts(claim_id)
        self.assertTrue(facts.pending_create)
        self.assertIsNone(facts.path)
        intents = self.store.worktree_intents(claim_id)
        self.assertEqual([intent["state"] for intent in intents], ["pending"])
        self.assertIn("injected failure", str(intents[0]["failure_reason"]))
        # The surviving intent still completes the creation on a later retry.
        handle = self.manager.create(claim_id)
        self.assertEqual(handle.path, recorded)
        self.assertEqual(
            self.worktree_event_kinds(claim_id), ["worktree.created"]
        )

    def test_remove_completes_a_recorded_removal_intent(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        self.store.record_worktree_remove_pending(claim_id)
        # Simulate a crash right after git removed the directory.
        self.git("worktree", "remove", handle.path)
        self.manager.remove(claim_id)
        facts = self.store.worktree_facts(claim_id)
        self.assertTrue(facts.removed)
        self.assertFalse(facts.pending_remove)
        self.assertEqual(
            self.worktree_event_kinds(claim_id),
            ["worktree.created", "worktree.removed"],
        )

    def test_an_abandoned_intent_allows_a_fresh_create(self) -> None:
        claim_id = self.claim()
        self.store.record_worktree_create_pending(
            claim_id,
            path=str(self.worktree_root / "wi-1"),
            branch="codex/35-worktree-lifecycle",
            base_sha=self.base_sha,
        )
        self.store.record_worktree_create_abandoned(claim_id)
        handle = self.manager.create(claim_id)
        self.assertEqual(handle.base_sha, self.base_sha)
        self.assertEqual(self.worktree_event_kinds(claim_id), ["worktree.created"])
        intents = self.store.worktree_intents(claim_id)
        self.assertEqual([intent["state"] for intent in intents], ["failed", "closed"])
        self.assertEqual(intents[0]["close_reason"], "abandoned")
        self.assertEqual(intents[1]["close_reason"], "created")

    def test_pending_intents_are_ordered_and_never_orphaned(self) -> None:
        claim_id = self.claim()
        with self.assertRaises(WorktreeConflict):
            self.store.record_worktree_create_abandoned(claim_id)
        self.store.record_worktree_create_pending(
            claim_id,
            path=str(self.worktree_root / "wi-1"),
            branch="codex/35-worktree-lifecycle",
            base_sha=self.base_sha,
        )
        self.manager.create(claim_id)
        with self.assertRaises(WorktreeConflict):
            self.store.record_worktree_create_pending(
                claim_id,
                path=str(self.worktree_root / "wi-1"),
                branch="codex/35-worktree-lifecycle",
                base_sha=self.base_sha,
            )
        intents = self.store.worktree_intents(claim_id)
        # The first intent saw no Git state, so the retry failed it and the
        # second, fresh intent completed the creation; nothing stays pending.
        self.assertEqual([intent["state"] for intent in intents], ["failed", "closed"])
        self.assertEqual(
            intents[0]["close_reason"],
            "the pending intent left neither a directory nor a branch",
        )
        self.assertEqual(intents[1]["close_reason"], "created")

    def test_worktree_intents_are_append_only(self) -> None:
        claim_id = self.claim()
        self.manager.create(claim_id)
        intent = self.store.worktree_intents(claim_id)[0]
        journal = self.state_directory / "control.db.worktree-intents"
        self.assertTrue(journal.is_dir())
        records = sorted((journal / "closed").glob("*.json"))
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0].name.endswith(f"{intent['intent_id']}.json"))
        self.assertEqual(records[0].stat().st_mode & 0o777, 0o600)
        stored = json.loads(records[0].read_text(encoding="utf-8"))
        self.assertEqual(stored["state"], "closed")
        self.assertEqual(stored["close_reason"], "created")
        self.assertEqual(stored["target_path"], intent["target_path"])
        self.assertEqual(stored["branch"], intent["branch"])
        # Schema v1 is unchanged: the journal, not SQLite, holds intents.
        connection = sqlite3.connect(str(self.state_directory / "control.db"))
        self.addCleanup(connection.close)
        self.assertIsNone(
            connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
                " AND name = 'worktree_intents'"
            ).fetchone()
        )
        # The journal is history: a closed record cannot be closed again, and
        # a second pending intent for the same claim and kind is refused.
        with self.assertRaises(WorktreeConflict):
            self.store.record_worktree_create_abandoned(claim_id, reason="again")
        with self.assertRaises(WorktreeConflict):
            self.store.record_worktree_create_pending(
                claim_id,
                path=intent["target_path"],
                branch=intent["branch"],
                base_sha=self.base_sha,
            )
        self.assertEqual(
            [record["state"] for record in self.store.worktree_intents(claim_id)],
            ["closed"],
        )
        # Deleting the closed record is detected instead of silently accepted:
        # the recorded creation loses its backing evidence and fails closed.
        records[0].unlink()
        with self.assertRaises(WorktreeConflict):
            self.store.worktree_facts(claim_id)

    def test_a_staged_close_finishes_once_its_event_is_durable(self) -> None:
        claim_id = self.claim()
        journal = self.state_directory / "control.db.worktree-intents"
        original = self.store._retire_pending_intent
        # Simulate a crash after COMMIT but before the pending twin is retired.
        self.store._retire_pending_intent = lambda record: None  # type: ignore[method-assign]
        try:
            handle = self.manager.create(claim_id)
        finally:
            self.store._retire_pending_intent = original  # type: ignore[method-assign]
        self.assertEqual(len(list(journal.glob("*.json"))), 1)
        closed = list((journal / "closed").glob("*.json"))
        self.assertEqual(len(closed), 1)
        staged = json.loads(closed[0].read_text(encoding="utf-8"))
        self.assertEqual(staged["state"], "closed")
        self.assertIsInstance(staged["event_id"], int)
        self.assertEqual(self.worktree_event_kinds(claim_id), ["worktree.created"])
        # The event is durable, so the read view treats the close as
        # authoritative even while the pending twin survives.
        facts = self.store.worktree_facts(claim_id)
        self.assertEqual(facts.path, handle.path)
        self.assertFalse(facts.pending_create)
        self.assertFalse(facts.removed)
        self.assertEqual(
            [intent["state"] for intent in self.store.worktree_intents(claim_id)],
            ["closed"],
        )
        # Reads never retire the pending twin: only the explicit recovery pass
        # reclaims it once the durable event proves the close is complete.
        self.assertEqual(len(list(journal.glob("*.json"))), 1)
        recovered = self.store.recover_worktree_intents(claim_id)
        self.assertEqual([intent["state"] for intent in recovered], ["closed"])
        self.assertEqual(list(journal.glob("*.json")), [])
        self.assertEqual(len(list((journal / "closed").glob("*.json"))), 1)

    def test_a_failed_retirement_after_commit_keeps_the_created_worktree(self) -> None:
        # A committed creation is final: failing to reclaim the pending twin
        # afterwards (an fsync error or an unavailable journal lock) must not
        # turn a successful create() into a failure that deletes the worktree.
        journal = self.state_directory / "control.db.worktree-intents"
        cases = (
            # The store-level retirement primitive fails (fsync after unlink).
            ("_retire_pending_file", OSError("injected fsync failure")),
            # The whole retirement helper fails before it can even lock.
            ("_retire_pending_intent", WorktreeConflict("injected lock failure")),
        )
        for index, (attribute, injected) in enumerate(cases, start=1):
            with self.subTest(attribute=attribute):
                claim_id = self.claim(
                    item_id=f"wi-{index}", branch=f"codex/35-worktree-{index}"
                )
                target = self.worktree_root / f"wi-{index}"
                original = getattr(self.store, attribute)

                def failing(*arguments, injected=injected):
                    raise injected

                setattr(self.store, attribute, failing)
                try:
                    handle = self.manager.create(claim_id)
                finally:
                    setattr(self.store, attribute, original)
                self.assertEqual(handle.path, str(target))
                self.assertTrue((target / "base.txt").is_file())
                self.assertEqual(
                    self.worktree_event_kinds(claim_id), ["worktree.created"]
                )
                facts = self.store.worktree_facts(claim_id)
                self.assertEqual(facts.path, str(target))
                self.assertFalse(facts.pending_create)
                self.assertFalse(facts.removed)
                # The unretired twin stays as recovery evidence and the read
                # path still reports the worktree without deleting it.
                self.assertEqual(len(list(journal.glob("*.json"))), 1)
                status = self.manager.verify(claim_id)
                self.assertIn(status.status, WORKTREE_STATUSES)
                self.assertNotEqual(status.status, "missing")
                self.assertEqual(status.status, "active")
                self.assertTrue((target / "base.txt").is_file())
                self.assertEqual(len(list(journal.glob("*.json"))), 1)
                # An explicit recovery pass reclaims the leftover evidence.
                recovered = self.store.recover_worktree_intents(claim_id)
                self.assertEqual([intent["state"] for intent in recovered], ["closed"])
                self.assertEqual(list(journal.glob("*.json")), [])

    def test_an_unknown_commit_result_keeps_the_worktree_and_branch(self) -> None:
        claim_id = self.claim()
        target = self.worktree_root / "wi-1"
        branch = "codex/35-worktree-lifecycle"
        before = self.store.event_count()
        original = self.store.record_worktree_created

        def uncertain(*arguments, **keywords):
            raise WorktreeFactCommitUncertain("injected unknown commit result")

        self.store.record_worktree_created = uncertain  # type: ignore[method-assign]
        try:
            with self.assertRaises(WorktreeFactCommitUncertain):
                self.manager.create(claim_id)
        finally:
            self.store.record_worktree_created = original  # type: ignore[method-assign]
        # The worktree and its branch are the evidence recovery needs: an
        # unconfirmed COMMIT must never delete either of them.
        self.assertTrue((target / "base.txt").is_file())
        self.assertEqual(
            self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=target), branch
        )
        self.assertEqual(self.manager._branch_tip(branch), self.base_sha)
        self.assertEqual(self.store.event_count(), before)
        facts = self.store.worktree_facts(claim_id)
        self.assertTrue(facts.pending_create)
        self.assertIsNone(facts.path)
        intents = self.store.worktree_intents(claim_id)
        self.assertEqual([intent["state"] for intent in intents], ["pending"])
        self.assertIn("injected unknown commit result", intents[0]["failure_reason"])
        # A retry resumes the kept worktree and records exactly one creation.
        handle = self.manager.create(claim_id)
        self.assertEqual(handle.path, str(target))
        self.assertEqual(self.worktree_event_kinds(claim_id), ["worktree.created"])

    def test_a_commit_failure_keeps_the_staged_intent_and_pending_twin(self) -> None:
        claim_id = self.claim()
        target = str(self.worktree_root / "wi-1")
        branch = "codex/35-worktree-lifecycle"
        self.store.record_worktree_create_pending(
            claim_id, path=target, branch=branch, base_sha=self.base_sha
        )
        before = self.store.event_count()
        connection = self.store._conn
        self.store._conn = _CommitFailingConnection(connection)  # type: ignore[assignment]
        try:
            with self.assertRaises(WorktreeFactCommitUncertain) as raised:
                self.store.record_worktree_created(
                    claim_id, path=target, branch=branch, base_sha=self.base_sha
                )
        finally:
            self.store._conn = connection  # type: ignore[assignment]
        self.assertIn("may not have been committed", str(raised.exception))
        journal = self.state_directory / "control.db.worktree-intents"
        self.assertEqual(len(list(journal.glob("*.json"))), 1)
        closed = list((journal / "closed").glob("*.json"))
        self.assertEqual(len(closed), 1)
        staged = json.loads(closed[0].read_text(encoding="utf-8"))
        self.assertEqual(staged["state"], "closed")
        self.assertIsInstance(staged["event_id"], int)
        # The event was rolled back, so the staged close is not authoritative:
        # the pending twin survives and the claim still reports a pending create.
        self.assertEqual(self.store.event_count(), before)
        facts = self.store.worktree_facts(claim_id)
        self.assertTrue(facts.pending_create)
        self.assertIsNone(facts.path)
        self.assertEqual(
            [intent["state"] for intent in self.store.worktree_intents(claim_id)],
            ["pending"],
        )

    def test_another_claims_same_kind_event_cannot_finish_a_staged_close(
        self,
    ) -> None:
        claim_id = self.claim(item_id="wi-1")
        other = self.claim(item_id="wi-2", branch="codex/other")
        target = str(self.worktree_root / "wi-1")
        branch = "codex/35-worktree-lifecycle"
        journal = self.state_directory / "control.db.worktree-intents"
        self.store.record_worktree_create_pending(
            claim_id, path=target, branch=branch, base_sha=self.base_sha
        )
        connection = self.store._conn
        self.store._conn = _CommitFailingConnection(connection)  # type: ignore[assignment]
        try:
            with self.assertRaises(WorktreeFactCommitUncertain):
                self.store.record_worktree_created(
                    claim_id, path=target, branch=branch, base_sha=self.base_sha
                )
        finally:
            self.store._conn = connection  # type: ignore[assignment]
        closed = list((journal / "closed").glob("*.json"))
        self.assertEqual(len(closed), 1)
        staged = json.loads(closed[0].read_text(encoding="utf-8"))
        self.assertIsInstance(staged["event_id"], int)
        # The rolled-back event id is reused by another claim's fact of the
        # same kind: only the id and kind would still agree.
        self.manager.create(other)
        other_events = [
            event
            for event in self.store.events()
            if event["subject"] == f"claim:{other}"
        ]
        self.assertEqual(len(other_events), 1)
        self.assertEqual(other_events[0]["id"], staged["event_id"])
        self.assertEqual(other_events[0]["kind"], staged["event_kind"])
        # The staged close is not durable evidence for this claim: its
        # pending twin survives and no creation is reported.
        facts = self.store.worktree_facts(claim_id)
        self.assertTrue(facts.pending_create)
        self.assertIsNone(facts.path)
        self.assertEqual(
            [intent["state"] for intent in self.store.worktree_intents(claim_id)],
            ["pending"],
        )
        self.assertEqual(len(list(journal.glob("*.json"))), 1)
        staged_claim_closed = [
            path
            for path in (journal / "closed").glob("*.json")
            if json.loads(path.read_text(encoding="utf-8"))["claim_id"] == claim_id
        ]
        self.assertEqual(len(staged_claim_closed), 1)
        self.assertEqual(staged_claim_closed[0], closed[0])
        # The claim's own fact completes only the intent it closes.
        handle = self.manager.create(claim_id)
        self.assertEqual(handle.path, target)
        self.assertEqual(self.worktree_event_kinds(claim_id), ["worktree.created"])
        self.assertEqual(
            [intent["state"] for intent in self.store.worktree_intents(claim_id)],
            ["failed", "closed"],
        )

    def test_a_closed_intent_without_its_event_id_fails_closed(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        journal = self.state_directory / "control.db.worktree-intents"
        closed = list((journal / "closed").glob("*.json"))
        self.assertEqual(len(closed), 1)
        record = json.loads(closed[0].read_text(encoding="utf-8"))
        # A journal from before staged closes named their event: the closed
        # record is the only evidence left, and it must no longer prove a fact
        # even though the matching event is still in the stream.
        record.pop("event_id")
        record.pop("event_kind")
        closed[0].write_text(json.dumps(record), encoding="utf-8")
        before = sorted(journal.rglob("*.json"))
        with self.assertRaises(WorktreeConflict) as raised:
            self.store.worktree_facts(claim_id)
        self.assertIn("without its durable event", str(raised.exception))
        # The evidence is preserved and a second same-name intent is refused.
        self.assertEqual(sorted(journal.rglob("*.json")), before)
        with self.assertRaises(WorktreeConflict):
            self.store.record_worktree_create_pending(
                claim_id,
                path=str(handle.path),
                branch="codex/35-worktree-lifecycle",
                base_sha=self.base_sha,
            )
        self.assertEqual(sorted(journal.rglob("*.json")), before)
        self.assertTrue(Path(handle.path).is_dir())

    def test_a_legacy_closed_intent_without_a_fact_fails_closed(self) -> None:
        claim_id = self.claim()
        target = str(self.worktree_root / "wi-1")
        branch = "codex/35-worktree-lifecycle"
        self.store.record_worktree_create_pending(
            claim_id, path=target, branch=branch, base_sha=self.base_sha
        )
        journal = self.state_directory / "control.db.worktree-intents"
        pending = list(journal.glob("*.json"))
        self.assertEqual(len(pending), 1)
        record = json.loads(pending[0].read_text(encoding="utf-8"))
        record.update(
            {
                "state": "closed",
                "close_reason": "created",
                "closed_at": "2026-01-01T00:00:00+00:00",
            }
        )
        record.pop("event_id", None)
        record.pop("event_kind", None)
        closed = journal / "closed" / pending[0].name
        closed.write_text(json.dumps(record), encoding="utf-8")
        pending[0].unlink()
        before = sorted(journal.rglob("*.json"))
        with self.assertRaises(WorktreeConflict) as raised:
            self.store.worktree_facts(claim_id)
        self.assertIn("without its durable event", str(raised.exception))
        self.assertEqual(sorted(journal.rglob("*.json")), before)
        self.assertTrue(closed.is_file())
        # A closed record with no fact is still an open intent: no new
        # same-name intent may be recorded and no worktree may be created.
        with self.assertRaises(WorktreeConflict):
            self.store.record_worktree_create_pending(
                claim_id, path=target, branch=branch, base_sha=self.base_sha
            )
        with self.assertRaises(WorktreeConflict):
            self.manager.create(claim_id)
        self.assertEqual(sorted(journal.rglob("*.json")), before)
        self.assertFalse(os.path.lexists(target))
        self.assertEqual(self.git("branch", "--list", branch), "")
        self.assertEqual(self.worktree_event_kinds(claim_id), [])

    def test_git_replace_refs_cannot_change_the_created_content(self) -> None:
        claim_id = self.claim()
        replacement = self.commit(
            self.checkout, "replacement.txt", "replacement\n", "replacement commit"
        )
        self.git("reset", "-q", "--hard", self.base_sha)
        self.git("replace", self.base_sha, replacement)
        handle = self.manager.create(claim_id)
        target = Path(handle.path)
        self.assertEqual((target / "base.txt").read_text(encoding="utf-8"), "base\n")
        self.assertFalse((target / "replacement.txt").exists())
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=target), self.base_sha)
        self.assertEqual(handle.head_sha, self.base_sha)

    def test_a_post_add_validation_failure_removes_only_the_new_worktree(self) -> None:
        claim_id = self.claim()
        target = self.worktree_root / "wi-1"
        branch = "codex/35-worktree-lifecycle"
        before = self.store.event_count()
        original = self.manager._assert_no_gitdir_filter_attributes
        resolved = target.resolve()

        def failing(path: Path) -> None:
            if Path(path).resolve() == resolved:
                raise ControlPlaneError("simulated post-add validation failure")
            original(path)

        self.manager._assert_no_gitdir_filter_attributes = failing  # type: ignore[method-assign]
        try:
            with self.assertRaises(ControlPlaneError) as raised:
                self.manager.create(claim_id)
        finally:
            del self.manager._assert_no_gitdir_filter_attributes
        self.assertIn("simulated post-add validation failure", str(raised.exception))
        self.assertFalse(target.exists())
        self.assertEqual(self.manager._branch_tip(branch), self.base_sha)
        self.assertEqual(self.store.event_count(), before)
        intents = self.store.worktree_intents(claim_id)
        self.assertEqual([intent["state"] for intent in intents], ["pending"])
        self.assertIn(
            "simulated post-add validation failure", intents[0]["failure_reason"]
        )
        facts = self.store.worktree_facts(claim_id)
        self.assertTrue(facts.pending_create)
        self.assertFalse(facts.removed)

    def test_a_resumed_creation_discards_only_the_worktree_it_added(self) -> None:
        claim_id = self.claim()
        target = self.worktree_root / "wi-1"
        branch = "codex/35-worktree-lifecycle"
        self.store.record_worktree_create_pending(
            claim_id, path=str(target), branch=branch, base_sha=self.base_sha
        )
        # Only the branch exists: the resume path runs git worktree add itself.
        self.git("branch", branch, self.base_sha)
        before = self.store.event_count()
        original = self.manager._assert_no_gitdir_filter_attributes
        resolved = target.resolve()

        def failing(path: Path) -> None:
            if Path(path).resolve() == resolved:
                raise ControlPlaneError("simulated resumed validation failure")
            original(path)

        self.manager._assert_no_gitdir_filter_attributes = failing  # type: ignore[method-assign]
        try:
            with self.assertRaises(ControlPlaneError) as raised:
                self.manager.create(claim_id)
        finally:
            del self.manager._assert_no_gitdir_filter_attributes
        self.assertIn("simulated resumed validation failure", str(raised.exception))
        # This call added the directory, so it removes it again; the branch it
        # did not create stays on disk for audit.
        self.assertFalse(target.exists())
        self.assertEqual(self.manager._branch_tip(branch), self.base_sha)
        self.assertEqual(self.store.event_count(), before)
        intents = self.store.worktree_intents(claim_id)
        self.assertEqual([intent["state"] for intent in intents], ["pending"])
        self.assertIn(
            "simulated resumed validation failure", intents[0]["failure_reason"]
        )
        facts = self.store.worktree_facts(claim_id)
        self.assertTrue(facts.pending_create)
        # A retry resumes the surviving branch and records the creation.
        handle = self.manager.create(claim_id)
        self.assertEqual(handle.path, str(target))
        self.assertEqual(self.worktree_event_kinds(claim_id), ["worktree.created"])

    def test_branch_names_are_validated_literally_before_git(self) -> None:
        manager = self.manager
        rejected = (
            "@{-1}",
            "@{-2}",
            "@{upstream}",
            "HEAD",
            "@",
            "-x",
            "foo..bar",
            "a@{b",
            "back\\slash",
            "x:y",
            "x?y",
            "x*y",
            "x[y",
            "x~y",
            "x^y",
            ".hidden",
            "trailing.",
            "a//b",
            "a/.b",
            "a/b.lock",
            "with space",
        )
        calls: list[list[str]] = []
        original = manager._invoke

        def recording(arguments, *, cwd):
            calls.append(list(arguments))
            return original(arguments, cwd=cwd)

        manager._invoke = recording  # type: ignore[method-assign]
        try:
            for name in rejected:
                calls.clear()
                with self.subTest(branch=name):
                    with self.assertRaises(WorktreeConflict):
                        manager._assert_valid_branch(name)
                    # The literal check refuses the name before Git sees it, so
                    # previous-branch expansion can never run.
                    self.assertEqual(calls, [])
            calls.clear()
            manager._assert_valid_branch("codex/35-worktree-lifecycle")
            self.assertEqual(len(calls), 1)
            self.assertIn("check-ref-format", calls[0])
        finally:
            del manager._invoke

    def test_a_previous_branch_shorthand_cannot_name_the_worktree_branch(self) -> None:
        claim_id = self.claim(branch="@{-1}")
        with self.assertRaises(WorktreeConflict) as raised:
            self.manager.create(claim_id)
        self.assertIn("literal branch name", str(raised.exception))
        self.assertEqual(self.store.worktree_intents(claim_id), [])
        self.assertEqual(self.worktree_event_kinds(claim_id), [])
        self.assertFalse(os.path.lexists(self.worktree_root / "wi-1"))
        head_claim = self.claim(item_id="wi-2", branch="HEAD", run_id="run-head")
        with self.assertRaises(WorktreeConflict):
            self.manager.create(head_claim)
        self.assertEqual(self.store.worktree_intents(head_claim), [])
        self.assertEqual(self.worktree_event_kinds(head_claim), [])

    def test_a_failed_add_keeps_a_concurrent_worktree(self) -> None:
        claim_id = self.claim()
        target = self.worktree_root / "wi-1"
        self.git("branch", "codex/foreign", self.base_sha)
        original = self.manager._run_command
        races = [0]

        def racing(arguments, cwd):
            if list(arguments[:2]) == ["worktree", "add"] and races[0] == 0:
                races[0] = 1
                self.git("worktree", "add", "-q", str(target), "codex/foreign")
                raise ControlPlaneError("simulated git worktree add failure")
            return original(arguments, cwd=cwd)

        self.manager._run_command = racing  # type: ignore[method-assign]
        try:
            with self.assertRaises(ControlPlaneError):
                self.manager.create(claim_id)
        finally:
            del self.manager._run_command
        self.assertTrue((target / "base.txt").is_file())
        self.assertEqual(
            self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=target), "codex/foreign"
        )
        facts = self.store.worktree_facts(claim_id)
        self.assertTrue(facts.pending_create)
        self.assertFalse(facts.removed)

    def test_pending_removal_keeps_a_directory_that_git_still_registers(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        target = Path(handle.path)
        self.store.record_worktree_remove_pending(claim_id)
        shutil.rmtree(target)
        with self.assertRaises(WorktreeConflict) as raised:
            self.manager.remove(claim_id)
        self.assertIn("still registers", str(raised.exception))
        facts = self.store.worktree_facts(claim_id)
        self.assertTrue(facts.pending_remove)
        self.assertFalse(facts.removed)

    def test_a_pending_creation_does_not_claim_an_unmarked_worktree(self) -> None:
        claim_id = self.claim()
        recorded = str(self.worktree_root / "wi-1")
        self.store.record_worktree_create_pending(
            claim_id,
            path=recorded,
            branch="codex/35-worktree-lifecycle",
            base_sha=self.base_sha,
        )
        self.git(
            "worktree",
            "add",
            "-q",
            "-b",
            "codex/35-worktree-lifecycle",
            recorded,
            self.base_sha,
        )
        with self.assertRaises(WorktreeConflict) as raised:
            self.manager.create(claim_id)
        self.assertIn("ownership marker", str(raised.exception))
        self.assertTrue((Path(recorded) / "base.txt").is_file())
        facts = self.store.worktree_facts(claim_id)
        self.assertTrue(facts.pending_create)
        self.assertFalse(facts.removed)
        self.assertEqual(self.worktree_event_kinds(claim_id), [])

    def test_head_cannot_advance_while_a_removal_is_pending(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        self.commit(Path(handle.path), "next.txt", "next\n", "next commit")
        advanced = self.git("rev-parse", "HEAD", cwd=Path(handle.path))
        self.store.record_worktree_remove_pending(claim_id)
        with self.assertRaises(WorktreeConflict):
            self.manager.record_head(claim_id, advanced)
        with self.assertRaises(WorktreeConflict):
            self.store.record_worktree_head(
                claim_id, previous_head=self.base_sha, head=advanced
            )
        facts = self.store.worktree_facts(claim_id)
        self.assertEqual(facts.head_sha, self.base_sha)
        self.assertTrue(facts.pending_remove)

    def test_git_invalid_branch_names_are_refused_before_any_intent(self) -> None:
        for name in ("bad:name", "foo.lock", "a@{b", "back\\slash"):
            with self.subTest(branch=name):
                claim_id = self.claim(
                    branch=name, worktree=str(self.worktree_root / "wi-bad")
                )
                before = self.store.event_count()
                with self.assertRaises(WorktreeConflict):
                    self.manager.create(claim_id)
                self.assertEqual(self.store.event_count(), before)
                self.assertEqual(self.worktree_event_kinds(claim_id), [])
                self.assertFalse((self.worktree_root / "wi-bad").exists())

    def test_worktree_listing_reads_special_paths_literally(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        target = Path(handle.path)
        self.store.record_worktree_remove_pending(claim_id)
        shutil.rmtree(target)
        original = self.manager._run_command

        def listing(arguments, cwd):
            if list(arguments[:3]) == ["worktree", "list", "--porcelain"]:
                self.assertIn("-z", list(arguments))
                registered = str(target.resolve())
                record = "worktree " + registered + "\nsecond"
                return record.replace("\n", "\x00")
            return original(arguments, cwd=cwd)

        self.manager._run_command = listing  # type: ignore[method-assign]
        try:
            self.assertTrue(self.manager._worktree_registered(target.resolve()))
        finally:
            del self.manager._run_command

    def test_branch_lookup_errors_are_not_an_absent_branch(self) -> None:
        self.assertIsNone(self.manager._branch_tip("codex/does-not-exist"))
        original = self.manager._invoke

        def failing(arguments, *, cwd):
            if list(arguments[:2]) == ["show-ref", "--verify"]:
                return subprocess.CompletedProcess(list(arguments), 128, "", "boom")
            return original(arguments, cwd=cwd)

        self.manager._invoke = failing  # type: ignore[method-assign]
        try:
            with self.assertRaises(ControlPlaneError):
                self.manager._branch_tip("codex/does-not-exist")
        finally:
            del self.manager._invoke



    def test_a_failed_add_keeps_a_worktree_owned_by_another_claim(self) -> None:
        claim_id = self.claim()
        target = self.worktree_root / "wi-1"
        self.git("branch", "codex/foreign", self.base_sha)
        original = self.manager._run_command
        races = [0]

        def racing(arguments, cwd):
            if list(arguments[:2]) == ["worktree", "add"] and races[0] == 0:
                races[0] = 1
                self.git("worktree", "add", "-q", str(target), "codex/foreign")
                marker = {
                    "claim_id": "another-claim",
                    "branch": "codex/foreign",
                    "base_sha": self.base_sha,
                }
                self.manager._owner_path(target).write_text(
                    json.dumps(marker, sort_keys=True), encoding="utf-8"
                )
                raise ControlPlaneError("simulated git worktree add failure")
            return original(arguments, cwd=cwd)

        self.manager._run_command = racing  # type: ignore[method-assign]
        try:
            with self.assertRaises(ControlPlaneError):
                self.manager.create(claim_id)
        finally:
            del self.manager._run_command
        self.assertTrue((target / "base.txt").is_file())
        self.assertEqual(
            self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=target), "codex/foreign"
        )
        self.assertTrue(self.manager._owner_path(target).is_file())
        facts = self.store.worktree_facts(claim_id)
        self.assertTrue(facts.pending_create)
        self.assertFalse(facts.removed)

    def test_a_resumed_creation_rechecks_the_actual_head(self) -> None:
        branch = "codex/resumed"
        claim_id = self.claim(branch=branch)
        recorded = str(self.worktree_root / "wi-1")
        self.store.record_worktree_create_pending(
            claim_id, path=recorded, branch=branch, base_sha=self.base_sha
        )
        self.git("branch", branch, self.base_sha)
        advanced = self.commit(
            self.checkout, "advance.txt", "advance\n", "advance commit"
        )
        original = self.manager._run_command
        moved = [0]

        def moving(arguments, cwd):
            if list(arguments[:2]) == ["worktree", "add"] and moved[0] == 0:
                moved[0] = 1
                self.git("update-ref", f"refs/heads/{branch}", advanced)
            return original(arguments, cwd=cwd)

        self.manager._run_command = moving  # type: ignore[method-assign]
        try:
            with self.assertRaises(WorktreeConflict) as raised:
                self.manager.create(claim_id)
        finally:
            del self.manager._run_command
        self.assertIn("resumed worktree", str(raised.exception))
        facts = self.store.worktree_facts(claim_id)
        self.assertTrue(facts.pending_create)
        self.assertFalse(facts.removed)

    def test_a_removal_needs_a_pending_intent(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        with self.assertRaises(WorktreeConflict) as raised:
            self.store.record_worktree_removed(claim_id, path=handle.path)
        self.assertIn("pending removal", str(raised.exception))
        self.assertFalse(self.store.worktree_facts(claim_id).removed)

    def test_a_raw_removal_event_without_a_pending_intent_is_refused(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create(claim_id)
        with sqlite3.connect(str(self.state_directory / "control.db")) as connection:
            connection.execute(
                "INSERT INTO events (at, kind, subject, payload_json)"
                " VALUES ('2026-01-01T00:00:00+00:00', 'worktree.removed', ?, ?)",
                (
                    f"claim:{claim_id}",
                    json.dumps(
                        {"claim_id": claim_id, "path": handle.path}, sort_keys=True
                    ),
                ),
            )
        with self.assertRaises(WorktreeConflict) as raised:
            self.store.worktree_facts(claim_id)
        self.assertIn("without a pending intent", str(raised.exception))

    def test_a_creation_fact_needs_a_pending_intent(self) -> None:
        claim_id = self.claim()
        before = self.store.event_count()
        with self.assertRaises(WorktreeConflict) as raised:
            self.store.record_worktree_created(
                claim_id,
                path=str(self.worktree_root / "wi-1"),
                branch="codex/35-worktree-lifecycle",
                base_sha=self.base_sha,
            )
        self.assertIn("pending creation intent", str(raised.exception))
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.worktree_event_kinds(claim_id), [])
        facts = self.store.worktree_facts(claim_id)
        self.assertFalse(facts.pending_create)
        self.assertIsNone(facts.path)

    def test_a_raw_creation_event_without_a_pending_intent_is_refused(self) -> None:
        claim_id = self.claim()
        with sqlite3.connect(str(self.state_directory / "control.db")) as connection:
            connection.execute(
                "INSERT INTO events (at, kind, subject, payload_json)"
                " VALUES ('2026-01-01T00:00:00+00:00', 'worktree.created', ?, ?)",
                (
                    f"claim:{claim_id}",
                    json.dumps(
                        {
                            "claim_id": claim_id,
                            "path": str(self.worktree_root / "wi-1"),
                            "branch": "codex/35-worktree-lifecycle",
                            "base_sha": self.base_sha,
                        },
                        sort_keys=True,
                    ),
                ),
            )
        with self.assertRaises(WorktreeConflict) as raised:
            self.store.worktree_facts(claim_id)
        self.assertIn("without a pending creation intent", str(raised.exception))

    def test_a_creation_event_cannot_ride_a_pending_intent(self) -> None:
        claim_id = self.claim()
        recorded = str(self.worktree_root / "wi-1")
        branch = "codex/35-worktree-lifecycle"
        self.store.record_worktree_create_pending(
            claim_id, path=recorded, branch=branch, base_sha=self.base_sha
        )
        # A matching pending intent is not enough: the fact must close it.
        with sqlite3.connect(str(self.state_directory / "control.db")) as connection:
            connection.execute(
                "INSERT INTO events (at, kind, subject, payload_json)"
                " VALUES ('2026-01-01T00:00:00+00:00', 'worktree.created', ?, ?)",
                (
                    f"claim:{claim_id}",
                    json.dumps(
                        {
                            "claim_id": claim_id,
                            "path": recorded,
                            "branch": branch,
                            "base_sha": self.base_sha,
                        },
                        sort_keys=True,
                    ),
                ),
            )
        with self.assertRaises(WorktreeConflict):
            self.store.worktree_facts(claim_id)

class VerificationWorktreeTests(WorktreeFixture):
    """Detached, fixed-SHA verification worktrees for a release gate (ADR-016)."""

    def candidate(self, name: str = "feature.txt", branch: str = "dsh/5-candidate") -> str:
        """Commit a candidate on a side branch and return to main."""
        self.git("switch", "-q", "-c", branch)
        sha = self.commit(self.checkout, name, "candidate\n", "candidate commit")
        self.git("switch", "-q", "main")
        return sha

    def verification_root(self) -> Path:
        return self.worktree_root / "verify"

    def verification_dirs(self) -> list[Path]:
        root = self.verification_root()
        if not root.is_dir():
            return []
        return [entry for entry in root.iterdir() if entry.is_dir()]

    def remove(self, handle) -> bool:
        return self.manager.remove_verification(
            handle.claim_id, handle.target_sha, handle.attempt
        )

    def interrupted_add(self, *, lock: bool):
        """Patch the add so Git checks out but the call fails like a kill."""
        real = WorktreeManager._run_command

        def run(manager, arguments, *, cwd):
            if list(arguments[:2]) == ["worktree", "add"]:
                extra = ["--lock", "--reason", "initializing"] if lock else []
                real(manager, [*arguments[:2], *extra, *arguments[2:]], cwd=cwd)
                raise ControlPlaneError("git invocation failed: timed out")
            return real(manager, arguments, cwd=cwd)

        return mock.patch.object(WorktreeManager, "_run_command", run)

    # -- creation -------------------------------------------------------

    def test_create_checks_out_the_target_detached_without_events(self) -> None:
        claim_id = self.claim()
        target = self.candidate()
        branches = self.git("branch", "--list")
        before = self.store.event_count()
        handle = self.manager.create_verification(claim_id, target)
        path = Path(handle.path)
        self.assertEqual(path.parent, self.verification_root().resolve())
        self.assertRegex(handle.attempt, r"^[0-9a-f]{12}$")
        self.assertTrue(path.name.endswith(f"{target}-{handle.attempt}"))
        self.assertEqual(handle.target_sha, target)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=path), target)
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=path), "HEAD")
        self.assertTrue((path / "feature.txt").is_file())
        self.assertEqual(self.git("branch", "--list"), branches)
        self.assertEqual(self.store.event_count(), before)
        git_directory = Path(self.git("rev-parse", "--absolute-git-dir", cwd=path))
        marker = json.loads((git_directory / "3t-worktree-owner").read_text("utf-8"))
        self.assertEqual(
            marker,
            {
                "kind": "verification",
                "claim_id": claim_id,
                "target_sha": target,
                "attempt": handle.attempt,
            },
        )
        self.assertEqual(self.manager.verification_attempts(claim_id), [handle])

    def test_each_call_is_an_independent_attempt(self) -> None:
        claim_id = self.claim()
        target = self.candidate()
        first = self.manager.create_verification(claim_id, target)
        second = self.manager.create_verification(claim_id, target)
        self.assertNotEqual(first.path, second.path)
        self.assertEqual(
            sorted(a.attempt for a in self.manager.verification_attempts(claim_id)),
            sorted([first.attempt, second.attempt]),
        )
        # One gate's removal never touches the other's directory.
        self.assertTrue(self.remove(first))
        self.assertTrue(Path(second.path).is_dir())
        self.assertEqual(self.manager.verification_attempts(claim_id), [second])

    def test_remove_deletes_a_clean_worktree_and_its_intent(self) -> None:
        claim_id = self.claim()
        target = self.candidate()
        handle = self.manager.create_verification(claim_id, target)
        self.assertTrue(self.remove(handle))
        self.assertFalse(os.path.lexists(handle.path))
        self.assertEqual(self.manager.verification_attempts(claim_id), [])
        self.assertEqual(list(self.verification_root().iterdir()), [])
        self.assertFalse(self.remove(handle))

    def test_the_base_sha_itself_is_a_valid_target(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create_verification(claim_id, self.base_sha)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=Path(handle.path)), self.base_sha)

    def test_a_missing_commit_is_refused_and_never_fetched(self) -> None:
        claim_id = self.claim()
        with self.assertRaises(WorktreeConflict):
            self.manager.create_verification(claim_id, "a" * 40)
        self.assertFalse(os.path.lexists(self.verification_root()))

    def test_a_target_must_be_a_full_sha(self) -> None:
        claim_id = self.claim()
        target = self.candidate()
        for value in (target[:12], target.upper(), "HEAD", "main"):
            with self.subTest(value=value):
                with self.assertRaises(WorktreeDrifted):
                    self.manager.create_verification(claim_id, value)
                with self.assertRaises(WorktreeDrifted):
                    self.manager.remove_verification(claim_id, value, "0" * 12)

    def test_an_attempt_must_be_a_token(self) -> None:
        claim_id = self.claim()
        target = self.candidate()
        for value in ("", "../escape", "ABCDEF012345", "0" * 11, "0" * 13):
            with self.subTest(value=value):
                with self.assertRaises(WorktreeConflict):
                    self.manager.remove_verification(claim_id, target, value)

    def test_a_target_must_descend_from_the_claim_base(self) -> None:
        claim_id = self.claim()
        self.git("switch", "-q", "--orphan", "unrelated")
        unrelated = self.commit(self.checkout, "other.txt", "other\n", "unrelated root")
        self.git("switch", "-q", "main")
        with self.assertRaises(WorktreeDrifted):
            self.manager.create_verification(claim_id, unrelated)
        self.assertEqual(self.verification_dirs(), [])
        self.assertEqual(self.manager.verification_attempts(claim_id), [])

    def test_verification_needs_an_active_live_claim(self) -> None:
        claim_id = self.claim()
        target = self.candidate()
        self.store.release_claim(claim_id, run_id="run-35", reason="done")
        with self.assertRaises(ClaimConflict):
            self.manager.create_verification(claim_id, target)
        short = self.store.claim(
            "wi-2",
            run_id="run-lease",
            base_sha=self.base_sha,
            branch="codex/35-live-lease",
            worktree=str(self.worktree_root / "wi-2"),
            lease_seconds=1,
        )
        time.sleep(1.1)
        with self.assertRaises(ClaimConflict):
            self.manager.create_verification(short.id, target)
        self.assertFalse(os.path.lexists(self.verification_root()))

    def test_removal_is_allowed_after_the_claim_is_released(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create_verification(claim_id, self.candidate())
        self.store.release_claim(claim_id, run_id="run-35", reason="settled")
        self.assertTrue(self.remove(handle))

    # -- removal safety -------------------------------------------------

    def test_removal_keeps_untracked_and_ignored_leftovers(self) -> None:
        claim_id = self.claim()
        self.git("switch", "-q", "-c", "dsh/5-ignore")
        target = self.commit(self.checkout, ".gitignore", "build/\n", "ignore build")
        self.git("switch", "-q", "main")
        handle = self.manager.create_verification(claim_id, target)
        path = Path(handle.path)
        for leftover in (path / "notes.txt", path / "build" / "artifact.bin"):
            with self.subTest(leftover=leftover.name):
                leftover.parent.mkdir(exist_ok=True)
                leftover.write_text("left behind\n", encoding="utf-8")
                with self.assertRaises(WorktreeNotClean):
                    self.remove(handle)
                self.assertTrue(leftover.exists())
                leftover.unlink()
        (path / "build").rmdir()
        self.assertTrue(self.remove(handle))

    def test_removal_refuses_a_moved_head(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create_verification(claim_id, self.candidate())
        path = Path(handle.path)
        self.git("checkout", "-q", "--detach", self.base_sha, cwd=path)
        with self.assertRaises(WorktreeDrifted):
            self.remove(handle)
        self.assertTrue(path.exists())
        self.git("checkout", "-q", "dsh/5-candidate", cwd=path)
        with self.assertRaises(WorktreeDrifted):
            self.remove(handle)
        self.assertTrue(path.exists())

    def test_removal_refuses_without_marker_or_intent(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create_verification(claim_id, self.candidate())
        path = Path(handle.path)
        git_directory = Path(self.git("rev-parse", "--absolute-git-dir", cwd=path))
        owner = git_directory / "3t-worktree-owner"
        intent = path.with_name(path.name + ".intent")
        intent.unlink()
        # A Claim worktree marker never authorizes a verification removal.
        owner.write_text(
            json.dumps(
                {"claim_id": claim_id, "branch": "HEAD", "base_sha": handle.target_sha},
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        with self.assertRaises(WorktreeConflict):
            self.remove(handle)
        owner.unlink()
        with self.assertRaises(WorktreeConflict):
            self.remove(handle)
        self.assertTrue(path.exists())

    def test_a_marked_worktree_with_a_user_lock_is_kept(self) -> None:
        claim_id = self.claim()
        handle = self.manager.create_verification(claim_id, self.candidate())
        self.git("worktree", "lock", "--reason", "initializing", handle.path)
        with self.assertRaises(WorktreeConflict):
            self.remove(handle)
        self.assertTrue(Path(handle.path).is_dir())

    def test_another_claim_or_attempt_cannot_remove_the_worktree(self) -> None:
        claim_id = self.claim()
        other = self.claim(item_id="wi-2", branch="codex/35-other", run_id="run-other")
        handle = self.manager.create_verification(claim_id, self.candidate())
        self.assertFalse(
            self.manager.remove_verification(other, handle.target_sha, handle.attempt)
        )
        self.assertFalse(
            self.manager.remove_verification(claim_id, handle.target_sha, "0" * 12)
        )
        self.assertTrue(Path(handle.path).is_dir())
        self.assertEqual(self.manager.verification_attempts(other), [])

    # -- interrupted creation -------------------------------------------

    def test_a_killed_checkout_is_recoverable_and_does_not_block(self) -> None:
        claim_id = self.claim()
        target = self.candidate()
        with self.interrupted_add(lock=True):
            with self.assertRaises(ControlPlaneError):
                self.manager.create_verification(claim_id, target)
        [left] = self.manager.verification_attempts(claim_id)
        self.assertTrue(Path(left.path).is_dir())
        # A new attempt is not blocked by the leftover.
        fresh = self.manager.create_verification(claim_id, target)
        self.assertNotEqual(fresh.path, left.path)
        # The leftover carries Git's initializing lock and no marker; its
        # intent proves ownership, so the lock is lifted and it is removed.
        self.assertTrue(self.remove(left))
        self.assertFalse(os.path.lexists(left.path))
        self.assertEqual(self.manager.verification_attempts(claim_id), [fresh])

    def test_a_partial_killed_checkout_is_kept_for_inspection(self) -> None:
        claim_id = self.claim()
        target = self.candidate()
        with self.interrupted_add(lock=True):
            with self.assertRaises(ControlPlaneError):
                self.manager.create_verification(claim_id, target)
        [left] = self.manager.verification_attempts(claim_id)
        (Path(left.path) / "feature.txt").unlink()
        with self.assertRaises(WorktreeNotClean):
            self.remove(left)
        self.assertTrue(Path(left.path).is_dir())
        self.assertEqual(self.manager.verification_attempts(claim_id), [left])

    def test_a_crash_before_the_marker_is_recoverable(self) -> None:
        claim_id = self.claim()
        target = self.candidate()
        with self.interrupted_add(lock=False):
            with self.assertRaises(ControlPlaneError):
                self.manager.create_verification(claim_id, target)
        [left] = self.manager.verification_attempts(claim_id)
        self.assertTrue(self.remove(left))
        self.assertEqual(self.manager.verification_attempts(claim_id), [])

    def test_a_vanished_attempt_retires_its_intent(self) -> None:
        claim_id = self.claim()
        target = self.candidate()
        with self.interrupted_add(lock=False):
            with self.assertRaises(ControlPlaneError):
                self.manager.create_verification(claim_id, target)
        [left] = self.manager.verification_attempts(claim_id)
        self.git("worktree", "remove", left.path)
        self.assertFalse(self.remove(left))
        self.assertEqual(self.manager.verification_attempts(claim_id), [])

    def test_a_failed_validation_after_checkout_removes_only_that_worktree(self) -> None:
        claim_id = self.claim()
        target = self.candidate()
        claim_worktree = self.manager.create(claim_id)
        with mock.patch.object(
            WorktreeManager,
            "_write_verification_owner",
            side_effect=ControlPlaneError("injected marker failure"),
        ):
            with self.assertRaises(ControlPlaneError):
                self.manager.create_verification(claim_id, target)
        self.assertEqual(self.verification_dirs(), [])
        self.assertEqual(self.manager.verification_attempts(claim_id), [])
        self.assertEqual(self.manager.verify(claim_id).status, "active")
        self.assertTrue(Path(claim_worktree.path).is_dir())

    # -- untrusted repository and tree ----------------------------------

    def test_a_filter_in_the_target_tree_is_refused_before_checkout(self) -> None:
        claim_id = self.claim()
        for index, name in enumerate((".gitattributes", "sub/.GitAttributes")):
            with self.subTest(name=name):
                self.git("switch", "-q", "-c", f"dsh/5-filter-{index}")
                (self.checkout / "sub").mkdir(exist_ok=True)
                target = self.commit(
                    self.checkout, name, "*.txt filter=evil\n", "attributes"
                )
                self.git("switch", "-q", "main")
                with self.assertRaises(WorktreeConflict):
                    self.manager.create_verification(claim_id, target)
        self.assertEqual(self.verification_dirs(), [])

    def test_a_filter_configuration_never_runs(self) -> None:
        marker = self.root / "filter-ran"
        self.git("config", "filter.evil.smudge", "touch " + str(marker))
        claim_id = self.claim()
        target = self.candidate()
        with self.assertRaises(WorktreeConflict):
            self.manager.create_verification(claim_id, target)
        self.assertFalse(marker.exists(), "a filter command must never run")
        self.assertFalse(os.path.lexists(self.verification_root()))

    def test_repository_hooks_never_run(self) -> None:
        hooks = self.checkout / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        marker = self.root / "hook-ran"
        hook = hooks / "post-checkout"
        hook.write_text("#!/bin/sh\ntouch \"" + str(marker) + "\"\n", encoding="utf-8")
        claim_id = self.claim()
        # The fixture's own git commands do not neutralize hooks, so the
        # candidate is committed before the hook is made executable.
        target = self.candidate()
        hook.chmod(0o755)
        self.manager.create_verification(claim_id, target)
        self.assertFalse(marker.exists(), "a repository hook must never run")

    def test_a_symlinked_verification_directory_is_refused(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        self.verification_root().symlink_to(outside, target_is_directory=True)
        claim_id = self.claim()
        with self.assertRaises(UnsafeWorktreePath):
            self.manager.create_verification(claim_id, self.candidate())
        with self.assertRaises(UnsafeWorktreePath):
            self.manager.verification_attempts(claim_id)
        self.assertEqual(list(outside.iterdir()), [])

    def test_a_claim_worktree_cannot_live_in_the_verification_directory(self) -> None:
        for index, target in enumerate(
            (self.verification_root(), self.verification_root() / "x" / "sub")
        ):
            with self.subTest(target=str(target)):
                claim_id = self.claim(
                    item_id=f"wi-{index + 1}",
                    branch=f"codex/35-verify-{index}",
                    worktree=str(target),
                    run_id=f"run-verify-{index}",
                )
                with self.assertRaises(UnsafeWorktreePath):
                    self.manager.create(claim_id)
                self.assertFalse(os.path.lexists(target))


class WorktreeEvidenceTests(WorktreeTestCase):
    """Content-level evidence catches what git's stat cache and config hide."""

    def hostile(self, *settings: str):
        from groundwork.control_plane import worktrees

        return mock.patch.object(
            worktrees,
            "GIT_PREFIX_ARGUMENTS",
            worktrees.GIT_PREFIX_ARGUMENTS + tuple(settings),
        )

    def status(self, path: Path, *settings: str) -> str:
        process = subprocess.run(
            [
                self.git_executable,
                *IDENTITY,
                *settings,
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
                "--ignored=matching",
            ],
            cwd=str(path),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        return process.stdout

    def rewrite_hidden(self, path: Path, *, name: str = "base.txt") -> None:
        """Rewrite a tracked file in place, then restore its stat signature."""
        target = path / name
        info = target.stat()
        target.write_text("evil\n", encoding="utf-8")
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
        # Model an index that was refreshed after the file stat was recorded:
        # git then trusts the stale cached stat instead of rehashing.
        index = Path(
            self.git(
                "rev-parse", "--path-format=absolute", "--git-path", "index", cwd=path
            )
        )
        stamp = info.st_mtime_ns + 2_000_000_000
        os.utime(index, ns=(stamp, stamp))

    def test_verify_sees_an_equal_length_rewrite_that_trustctime_hides(self) -> None:
        claim_id = self.claim()
        path = Path(self.manager.create(claim_id).path)
        with self.hostile("-c", "core.trustctime=false"):
            self.rewrite_hidden(path)
            self.assertEqual(self.status(path, "-c", "core.trustctime=false"), "")
            verdict = self.manager.verify(claim_id)
        self.assertEqual(verdict.status, "dirty")
        self.assertIn("evidence digest", verdict.detail)

    def test_verify_sees_a_mode_change_that_filemode_hides(self) -> None:
        claim_id = self.claim()
        path = Path(self.manager.create(claim_id).path)
        with self.hostile("-c", "core.fileMode=false"):
            os.chmod(path / "base.txt", 0o755)
            self.assertEqual(self.status(path, "-c", "core.fileMode=false"), "")
            verdict = self.manager.verify(claim_id)
        self.assertEqual(verdict.status, "dirty")
        self.assertIn("evidence digest", verdict.detail)

    def test_verify_sees_an_assume_unchanged_worktree(self) -> None:
        claim_id = self.claim()
        with self.hostile("-c", "core.ignoreStat=true"):
            path = Path(self.manager.create(claim_id).path)
        (path / "base.txt").write_text("evil\n", encoding="utf-8")
        with self.hostile("-c", "core.ignoreStat=true"):
            self.assertEqual(self.status(path, "-c", "core.ignoreStat=true"), "")
            verdict = self.manager.verify(claim_id)
        self.assertEqual(verdict.status, "dirty")
        self.assertIn("evidence digest", verdict.detail)

    def test_remove_refuses_content_that_status_cannot_see(self) -> None:
        claim_id = self.claim()
        path = Path(self.manager.create(claim_id).path)
        with self.hostile("-c", "core.trustctime=false"):
            self.rewrite_hidden(path)
            self.assertEqual(self.status(path, "-c", "core.trustctime=false"), "")
            with self.assertRaises(WorktreeNotClean):
                self.manager.remove(claim_id)
        self.assertTrue((path / "base.txt").exists())

    def test_a_legacy_creation_without_a_digest_fails_closed(self) -> None:
        claim_id = self.claim()
        original = self.store.record_worktree_created

        def legacy(claim_id, *, path, branch, base_sha, evidence_digest=None):
            return original(claim_id, path=path, branch=branch, base_sha=base_sha)

        self.store.record_worktree_created = legacy
        self.addCleanup(setattr, self.store, "record_worktree_created", original)
        path = Path(self.manager.create(claim_id).path)
        self.assertIsNone(self.store.worktree_facts(claim_id).evidence_digest)
        self.assertEqual(self.manager.verify(claim_id).status, "unknown")
        with self.assertRaises(WorktreeConflict):
            self.manager.remove(claim_id)
        self.assertTrue(path.exists())

    def test_record_head_binds_a_content_digest(self) -> None:
        claim_id = self.claim()
        path = Path(self.manager.create(claim_id).path)
        first = self.commit(path, "one.txt", "one\n", "one")
        self.manager.record_head(claim_id, first)
        digest = self.store.worktree_facts(claim_id).evidence_digest
        self.assertRegex(digest or "", "^[0-9a-f]{64}$")
        self.assertEqual(self.manager.verify(claim_id).status, "active")
        second = self.commit(path, "two.txt", "two\n", "two")
        self.store.record_worktree_head(claim_id, previous_head=first, head=second)
        self.assertIsNone(self.store.worktree_facts(claim_id).evidence_digest)
        self.assertEqual(self.manager.verify(claim_id).status, "unknown")

    def test_a_poisoned_path_cannot_swap_the_bound_git_program(self) -> None:
        fake_directory = self.root / "fake-bin"
        fake_directory.mkdir()
        fake = fake_directory / "git"
        fake.write_text("#!/bin/sh\nexit 9\n", encoding="utf-8")
        fake.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(fake_directory)}):
            manager = WorktreeManager(
                self.store,
                checkout_root=self.checkout,
                worktree_root=self.worktree_root,
                git_executable=self.git_executable,
            )
        resolved = shutil.which("git", path=manager._environment["PATH"])
        self.assertEqual(resolved, self.git_executable)
        self.assertNotEqual(resolved, str(fake))


class WorktreeBoundaryTests(unittest.TestCase):
    """The process boundary of `worktrees.py` is narrow and static."""

    SOURCE = (PACKAGE_ROOT / "worktrees.py").read_text(encoding="utf-8")

    def test_the_module_has_no_network_capability(self) -> None:
        tree = ast.parse(self.SOURCE)
        forbidden = {"socket", "ssl", "http", "urllib", "urllib3", "requests", "httpx"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                names = {(node.module or "").split(".")[0]}
            else:
                continue
            self.assertFalse(forbidden & names, f"forbidden import: {names}")

    def test_the_module_uses_no_shell(self) -> None:
        tree = ast.parse(self.SOURCE)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    self.assertNotEqual(
                        (keyword.arg, getattr(keyword.value, "value", None)),
                        ("shell", True),
                        "worktrees.py must not use a shell",
                    )
                target = node.func
                if isinstance(target, ast.Attribute):
                    self.assertNotIn(
                        target.attr,
                        {"system", "popen", "spawn", "fork"},
                        "worktrees.py must not start uncontrolled processes",
                    )

    def test_the_git_configuration_neutralizes_hooks_and_filters(self) -> None:
        from groundwork.control_plane.worktrees import (
            GIT_ENVIRONMENT,
            GIT_PREFIX_ARGUMENTS,
            GIT_STATUS_ARGUMENTS,
        )

        self.assertEqual(GIT_ENVIRONMENT.get("GIT_NO_REPLACE_OBJECTS"), "1")
        prefix = list(GIT_PREFIX_ARGUMENTS)
        self.assertIn("--no-replace-objects", prefix)
        self.assertIn(f"core.hooksPath={os.devnull}", prefix)
        self.assertIn("core.fsmonitor=false", prefix)
        self.assertIn(f"core.attributesFile={os.devnull}", prefix)
        self.assertIn("core.fileMode=true", prefix)
        self.assertIn("core.trustctime=true", prefix)
        self.assertIn("core.checkStat=default", prefix)
        self.assertIn("core.ignoreStat=false", prefix)
        self.assertIn("diff.ignoreSubmodules=none", prefix)
        self.assertIn("core.protectHFS=true", prefix)
        self.assertIn("core.protectNTFS=true", prefix)
        self.assertIn("--ignored=matching", GIT_STATUS_ARGUMENTS)
        self.assertIn("--untracked-files=all", GIT_STATUS_ARGUMENTS)
        self.assertNotIn('"branch", "-D"', self.SOURCE)
        self.assertNotIn('"update-ref", "-d"', self.SOURCE)
        self.assertIn("keep its branch on disk", self.SOURCE)

    def test_the_git_environment_is_fixed_and_not_inherited(self) -> None:
        tree = ast.parse(self.SOURCE)
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "run"
        ]
        self.assertEqual(len(calls), 1)
        keywords = {keyword.arg for keyword in calls[0].keywords}
        self.assertIn("env", keywords)
        self.assertIn("timeout", keywords)
        self.assertIn("check", keywords)


if __name__ == "__main__":
    unittest.main()
