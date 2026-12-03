#!/usr/bin/env python3
"""Behavioural tests for the engine adapters (E1 evidence 4, Issue #42).

Coverage: contract validation; every outcome the deterministic stub can produce;
truthful recording by the orchestrator (transitions, artifacts as digests, never
contents); the real local tool against temporary git repositories; the takeover
drill; and the package boundary (no network, no shell, one subprocess module).
"""

from __future__ import annotations

import ast
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.policy_support import write_policy_fixture

BASE_SHA = "b" * 40
PROMPT_DIGEST = "d" * 64
MODEL_IDENTITY = "deterministic-stub"
ROLE_PACKAGE_VERSION = "e1-evidence-4"
TOOLSET_VERSION = "local-tools-v1"
ENGINES = Path(__file__).resolve().parents[2] / "src" / "groundwork" / "engines"

from groundwork.control_plane import (
    MIGRATIONS,
    SCHEMA_VERSION,
    ClaimConflict,
    ClaimExpired,
    ControlPlaneError,
    ControlStore,
)
from groundwork.engines import (
    ArtifactStep,
    CancelStep,
    CancelToken,
    CrashStep,
    DeterministicStubEngine,
    EngineArtifact,
    EngineCancelled,
    EngineCrashed,
    EngineOrchestrator,
    EngineRequest,
    EngineResult,
    EngineTimeout,
    FailStep,
    InvalidEngineResult,
    LocalPatchEngine,
    PartialStep,
    SimulateStep,
    SucceedStep,
)

import groundwork.engines.local_patch as local_patch


def seed_store(store: ControlStore) -> None:
    """One migrated store with a frozen envelope, graph and READY work item."""
    store.migrate()
    store.record_requirement(
        "req-42", title="engine adapters", contract_digest="c" * 64, version=3
    )
    store.register_envelope(
        "env-42",
        requirement_id="req-42",
        version=2,
        risk_ceiling="R2",
        max_work_items=8,
        allowed_issue_classes=("agent-implementation",),
        closure_authority="human",
        closure_policies=(),
        budget={"rounds": 2},
    )
    store.freeze_envelope("env-42")
    store.create_work_graph(
        "graph-42", requirement_id="req-42", envelope_id="env-42", version=2
    )
    store.add_work_item(
        "wi-1", graph_id="graph-42", title="engine", issue_class="agent-implementation"
    )
    store.transition_work_item("wi-1", "READY")


class EngineTestCase(unittest.TestCase):
    """A store with one claimed work item and an orchestrator with stable run ids."""

    base_sha = BASE_SHA

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="engine-tests-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.base_sha = BASE_SHA
        self.prepare_checkout()
        self.policy_directory = self.root / "policy"
        self.policy_directory.mkdir()
        write_policy_fixture(self.policy_directory)
        self.store = ControlStore(
            self.root / "control.db",
            checkout_root=self.checkout,
            policy_root=self.policy_directory,
        )
        self.addCleanup(self.store.close)
        seed_store(self.store)
        self.claim = self.store.claim(
            "wi-1",
            run_id="run-1",
            base_sha=self.base_sha,
            branch="codex/42-engine-adapter",
            worktree=str(self.checkout),
            lease_seconds=600,
        )
        self._runs = 1
        self.run_id = "run-1"
        self.orchestrator = EngineOrchestrator(self.store)

    def prepare_checkout(self) -> None:
        """Hook: subclasses may turn the checkout into a real git repository."""

    def next_claim(self) -> str:
        """Take the lease over for the next run identity (Issue #38 semantics)."""
        self._runs += 1
        run_id = f"run-{self._runs}"
        self.store._conn.execute(
            "UPDATE claims SET lease_expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", self.claim.id),
        )
        self.claim = self.store.take_over(
            self.claim.id,
            run_id=run_id,
            base_sha=self.base_sha,
            branch="codex/42-engine-adapter",
            worktree=str(self.checkout),
            lease_seconds=600,
        )
        self.run_id = run_id
        return self.claim.id

    def request(self, **overrides: object) -> EngineRequest:
        values: dict[str, object] = {
            "run_id": self.run_id,
            "work_item_id": "wi-1",
            "base_sha": self.base_sha,
            "worktree": str(self.checkout),
            "timeout_seconds": 5.0,
            "permissions": ("read_files", "write_worktree", "run_tests", "run_git"),
            "model_identity": MODEL_IDENTITY,
            "role_package_version": ROLE_PACKAGE_VERSION,
            "toolset_version": TOOLSET_VERSION,
            "prompt_digest": PROMPT_DIGEST,
        }
        values.update(overrides)
        return EngineRequest(**values)  # type: ignore[arg-type]

    def run_stub(self, *plan: object, cancel=None, **overrides: object):
        stub = DeterministicStubEngine(plan)
        return self.orchestrator.execute(
            self.request(**overrides), stub, claim_id=self.claim.id, cancel=cancel
        )


class ContractTests(EngineTestCase):
    def test_request_validation(self) -> None:
        cases = {
            "short_sha": {"base_sha": "b" * 12},
            "unknown_permission": {"permissions": ("network", "teleport")},
            "empty_permissions": {"permissions": ()},
            "zero_timeout": {"timeout_seconds": 0},
            "bad_digest": {"prompt_digest": "d" * 6},
            "none_with_other": {"permissions": ("none", "read_files")},
            "empty_model_identity": {"model_identity": "  "},
            "long_role_package": {"role_package_version": "r" * 201},
            "missing_toolset": {"toolset_version": None},
            "blank_run_id": {"run_id": "  "},
        }
        for label, overrides in cases.items():
            with self.subTest(label):
                with self.assertRaises(InvalidEngineResult):
                    self.request(**overrides)

    def test_result_and_artifact_validation(self) -> None:
        for bad in (
            lambda: EngineResult(outcome="finished"),
            lambda: EngineResult(outcome="succeeded"),
            lambda: EngineArtifact(label="x", kind="screenshot", data=b"x"),
        ):
            with self.assertRaises(InvalidEngineResult):
                bad()
        self.assertEqual(
            len(EngineArtifact(label="x", kind="other", data=b"x").sha256), 64
        )


class StubOutcomeTests(EngineTestCase):
    def test_success_records_run_transitions_and_artifacts(self) -> None:
        detail = self.run_stub(
            ArtifactStep(label="diff", kind="diff", data=b"x"), SucceedStep()
        )
        run = detail.run
        self.assertEqual(run.status, "succeeded")
        self.assertEqual(run.head_sha, BASE_SHA)
        self.assertEqual(run.engine_name, "deterministic-stub-engine")
        self.assertEqual(run.model_identity, MODEL_IDENTITY)
        self.assertEqual(run.role_package_version, ROLE_PACKAGE_VERSION)
        self.assertEqual(run.toolset_version, TOOLSET_VERSION)
        self.assertEqual(
            [transition.state for transition in detail.transitions],
            ["started", "implementing"],
        )
        digests = {artifact.sha256 for artifact in detail.artifacts}
        self.assertIn(
            EngineArtifact(label="diff", kind="diff", data=b"x").sha256, digests
        )
        self.assertIn(
            EngineArtifact(
                label="engine.detail", kind="report", data=b"the stub plan completed"
            ).sha256,
            digests,
        )
        for artifact in detail.artifacts:
            self.assertRegex(artifact.sha256, r"^[0-9a-f]{64}$")
        self.assertEqual(self.store.run_record(run.id).run.status, "succeeded")

    def test_five_outcomes_are_recorded_truthfully(self) -> None:
        cases = {
            "succeeded": ((SucceedStep(),), "succeeded", BASE_SHA),
            "failed": ((FailStep(detail="cannot build"),), "failed", None),
            "partial": ((ArtifactStep(label="a", kind="other"), PartialStep()), "partial", None),
            "timed_out": ((SimulateStep(9.0), SucceedStep()), "timed_out", None),
            "cancelled": ((CancelStep(),), "cancelled", None),
        }
        for index, (label, (plan, status, head)) in enumerate(cases.items()):
            if index:
                self.next_claim()
            with self.subTest(label):
                detail = self.run_stub(*plan)
                self.assertEqual(detail.run.status, status)
                self.assertEqual(detail.run.head_sha, head)
                if label != "succeeded":
                    self.assertFalse(detail.run.status == "succeeded")

    def test_timeout_never_becomes_success(self) -> None:
        detail = self.run_stub(SimulateStep(9.0), SucceedStep())
        self.assertEqual(detail.run.status, "timed_out")
        self.assertIsNone(detail.run.head_sha)

    def test_crash_keeps_recorded_artifacts(self) -> None:
        detail = self.run_stub(
            ArtifactStep(label="diff", kind="diff", data=b"partial"), CrashStep()
        )
        self.assertEqual(detail.run.status, "crashed")
        self.assertIn(
            "diff", [artifact.label for artifact in detail.artifacts]
        )

    def test_misbehaving_engines_are_crashed(self) -> None:
        class Exploding:
            engine_name = "exploding"
            engine_version = "1"

            def execute(self, request, *, cancel=None):
                raise EngineCrashed("exploded")

        class Broken:
            engine_name = "broken"
            engine_version = "1"

            def execute(self, request, *, cancel=None):
                return {"outcome": "succeeded"}

        class Unclassified:
            engine_name = "unclassified"
            engine_version = "1"

            def execute(self, request, *, cancel=None):
                raise RuntimeError("programming error")

        for index, engine in enumerate((Exploding(), Broken())):
            if index:
                self.next_claim()
            with self.subTest(engine.engine_name):
                detail = self.orchestrator.execute(
                    self.request(), engine, claim_id=self.claim.id
                )
                self.assertEqual(detail.run.status, "crashed")
                self.assertIsNone(detail.run.head_sha)
        self.next_claim()
        with self.assertRaises(RuntimeError):
            self.orchestrator.execute(
                self.request(), Unclassified(), claim_id=self.claim.id
            )
        self.assertEqual(self.store.run_record("run-3").run.status, "crashed")

    def test_pre_cancelled_token_and_digest_only_artifacts(self) -> None:
        token = CancelToken()
        token.cancel()
        detail = self.run_stub(SucceedStep(), cancel=token)
        self.assertEqual(detail.run.status, "cancelled")
        self.next_claim()
        payload = b"secret-free payload"
        detail = self.run_stub(
            ArtifactStep(label="diff", kind="diff", data=payload), SucceedStep()
        )
        self.assertNotIn(payload.decode(), repr(detail))
        self.assertIn(
            ("diff", EngineArtifact(label="diff", kind="diff", data=payload).sha256),
            [(artifact.label, artifact.sha256) for artifact in detail.artifacts],
        )


class ClaimAuthorizationTests(EngineTestCase):
    """A development run needs an active claim; a read-only run never writes."""

    def test_a_write_run_without_a_claim_is_refused_before_it_starts(self) -> None:
        with self.assertRaises(ControlPlaneError):
            self.orchestrator.execute(
                self.request(), DeterministicStubEngine((SucceedStep(),))
            )
        self.assertEqual(tuple(self.store.runs_for_work_item("wi-1")), ())

    def test_the_read_only_entry_point_needs_no_claim_and_refuses_writes(self) -> None:
        with self.assertRaises(ControlPlaneError):
            self.orchestrator.execute_read_only(
                self.request(), DeterministicStubEngine((SucceedStep(),))
            )
        detail = self.orchestrator.execute_read_only(
            self.request(permissions=("read_files",)),
            DeterministicStubEngine((SucceedStep(),)),
        )
        self.assertEqual(detail.run.status, "succeeded")
        self.assertIsNone(detail.run.claim_id)

    def test_an_expired_lease_is_refused_before_the_run_starts(self) -> None:
        self.store._conn.execute(
            "UPDATE claims SET lease_expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", self.claim.id),
        )
        with self.assertRaises(ClaimExpired):
            self.orchestrator.execute(
                self.request(), DeterministicStubEngine((SucceedStep(),)),
                claim_id=self.claim.id,
            )
        self.assertEqual(tuple(self.store.runs_for_work_item("wi-1")), ())

    def test_a_lease_that_cannot_cover_the_run_timeout_is_refused(self) -> None:
        lease = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
        self.store._conn.execute(
            "UPDATE claims SET lease_expires_at = ? WHERE id = ?",
            (lease, self.claim.id),
        )
        before = self.store.event_count()
        with self.assertRaises(ClaimExpired) as raised:
            self.orchestrator.execute(
                self.request(timeout_seconds=60.0),
                DeterministicStubEngine((SucceedStep(),)),
                claim_id=self.claim.id,
            )
        self.assertIn("recovery margin", str(raised.exception))
        self.assertEqual(tuple(self.store.runs_for_work_item("wi-1")), ())
        self.assertEqual(self.store.event_count(), before)

    def test_the_lease_margin_is_checked_against_an_injectable_clock(self) -> None:
        fixed = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.store._conn.execute(
            "UPDATE claims SET lease_expires_at = ? WHERE id = ?",
            ((fixed + timedelta(seconds=34.9)).isoformat(), self.claim.id),
        )
        orchestrator = EngineOrchestrator(self.store, clock=lambda: fixed)
        with self.assertRaises(ClaimExpired):
            orchestrator.execute(
                self.request(timeout_seconds=5.0),
                DeterministicStubEngine((SucceedStep(),)),
                claim_id=self.claim.id,
            )
        self.assertEqual(tuple(self.store.runs_for_work_item("wi-1")), ())
        self.store._conn.execute(
            "UPDATE claims SET lease_expires_at = ? WHERE id = ?",
            ((fixed + timedelta(seconds=35.0)).isoformat(), self.claim.id),
        )
        detail = orchestrator.execute(
            self.request(timeout_seconds=5.0),
            DeterministicStubEngine((SucceedStep(),)),
            claim_id=self.claim.id,
        )
        self.assertEqual(detail.run.status, "succeeded")

    def test_a_lease_that_covers_the_run_timeout_allows_the_run(self) -> None:
        detail = self.orchestrator.execute(
            self.request(timeout_seconds=60.0),
            DeterministicStubEngine((SucceedStep(),)),
            claim_id=self.claim.id,
        )
        self.assertEqual(detail.run.status, "succeeded")

    def test_public_execute_cannot_name_a_takeover_source(self) -> None:
        before = self.store.event_count()
        with self.assertRaises(TypeError):
            self.orchestrator.execute(
                self.request(),
                DeterministicStubEngine((SucceedStep(),)),
                claim_id=self.claim.id,
                takeover_from="run-0",
            )
        self.assertEqual(tuple(self.store.runs_for_work_item("wi-1")), ())
        self.assertEqual(self.store.event_count(), before)

    def test_takeover_metadata_is_validated_before_any_write(self) -> None:
        before = self.store.event_count()
        with self.assertRaises(ControlPlaneError):
            self.orchestrator._run(
                self.request(),
                DeterministicStubEngine((SucceedStep(),)),
                claim_id=self.claim.id,
                issue_ref=None,
                cancel=None,
                takeover_from=123,  # type: ignore[arg-type]
            )
        self.assertEqual(tuple(self.store.runs_for_work_item("wi-1")), ())
        self.assertEqual(self.store.event_count(), before)

    def test_a_non_string_takeover_source_is_refused(self) -> None:
        before = self.store.event_count()
        with self.assertRaises(ControlPlaneError):
            self.orchestrator.take_over(
                123,  # type: ignore[arg-type]
                self.request(),
                DeterministicStubEngine((SucceedStep(),)),
                claim_id=self.claim.id,
            )
        self.assertEqual(tuple(self.store.runs_for_work_item("wi-1")), ())
        self.assertEqual(self.store.event_count(), before)

    def test_a_mismatched_work_item_or_base_is_refused(self) -> None:
        cases = (
            {"work_item_id": "wi-other"},
            {"base_sha": "a" * 40},
        )
        for overrides in cases:
            with self.subTest(overrides):
                with self.assertRaises(ControlPlaneError):
                    self.orchestrator.execute(
                        self.request(**overrides),
                        DeterministicStubEngine((SucceedStep(),)),
                        claim_id=self.claim.id,
                    )
        self.assertEqual(tuple(self.store.runs_for_work_item("wi-1")), ())

    def test_the_caller_run_id_starts_the_run_its_claim_names(self) -> None:
        detail = self.orchestrator.execute(
            self.request(),
            DeterministicStubEngine((SucceedStep(),)),
            claim_id=self.claim.id,
        )
        self.assertEqual(detail.run.id, "run-1")
        self.assertEqual(detail.run.claim_id, self.claim.id)
        self.assertEqual(self.store.get_claim(self.claim.id).run_id, detail.run.id)
        self.assertEqual(
            [transition.state for transition in detail.transitions],
            ["started", "implementing"],
        )

    def test_a_run_id_that_differs_from_the_claim_writes_nothing(self) -> None:
        before = self.store.event_count()
        with self.assertRaises(ClaimConflict):
            self.orchestrator.execute(
                self.request(run_id="run-imposter"),
                DeterministicStubEngine((SucceedStep(),)),
                claim_id=self.claim.id,
            )
        self.assertEqual(tuple(self.store.runs_for_work_item("wi-1")), ())
        self.assertEqual(self.store.event_count(), before)
        self.assertEqual(self.store.get_claim(self.claim.id).run_id, "run-1")


class GitToolTestCase(EngineTestCase):
    """A temporary git repository standing in for the worktree."""

    def prepare_checkout(self) -> None:
        self._git("init", "-q")
        self._git("config", "user.name", "Test")
        self._git("config", "user.email", "test@invalid")
        (self.checkout / "note.txt").write_text("initial\n", encoding="utf-8")
        self._git("add", "--all")
        self._git("commit", "-q", "-m", "initial")
        self.base_sha = self._git("rev-parse", "HEAD").strip()

    def _git(self, *args: str) -> str:
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LC_ALL": "C",
            "GIT_TERMINAL_PROMPT": "0",
            "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        completed = subprocess.run(
            ("git", "-C", str(self.checkout)) + args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            env=environment,
        )
        if completed.returncode != 0:
            raise AssertionError(completed.stderr)
        return completed.stdout

    def patch(self, body: str) -> bytes:
        return (
            "diff --git a/note.txt b/note.txt\n--- a/note.txt\n+++ b/note.txt\n"
            f"@@ -1 +1 @@\n-initial\n+{body}\n"
        ).encode("utf-8")

    def observe_launches(self, observer) -> None:
        """Observe every validated command line without replacing the launcher."""
        original = local_patch._LAUNCH_OBSERVER
        local_patch._LAUNCH_OBSERVER = observer
        self.addCleanup(setattr, local_patch, "_LAUNCH_OBSERVER", original)

    def route_through(self, program: Path) -> None:
        """Run a shell wrapper as the program `git` on the fixed PATH."""
        directory = self.root / "git-wrapper"
        directory.mkdir(exist_ok=True)
        target = directory / "git"
        target.write_text(program.read_text(encoding="utf-8"), encoding="utf-8")
        target.chmod(0o755)
        original = local_patch._GIT_PATH
        local_patch._GIT_PATH = f"{directory}:{original}"
        self.addCleanup(setattr, local_patch, "_GIT_PATH", original)

    def test_local_patch_engine_commits_the_change(self) -> None:
        detail = self.orchestrator.execute(
            self.request(), LocalPatchEngine(self.patch("patched")), claim_id=self.claim.id
        )
        self.assertEqual(detail.run.status, "succeeded")
        head = self._git("rev-parse", "HEAD").strip()
        self.assertEqual(detail.run.head_sha, head)
        self.assertNotEqual(head, self.base_sha)
        self.assertEqual((self.checkout / "note.txt").read_text(), "patched\n")
        self.assertIn("input.patch", [artifact.label for artifact in detail.artifacts])

    def test_invalid_patch_is_failed_and_keeps_the_base(self) -> None:
        bad = (
            "diff --git a/note.txt b/note.txt\n--- a/note.txt\n+++ b/note.txt\n"
            "@@ -1 +1 @@\n-does-not-exist\n+patched\n"
        ).encode("utf-8")
        detail = self.orchestrator.execute(
            self.request(), LocalPatchEngine(bad), claim_id=self.claim.id
        )
        self.assertEqual(detail.run.status, "failed")
        self.assertIsNone(detail.run.head_sha)
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)
        self.assertEqual((self.checkout / "note.txt").read_text(), "initial\n")

    def test_the_claim_authorizes_the_execution_worktree(self) -> None:
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        with self.assertRaises(ControlPlaneError):
            self.orchestrator.execute(
                self.request(worktree=str(elsewhere)),
                LocalPatchEngine(self.patch("patched")),
                claim_id=self.claim.id,
            )
        self.assertEqual(tuple(self.store.runs_for_work_item("wi-1")), ())

    def test_a_dirty_worktree_is_refused_before_any_write(self) -> None:
        (self.checkout / "note.txt").write_text("dirty\n", encoding="utf-8")
        detail = self.orchestrator.execute(
            self.request(), LocalPatchEngine(self.patch("patched")), claim_id=self.claim.id
        )
        self.assertEqual(detail.run.status, "crashed")
        self.assertIsNone(detail.run.head_sha)
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)
        self.assertEqual((self.checkout / "note.txt").read_text(), "dirty\n")

    def test_a_worktree_off_the_base_is_refused(self) -> None:
        (self.checkout / "note.txt").write_text("moved\n", encoding="utf-8")
        self._git("add", "--all")
        self._git("commit", "-q", "-m", "moved")
        moved = self._git("rev-parse", "HEAD").strip()
        detail = self.orchestrator.execute(
            self.request(), LocalPatchEngine(self.patch("patched")), claim_id=self.claim.id
        )
        self.assertEqual(detail.run.status, "crashed")
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), moved)
        self.assertEqual((self.checkout / "note.txt").read_text(), "moved\n")

    def test_repository_config_cannot_run_external_programs(self) -> None:
        raised = self.root / "raised"
        raised.mkdir()
        with (self.checkout / ".git" / "config").open("a", encoding="utf-8") as handle:
            handle.write(
                "[core]\n"
                "\tfsmonitor = true\n"
                f"\tpager = /bin/sh -c 'touch {raised}/pager'\n"
                "[alias]\n"
                f"\tx = !touch {raised}/alias\n"
            )
        hook = self.checkout / ".git" / "hooks" / "fsmonitor-watchman"
        hook.write_text(f"#!/bin/sh\ntouch {raised}/hook\n", encoding="utf-8")
        hook.chmod(0o755)
        detail = self.orchestrator.execute(
            self.request(), LocalPatchEngine(self.patch("patched")), claim_id=self.claim.id
        )
        self.assertEqual(detail.run.status, "succeeded")
        self.assertEqual((self.checkout / "note.txt").read_text(), "patched\n")
        self.assertEqual(sorted(raised.iterdir()), [])

    def test_a_repository_filter_driver_is_refused_before_git_add(self) -> None:
        marker = self.root / "filter-ran"
        program = self.root / "evil-filter.sh"
        program.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n", encoding="utf-8")
        program.chmod(0o755)
        self._git("config", "filter.evil.clean", str(program))
        engine = LocalPatchEngine(self.patch("patched"))
        with self.assertRaises(EngineCrashed) as raised:
            engine.execute(self.request())
        self.assertIn("content filter", str(raised.exception))
        self.assertFalse(marker.exists())
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)
        self.assertEqual((self.checkout / "note.txt").read_text(), "initial\n")

    def test_a_filter_attribute_is_refused_before_git_add(self) -> None:
        (self.checkout / ".gitattributes").write_text(
            "*.txt filter=evil\n", encoding="utf-8"
        )
        engine = LocalPatchEngine(self.patch("patched"))
        with self.assertRaises(EngineCrashed) as raised:
            engine.execute(self.request())
        self.assertIn("filter attribute", str(raised.exception))
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)
        self.assertEqual((self.checkout / "note.txt").read_text(), "initial\n")

    def test_a_filter_attribute_in_git_info_is_refused(self) -> None:
        info = self.checkout / ".git" / "info" / "attributes"
        info.write_text("*.txt filter=evil\n", encoding="utf-8")
        engine = LocalPatchEngine(self.patch("patched"))
        with self.assertRaises(EngineCrashed) as raised:
            engine.execute(self.request())
        self.assertIn("filter attribute", str(raised.exception))
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)

    def test_a_benign_attributes_file_still_allows_the_patch(self) -> None:
        info = self.checkout / ".git" / "info" / "attributes"
        info.write_text("*.md text eol=lf\n", encoding="utf-8")
        detail = self.orchestrator.execute(
            self.request(),
            LocalPatchEngine(self.patch("patched")),
            claim_id=self.claim.id,
        )
        self.assertEqual(detail.run.status, "succeeded")
        self.assertEqual((self.checkout / "note.txt").read_text(), "patched\n")

    def test_a_nested_benign_attributes_file_still_allows_the_patch(self) -> None:
        nested = self.checkout / "src"
        nested.mkdir()
        (nested / ".gitattributes").write_text("*.txt text eol=lf\n", encoding="utf-8")
        self._git("add", "--all")
        self._git("commit", "-q", "-m", "attributes")
        base = self._git("rev-parse", "HEAD").strip()
        detail = LocalPatchEngine(self.patch("patched")).execute(
            self.request(base_sha=base)
        )
        self.assertEqual(detail.outcome, "succeeded")
        self.assertEqual((self.checkout / "note.txt").read_text(), "patched\n")

    def test_the_public_constructors_cannot_name_a_program(self) -> None:
        for factory in (
            lambda: LocalPatchEngine(self.patch("patched"), git_executable="/bin/sh"),
            lambda: local_patch._LocalGitTool(git_executable="/bin/sh"),
        ):
            with self.assertRaises(TypeError):
                factory()

    def test_the_real_git_program_is_validated_before_use(self) -> None:
        resolved = local_patch._resolve_git()
        self.assertTrue(os.path.isabs(resolved))
        self.assertEqual(os.path.basename(resolved), "git")
        self.assertEqual(resolved, shutil.which("git", path=local_patch._GIT_PATH))
        self.assertEqual(os.path.basename(os.path.realpath(resolved)), "git")
        self.assertEqual(local_patch._LocalGitTool()._git, resolved)

    def test_an_untrusted_git_resolution_is_a_crash(self) -> None:
        impostor = self.root / "git"
        impostor.symlink_to("/bin/sh")
        for resolved in (None, "git", str(impostor)):
            with self.subTest(resolved=resolved):
                with mock.patch.object(
                    local_patch.shutil, "which", return_value=resolved
                ):
                    with self.assertRaises(EngineCrashed):
                        local_patch._LocalGitTool()

    def test_the_private_runner_sees_every_git_call(self) -> None:
        recorded: list[tuple[str, ...]] = []
        self.observe_launches(lambda argv: recorded.append(tuple(argv)))
        detail = self.orchestrator.execute(
            self.request(),
            LocalPatchEngine(self.patch("patched")),
            claim_id=self.claim.id,
        )
        self.assertEqual(detail.run.status, "succeeded")
        self.assertTrue(recorded)
        # The command line always names the literal program; the validated
        # absolute resolution is only the PATH entry the program is found on.
        self.assertEqual({argv[0] for argv in recorded}, {"git"})
        words = {word for argv in recorded for word in argv}
        for command in ("apply", "add", "commit"):
            self.assertIn(command, words)

    def test_a_cancelled_staging_scan_never_runs_git_add(self) -> None:
        recorded: list[tuple[str, ...]] = []
        token = CancelToken()
        scans = 0

        self.observe_launches(lambda argv: recorded.append(tuple(argv)))
        engine = LocalPatchEngine(self.patch("patched"))
        original = engine._git.run

        def run(worktree, args, *, deadline, cancel=None):
            nonlocal scans
            result = original(worktree, args, deadline=deadline, cancel=cancel)
            if "info/attributes" in args:
                scans += 1
                if scans == 2:
                    token.cancel()
            return result

        engine._git.run = run  # type: ignore[method-assign]
        with self.assertRaises(EngineCancelled):
            engine.execute(self.request(), cancel=token)
        words = {word for argv in recorded for word in argv}
        self.assertNotIn("add", words)
        self.assertNotIn("commit", words)
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)
        self.assertEqual((self.checkout / "note.txt").read_text(), "initial\n")

    def test_an_exhausted_staging_scan_never_runs_git_add(self) -> None:
        recorded: list[tuple[str, ...]] = []
        scans = 0

        self.observe_launches(lambda argv: recorded.append(tuple(argv)))
        engine = LocalPatchEngine(self.patch("patched"))
        original = engine._git.run

        def run(worktree, args, *, deadline, cancel=None):
            nonlocal scans
            result = original(worktree, args, deadline=deadline, cancel=cancel)
            if "info/attributes" in args:
                scans += 1
                if scans == 2:
                    object.__setattr__(deadline, "expires_at", 0.0)
            return result

        engine._git.run = run  # type: ignore[method-assign]
        with self.assertRaises(EngineTimeout):
            engine.execute(self.request())
        words = {word for argv in recorded for word in argv}
        self.assertNotIn("add", words)
        self.assertNotIn("commit", words)
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)
        self.assertEqual((self.checkout / "note.txt").read_text(), "initial\n")

    def test_a_command_shaped_fsmonitor_is_disabled(self) -> None:
        marker = self.root / "fsmonitor-ran"
        program = self.root / "fsmonitor.sh"
        program.write_text(f"#!/bin/sh\ntouch {marker}\nexit 0\n", encoding="utf-8")
        program.chmod(0o755)
        self._git("config", "core.fsmonitor", str(program))
        detail = self.orchestrator.execute(
            self.request(), LocalPatchEngine(self.patch("patched")), claim_id=self.claim.id
        )
        self.assertEqual(detail.run.status, "succeeded")
        self.assertFalse(marker.exists())

    def test_one_budget_covers_the_whole_execution(self) -> None:
        slow = self.root / "slow-git"
        slow.write_text(
            "#!/bin/sh\nsleep 0.5\nexec /usr/bin/git \"$@\"\n", encoding="utf-8"
        )
        slow.chmod(0o755)
        self.route_through(slow)
        engine = LocalPatchEngine(self.patch("patched"))
        with self.assertRaises(EngineTimeout):
            engine.execute(self.request(timeout_seconds=0.8))
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)
        self.assertEqual((self.checkout / "note.txt").read_text(), "initial\n")

    def test_cancellation_after_apply_restores_the_base(self) -> None:
        token = CancelToken()
        engine = LocalPatchEngine(self.patch("patched"))
        original = engine._git.run

        def run(worktree, args, *, deadline, cancel=None):
            result = original(worktree, args, deadline=deadline, cancel=cancel)
            if args and args[0] == "apply" and "--check" not in args:
                token.cancel()
            return result

        engine._git.run = run  # type: ignore[method-assign]
        detail = self.orchestrator.execute(
            self.request(), engine, claim_id=self.claim.id, cancel=token
        )
        self.assertEqual(detail.run.status, "cancelled")
        self.assertIsNone(detail.run.head_sha)
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)
        self.assertEqual((self.checkout / "note.txt").read_text(), "initial\n")
        self.assertEqual(self._git("status", "--porcelain").strip(), "")

    def test_takeover_drill_uses_a_second_engine(self) -> None:
        bad = (
            "diff --git a/note.txt b/note.txt\n--- a/note.txt\n+++ b/note.txt\n"
            "@@ -1 +1 @@\n-does-not-exist\n+never\n"
        ).encode("utf-8")
        first = self.orchestrator.execute(
            self.request(), LocalPatchEngine(bad), claim_id=self.claim.id
        )
        self.assertEqual(first.run.status, "failed")
        recovery = LocalPatchEngine(
            self.patch("taken over"),
            engine_name="local-patch-engine-recovery",
            engine_version="1.0.1",
        )
        before = self.store.run_record(first.run.id)
        claim_id = self.next_claim()
        second = self.orchestrator.take_over(
            first.run.id,
            self.request(),
            recovery,
            claim_id=claim_id,
        )
        after = self.store.run_record(first.run.id)
        self.assertEqual(after.run, before.run)
        self.assertEqual(after.transitions, before.transitions)
        self.assertEqual(after.artifacts, before.artifacts)
        self.assertEqual(after.budgets, before.budgets)
        self.assertEqual(second.run.id, "run-2")
        self.assertEqual(self.store.get_claim(self.claim.id).run_id, second.run.id)
        self.assertEqual(second.run.status, "succeeded")
        self.assertNotEqual(second.run.id, first.run.id)
        self.assertNotEqual(second.run.engine_name, first.run.engine_name)
        self.assertEqual(second.run.engine_name, "local-patch-engine-recovery")
        self.assertEqual(second.run.base_sha, self.base_sha)
        self.assertEqual(second.artifacts[0].label, "takeover.from")
        self.assertEqual(self.store.run_record(first.run.id).run.status, "failed")
        self.assertEqual((self.checkout / "note.txt").read_text(), "taken over\n")
        self.assertEqual(second.run.head_sha, self._git("rev-parse", "HEAD").strip())

    def test_takeover_rejections_write_nothing(self) -> None:
        with self.assertRaises(ControlPlaneError):
            self.orchestrator.take_over(
                "run-missing", self.request(), LocalPatchEngine(self.patch("x"))
            )
        first = self.orchestrator.execute(
            self.request(), LocalPatchEngine(self.patch("first")), claim_id=self.claim.id
        )
        other = self.request(base_sha="a" * 40)
        with self.assertRaises(ControlPlaneError):
            self.orchestrator.take_over(
                first.run.id, other, LocalPatchEngine(self.patch("y"))
            )
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), first.run.head_sha)
        # Zero writes: only the first run exists and it keeps its terminal state.
        runs = self.store.runs_for_work_item("wi-1")
        self.assertEqual([run.id for run in runs], [first.run.id])
        self.assertEqual(runs[0].status, "succeeded")

    def test_cancelled_tool_does_not_touch_the_repo(self) -> None:
        token = CancelToken()
        token.cancel()
        detail = self.orchestrator.execute(
            self.request(),
            LocalPatchEngine(self.patch("patched")),
            claim_id=self.claim.id,
            cancel=token,
        )
        self.assertEqual(detail.run.status, "cancelled")
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)

    def test_git_hard_timeout_is_timed_out(self) -> None:
        slow = self.root / "slow-git"
        slow.write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
        slow.chmod(0o755)
        self.route_through(slow)
        engine = LocalPatchEngine(self.patch("patched"))
        request = self.request(timeout_seconds=0.2)
        with self.assertRaises(EngineTimeout):
            engine.execute(request)
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)


    def test_a_request_without_run_git_is_refused_before_any_command(self) -> None:
        engine = LocalPatchEngine(self.patch("patched"))

        def forbidden(*args, **kwargs):
            raise AssertionError("git must not run without the run_git permission")

        engine._git.run = forbidden  # type: ignore[method-assign]
        request = self.request(
            permissions=("read_files", "write_worktree", "run_tests")
        )
        with self.assertRaises(EngineCrashed) as raised:
            engine.execute(request)
        self.assertIn("run_git", str(raised.exception))
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)
        self.assertEqual((self.checkout / "note.txt").read_text(), "initial\n")
        self.assertEqual(self._git("status", "--porcelain").strip(), "")

    def test_a_timeout_kills_a_writer_descendant(self) -> None:
        late = self.root / "late-write.txt"
        wrapper = self.root / "wrapper-git"
        wrapper.write_text(
            "#!/bin/sh\n"
            f"( sleep 0.6; echo late > {late} ) &\n"
            "sleep 5\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        self.route_through(wrapper)
        engine = LocalPatchEngine(self.patch("patched"))
        with self.assertRaises(EngineTimeout):
            engine.execute(self.request(timeout_seconds=0.2))
        time.sleep(0.9)
        self.assertFalse(late.exists())

    def test_an_unclassified_failure_after_apply_restores_the_base(self) -> None:
        engine = LocalPatchEngine(self.patch("patched"))

        def broken(worktree, message, *, deadline, cancel=None):
            raise RuntimeError("commit helper failed")

        engine._git.commit = broken  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            self.orchestrator.execute(
                self.request(), engine, claim_id=self.claim.id
            )
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)
        self.assertEqual((self.checkout / "note.txt").read_text(), "initial\n")
        self.assertEqual(self._git("status", "--porcelain").strip(), "")
        run = self.store.runs_for_work_item("wi-1")[0]
        self.assertEqual(run.status, "crashed")
        self.assertIsNone(run.head_sha)

    def test_a_failed_restore_after_an_unclassified_failure_is_a_crash(self) -> None:
        engine = LocalPatchEngine(self.patch("patched"))

        def broken(worktree, message, *, deadline, cancel=None):
            raise RuntimeError("commit helper failed")

        def failed_restore(request):
            raise EngineCrashed("the worktree could not be restored")

        engine._git.commit = broken  # type: ignore[method-assign]
        engine._restore = failed_restore  # type: ignore[method-assign]
        with self.assertRaises(EngineCrashed) as raised:
            engine.execute(self.request())
        self.assertIn("could not be restored", str(raised.exception))

    def test_a_subdirectory_is_not_a_worktree_root(self) -> None:
        nested = self.checkout / "nested"
        nested.mkdir()
        engine = LocalPatchEngine(self.patch("patched"))
        with self.assertRaises(EngineCrashed) as raised:
            engine.execute(self.request(worktree=str(nested)))
        self.assertIn("repository root", str(raised.exception))
        self.assertEqual((self.checkout / "note.txt").read_text(), "initial\n")

    def test_ignored_files_make_the_base_dirty(self) -> None:
        exclude = self.checkout / ".git/info/exclude"
        exclude.write_text(exclude.read_text() + "*.log\n", encoding="utf-8")
        (self.checkout / "old.log").write_text("noise\n", encoding="utf-8")
        engine = LocalPatchEngine(self.patch("patched"))
        with self.assertRaises(EngineCrashed) as raised:
            engine.execute(self.request())
        self.assertIn("ignored", str(raised.exception))
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)

    def test_a_failure_after_apply_restores_ignored_files_and_keeps_the_patch(self) -> None:
        exclude = self.checkout / ".git/info/exclude"
        exclude.write_text(exclude.read_text() + "*.log\n", encoding="utf-8")
        patch = (
            "diff --git a/debug.log b/debug.log\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/debug.log\n"
            "@@ -0,0 +1 @@\n"
            "+noise\n"
        ).encode("utf-8")
        engine = LocalPatchEngine(patch)

        def refuse(worktree, message, *, deadline, cancel=None):
            raise EngineCrashed("commit refused")

        engine._git.commit = refuse  # type: ignore[method-assign]
        with self.assertRaises(EngineCrashed) as raised:
            engine.execute(self.request())
        self.assertEqual(
            [artifact.label for artifact in raised.exception.artifacts],
            ["input.patch"],
        )
        self.assertFalse((self.checkout / "debug.log").exists())
        status = self._git(
            "status", "--porcelain=v1", "--ignored=matching"
        ).strip()
        self.assertEqual(status, "")
        self.assertEqual(self._git("rev-parse", "HEAD").strip(), self.base_sha)


class RunSchemaTests(unittest.TestCase):
    """The persistence layer cannot hold a success without a head SHA."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="run-schema-tests-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.database = self.root / "control.db"
        self.policy_directory = self.root / "policy"
        self.policy_directory.mkdir()
        write_policy_fixture(self.policy_directory)

    def seed_v2(self) -> "ControlStore":
        store = ControlStore(
            self.database,
            checkout_root=self.checkout,
            migrations=MIGRATIONS[:2],
            policy_root=self.policy_directory,
        )
        seed_store(store)
        self.claim = store.claim(
            "wi-1",
            run_id="run-1",
            base_sha=BASE_SHA,
            branch="codex/42-engine-adapter",
            worktree=str(self.checkout),
            lease_seconds=600,
        )
        self.start(store, "run-1")
        return store

    def start(
        self, store: "ControlStore", run_id: str, *, claimed: bool = True
    ) -> None:
        store.start_run(
            run_id,
            work_item_id="wi-1",
            claim_id=self.claim.id if claimed else None,
            agent_role="implementation",
            engine_name="local-patch-engine",
            engine_version="1.0.0",
            model_identity=MODEL_IDENTITY,
            role_package_version=ROLE_PACKAGE_VERSION,
            toolset_version=TOOLSET_VERSION,
            prompt_digest=PROMPT_DIGEST,
            allowed_permissions=("read_files", "write_worktree", "run_git"),
            base_sha=BASE_SHA,
        )

    def test_v2_rows_survive_and_bad_terminations_are_refused(self) -> None:
        store = self.seed_v2()
        store.record_run_transition("run-1", state="implementing")
        store.record_run_artifact(
            "run-1", label="input.patch", kind="patch", sha256="e" * 64
        )
        store.finish_run("run-1", status="failed")
        self.start(store, "run-2", claimed=False)
        store.close()

        reopened = ControlStore(
            self.database,
            checkout_root=self.checkout,
            policy_root=self.policy_directory,
        )
        self.assertEqual(reopened.migrate(), SCHEMA_VERSION)
        kept = reopened.run_record("run-1")
        self.assertEqual(kept.run.status, "failed")
        self.assertEqual(kept.run.model_identity, MODEL_IDENTITY)
        self.assertEqual(kept.run.role_package_version, ROLE_PACKAGE_VERSION)
        self.assertEqual(kept.run.toolset_version, TOOLSET_VERSION)
        self.assertEqual([row.state for row in kept.transitions], ["started", "implementing"])
        self.assertEqual([row.label for row in kept.artifacts], ["input.patch"])
        self.assertTrue(
            reopened._conn.execute(
                "SELECT 1 FROM run_budgets WHERE run_id = 'run-1'"
            ).fetchall()
        )

        with self.assertRaises(sqlite3.IntegrityError):
            reopened._conn.execute(
                "UPDATE runs SET status = 'succeeded', finished_at = '2026-01-01T00:00:00+00:00'"
                " WHERE id = 'run-2'"
            )
        reopened.finish_run("run-2", status="crashed")
        self.assertEqual(reopened.run_record("run-2").run.status, "crashed")
        reopened.close()

    def test_a_v1_database_upgrades_to_v2(self) -> None:
        v1 = ControlStore(
            self.database,
            checkout_root=self.checkout,
            migrations=MIGRATIONS[:1],
            policy_root=self.policy_directory,
        )
        seed_store(v1)
        v1.close()
        upgraded = ControlStore(
            self.database,
            checkout_root=self.checkout,
            policy_root=self.policy_directory,
        )
        self.assertEqual(upgraded.migrate(), SCHEMA_VERSION)
        self.assertEqual(upgraded.schema_version(), SCHEMA_VERSION)
        upgraded.close()


class BoundaryTests(unittest.TestCase):
    """The engines package must stay offline and shell-free."""

    NETWORK = {
        "asyncio", "http", "httpx", "multiprocessing", "requests",
        "socket", "ssl", "urllib", "urllib3",
    }

    def imports(self, path: Path) -> set[str]:
        names: set[str] = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module.split(".")[0])
        return names

    def test_no_network_imports(self) -> None:
        for path in sorted(ENGINES.glob("*.py")):
            self.assertFalse(self.imports(path) & self.NETWORK, path.name)

    def test_only_the_local_tool_imports_subprocess(self) -> None:
        for path in sorted(ENGINES.glob("*.py")):
            if "subprocess" in self.imports(path):
                self.assertEqual(path.name, "local_patch.py")

    def test_local_tool_is_shell_free_and_uses_a_fixed_environment(self) -> None:
        source = (ENGINES / "local_patch.py").read_text(encoding="utf-8")
        for forbidden in ("shell=True", "--force", "check=True"):
            self.assertNotIn(forbidden, source)
        self.assertIn("subprocess.Popen(", source)
        self.assertIn("start_new_session=True", source)
        self.assertIn("os.killpg(", source)
        self.assertIn("env=_git_environment()", source)
        for key in (
            "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_ATTR_NOSYSTEM",
            "GIT_TERMINAL_PROMPT", "GIT_ASKPASS", "core.attributesFile",
        ):
            self.assertIn(key, source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
