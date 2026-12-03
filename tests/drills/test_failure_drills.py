#!/usr/bin/env python3
"""Behavioural tests for the E1 failure drills (Issue #56, evidence 10).

The tests exercise the deterministic components against a temporary control
store (and, for the drift drill, a temporary git repository). Each test asserts
that recovery keeps the recorded scope: the same base SHA, the same claim, no
skipped Review or Acceptance gate and no widened permission.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
for path in (ROOT, SRC):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from groundwork.control_plane import (  # noqa: E402
    ControlStore,
    HandoffConflict,
    LeaseNotExpired,
    ReviewOutcome,
    WorktreeManager,
    assess_review,
    plan_review,
)
from groundwork.drills import (  # noqa: E402
    DRILL_SCENARIOS,
    HandoffChecks,
    drill_acceptance_rejected,
    drill_claim_crash,
    drill_engine_timeout,
    drill_github_unknown,
    drill_lease_expiry,
    drill_review_unavailable,
    drill_target_drift,
    drill_verification_failure,
    evaluate_handoff,
    request_handoff,
)
from tests.policy_support import write_policy_fixture  # noqa: E402

BASE_SHA = "a" * 40
PROMPT_DIGEST = "d" * 64
PACKET_DIGEST = "f" * 64
PR_URL = "https://github.com/skyold/groundwork/pull/1"
FORBIDDEN_IMPORTS = (
    "asyncio",
    "http",
    "httpx",
    "multiprocessing",
    "requests",
    "shutil",
    "socket",
    "ssl",
    "subprocess",
    "urllib",
    "urllib3",
)
IGNORED_ENVIRONMENT = ("environ", "getenv", "putenv")


class DrillTestCase(unittest.TestCase):
    """A migrated control store plus a temporary git checkout for the drills."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="e1-drills-")
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.worktree_root = self.root / "worktrees"
        self.worktree_root.mkdir()
        self.state_directory = self.root / "state"
        self.state_directory.mkdir()
        self.policy_directory = self.root / "policy"
        self.policy_directory.mkdir()
        write_policy_fixture(self.policy_directory)
        self.git("init", "-q", "-b", "main", cwd=self.checkout)
        self.git("config", "user.name", "drill", cwd=self.checkout)
        self.git("config", "user.email", "drill@example.invalid", cwd=self.checkout)
        (self.checkout / "README.md").write_text("drill checkout\n", encoding="utf-8")
        self.git("add", "-A", cwd=self.checkout)
        self.git("commit", "-q", "-m", "initial", cwd=self.checkout)
        self.checkout_base = self.git("rev-parse", "HEAD", cwd=self.checkout).strip()
        self.store = ControlStore(
            self.state_directory / "control.db",
            checkout_root=self.checkout,
            policy_root=self.policy_directory,
        )
        self.addCleanup(self.store.close)
        self.store.migrate()
        self.seed_store()

    # -- helpers -------------------------------------------------------

    def git(self, *args: str, cwd: Path) -> str:
        environment = {
            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
            "LC_ALL": "C",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        completed = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if completed.returncode != 0:
            self.fail(f"git {' '.join(args)} failed: {completed.stderr}")
        return completed.stdout

    def seed_store(self) -> None:
        self.store.record_requirement(
            "req-56", title="E1 failure drills", contract_digest="c" * 64
        )
        self.store.register_envelope(
            "env-56",
            requirement_id="req-56",
            risk_ceiling="R2",
            max_work_items=16,
            allowed_issue_classes=("agent-implementation",),
            closure_authority="human",
            closure_policies=(),
            budget={"rounds": 4, "findings": 8},
        )
        self.store.freeze_envelope("env-56")
        self.store.create_work_graph(
            "graph-56", requirement_id="req-56", envelope_id="env-56"
        )

    def add_item(self, item_id: str, state: str = "READY") -> None:
        self.store.add_work_item(
            item_id,
            graph_id="graph-56",
            title=f"drill {item_id}",
            issue_class="agent-implementation",
        )
        if state != "PLANNED":
            self.store.transition_work_item(item_id, "READY")
        if state == "VALIDATING":
            self.store.transition_work_item(item_id, "CLAIMED")
            self.store.transition_work_item(item_id, "IN_PROGRESS")
            self.store.transition_work_item(item_id, "VALIDATING")

    def claim(
        self,
        item_id: str,
        *,
        run_id: str,
        base_sha: str = BASE_SHA,
        lease_seconds: int = 60,
        branch: str | None = None,
        worktree: Path | None = None,
    ):
        path = worktree if worktree is not None else self.worktree_root / item_id
        return self.store.claim(
            item_id,
            run_id=run_id,
            base_sha=base_sha,
            branch=branch or f"codex/{item_id}",
            worktree=str(path),
            lease_seconds=lease_seconds,
        )

    def assert_outcome(self, outcome, scenario: str) -> None:
        self.assertEqual(outcome.scenario, scenario)
        self.assertTrue(outcome.recovered, f"{scenario} did not report a recovery")
        self.assertTrue(outcome.observations, f"{scenario} reported no observations")

    # -- drills --------------------------------------------------------

    def test_claim_crash_recovers_by_takeover_after_expiry(self) -> None:
        self.add_item("wi-crash")
        outcome = drill_claim_crash(
            self.store,
            "wi-crash",
            run_id="run-crash",
            base_sha=BASE_SHA,
            branch="codex/wi-crash",
            worktree=str(self.worktree_root / "wi-crash"),
            lease_seconds=1,
        )
        self.assert_outcome(outcome, "claim-crash")
        self.assertEqual(len(outcome.observations), 3)
        self.assertEqual(self.store.work_item_state("wi-crash"), "CLAIMED")
        active = self.store.get_claim(
            self.store.claim(
                "wi-crash",
                run_id="run-crash-takeover",
                base_sha=BASE_SHA,
                branch="codex/wi-crash",
                worktree=str(self.worktree_root / "wi-crash"),
                lease_seconds=60,
            ).id
        )
        self.assertEqual(active.state, "active")
        self.assertEqual(active.base_sha, BASE_SHA)

    def test_claim_crash_refuses_takeover_before_expiry(self) -> None:
        self.add_item("wi-fresh")
        self.claim("wi-fresh", run_id="run-fresh", lease_seconds=600)
        with self.assertRaises(LeaseNotExpired):
            self.store.take_over(
                self.store.claim(
                    "wi-fresh",
                    run_id="run-fresh",
                    base_sha=BASE_SHA,
                    branch="codex/wi-fresh",
                    worktree=str(self.worktree_root / "wi-fresh"),
                    lease_seconds=600,
                ).id,
                run_id="run-fresh-takeover",
                base_sha=BASE_SHA,
                branch="codex/wi-fresh",
                worktree=str(self.worktree_root / "wi-fresh"),
                lease_seconds=60,
            )

    def test_lease_expiry_refuses_late_heartbeat(self) -> None:
        self.add_item("wi-lease")
        outcome = drill_lease_expiry(
            self.store,
            "wi-lease",
            run_id="run-lease",
            base_sha=BASE_SHA,
            branch="codex/wi-lease",
            worktree=str(self.worktree_root / "wi-lease"),
            lease_seconds=1,
        )
        self.assert_outcome(outcome, "lease-expiry")
        self.assertEqual(len(outcome.observations), 3)

    def test_engine_timeout_recovers_with_the_same_base(self) -> None:
        self.add_item("wi-timeout")
        claim = self.claim("wi-timeout", run_id="run-timeout")
        outcome = drill_engine_timeout(
            self.store,
            "wi-timeout",
            claim_id=claim.id,
            base_sha=BASE_SHA,
            worktree=str(self.worktree_root / "wi-timeout"),
            prompt_digest=PROMPT_DIGEST,
            timeout_seconds=1.0,
        )
        self.assert_outcome(outcome, "engine-timeout")
        runs = self.store.runs_for_work_item("wi-timeout")
        self.assertEqual([run.status for run in runs], ["timed_out", "succeeded"])
        self.assertTrue(all(run.base_sha == BASE_SHA for run in runs))

    def test_unknown_github_result_is_reconciled_not_retried(self) -> None:
        outcome = drill_github_unknown(self.store)
        self.assert_outcome(outcome, "github-unknown")
        self.assertEqual(len(outcome.observations), 3)

    def test_failed_verification_blocks_the_handoff(self) -> None:
        self.add_item("wi-verify", state="VALIDATING")
        outcome = drill_verification_failure(
            self.store,
            "wi-verify",
            pr_url=PR_URL,
            head_sha=BASE_SHA,
            packet_digest=PACKET_DIGEST,
        )
        self.assert_outcome(outcome, "verification-failed")
        self.assertIn(
            "the persisted failed verification refused a caller that skipped the precheck",
            outcome.observations,
        )
        self.assertIsNone(self.store.handoff_record("wi-verify"))
        self.assert_handoff_now_succeeds("wi-verify")

    def test_unavailable_review_is_not_a_pass(self) -> None:
        self.add_item("wi-review", state="VALIDATING")
        outcome = drill_review_unavailable(
            self.store,
            "wi-review",
            pr_url=PR_URL,
            head_sha=BASE_SHA,
            packet_digest=PACKET_DIGEST,
        )
        self.assert_outcome(outcome, "review-unavailable")
        self.assertIsNone(self.store.handoff_record("wi-review"))
        plan = plan_review(
            "R2", target_sha=BASE_SHA, availability={"I2a": False, "I3": False}
        )
        decision = assess_review(
            plan,
            ReviewOutcome(
                tier="I2a",
                verdict="unavailable",
                author_independent=True,
                target_sha=BASE_SHA,
            ),
            trusted_target_sha=BASE_SHA,
        )
        self.assertEqual(decision.status, "unavailable")
        self.assert_handoff_now_succeeds("wi-review")

    def test_rejected_acceptance_blocks_the_handoff(self) -> None:
        self.add_item("wi-accept", state="VALIDATING")
        outcome = drill_acceptance_rejected(
            self.store,
            "wi-accept",
            pr_url=PR_URL,
            head_sha=BASE_SHA,
            packet_digest=PACKET_DIGEST,
        )
        self.assert_outcome(outcome, "acceptance-rejected")
        self.assertIn(
            "the persisted rejected Acceptance Packet refused a caller that skipped"
            " the precheck",
            outcome.observations,
        )
        self.assertIsNone(self.store.handoff_record("wi-accept"))
        self.assert_handoff_now_succeeds("wi-accept")

    def test_target_drift_refuses_removal(self) -> None:
        self.add_item("wi-drift")
        claim = self.claim(
            "wi-drift",
            run_id="run-drift",
            base_sha=self.checkout_base,
            lease_seconds=600,
            worktree=self.worktree_root / "wi-drift",
        )
        manager = WorktreeManager(
            self.store,
            checkout_root=self.checkout,
            worktree_root=self.worktree_root,
        )

        def advance(path: str) -> None:
            (Path(path) / "advance.txt").write_text("moved\n", encoding="utf-8")
            self.git("add", "-A", cwd=Path(path))
            self.git("commit", "-q", "-m", "advance the head", cwd=Path(path))

        outcome = drill_target_drift(self.store, manager, claim.id, advance_head=advance)
        self.assert_outcome(outcome, "target-drift")
        self.assertEqual(len(outcome.observations), 3)
        self.assertTrue((self.worktree_root / "wi-drift").is_dir())
        self.assertFalse(self.store.worktree_facts(claim.id).removed)

    # -- gate coverage and boundary ------------------------------------

    def record_handoff_facts(self, item_id: str) -> str:
        """Record the persisted facts the public handoff entry re-verifies."""
        run_id = f"run-handoff-{item_id}"
        known = {run.id for run in self.store.runs_for_work_item(item_id)}
        if run_id not in known:
            self.store.start_run(
                run_id,
                work_item_id=item_id,
                agent_role="implementation",
                engine_name="local-patch",
                engine_version="1",
                model_identity="test/model",
                role_package_version="role-1",
                toolset_version="tools-1",
                prompt_digest=PROMPT_DIGEST,
                allowed_permissions=("read_files", "write_worktree", "run_tests"),
                base_sha=BASE_SHA,
            )
            self.store.record_run_artifact(
                run_id, label="verification-receipt", kind="receipt", sha256="1" * 64
            )
            self.store.record_run_artifact(
                run_id, label="review-report", kind="report", sha256="2" * 64
            )
            self.store.record_run_artifact(
                run_id,
                label="acceptance-packet",
                kind="report",
                sha256=PACKET_DIGEST,
            )
            self.store.finish_run(run_id, status="succeeded", head_sha=BASE_SHA)
        self.store.record_verification_fact(
            item_id,
            run_id=run_id,
            head_sha=BASE_SHA,
            outcome="passed",
            receipt_digest="1" * 64,
        )
        self.store.record_review_fact(
            item_id,
            run_id=run_id,
            head_sha=BASE_SHA,
            status="accepted",
            report_digest="2" * 64,
        )
        self.store.record_acceptance_packet_fact(
            item_id,
            run_id=run_id,
            head_sha=BASE_SHA,
            status="accepted",
            packet_digest=PACKET_DIGEST,
        )
        return run_id

    def assert_handoff_now_succeeds(self, item_id: str) -> None:
        ready = HandoffChecks(
            worktree_status="active",
            verification="passed",
            review_status="accepted",
            acceptance="accepted",
        )
        run_id = self.record_handoff_facts(item_id)
        record = self.store.mark_ready_for_acceptance(
            item_id,
            pr_url=PR_URL,
            head_sha=BASE_SHA,
            packet_digest=PACKET_DIGEST,
        )
        self.assertTrue(run_id)
        self.assertTrue(ready.observed())
        self.assertEqual(record.work_item_id, item_id)
        self.assertIsNotNone(self.store.handoff_record(item_id))

    def test_ready_caller_checks_without_persisted_facts_are_refused(self) -> None:
        self.add_item("wi-no-facts", state="VALIDATING")
        ready = HandoffChecks(
            worktree_status="active",
            verification="passed",
            review_status="accepted",
            acceptance="accepted",
        )
        with self.assertRaises(HandoffConflict) as captured:
            request_handoff(
                self.store,
                "wi-no-facts",
                ready,
                pr_url=PR_URL,
                head_sha=BASE_SHA,
                packet_digest=PACKET_DIGEST,
            )
        self.assertIn("no recorded verification fact", str(captured.exception))
        self.assertIsNone(self.store.handoff_record("wi-no-facts"))

    def test_every_non_ready_gate_blocks_the_handoff(self) -> None:
        variants = {
            "worktree": HandoffChecks("drift", "passed", "accepted", "accepted"),
            "verification": HandoffChecks("active", "failed", "accepted", "accepted"),
            "review": HandoffChecks("active", "passed", "unavailable", "accepted"),
            "acceptance": HandoffChecks("active", "passed", "accepted", "rejected"),
        }
        for name, checks in variants.items():
            with self.subTest(gate=name):
                ready, reasons = evaluate_handoff(checks)
                self.assertFalse(ready)
                self.assertEqual(len(reasons), 1)
                self.add_item(f"wi-gate-{name}", state="VALIDATING")
                with self.assertRaises(HandoffConflict):
                    request_handoff(
                        self.store,
                        f"wi-gate-{name}",
                        checks,
                        pr_url=PR_URL,
                        head_sha=BASE_SHA,
                        packet_digest=PACKET_DIGEST,
                    )
                self.assertIsNone(self.store.handoff_record(f"wi-gate-{name}"))

    def test_unknown_status_values_fail_closed(self) -> None:
        with self.assertRaises(Exception):
            HandoffChecks("elsewhere", "passed", "accepted", "accepted")
        with self.assertRaises(Exception):
            HandoffChecks("active", "probably", "accepted", "accepted")
        with self.assertRaises(Exception):
            HandoffChecks("active", "passed", "maybe", "accepted")
        with self.assertRaises(Exception):
            HandoffChecks("active", "passed", "accepted", "perhaps")

    def test_every_documented_scenario_has_a_drill(self) -> None:
        self.assertEqual(
            sorted(DRILL_SCENARIOS),
            sorted(
                (
                    "claim-crash",
                    "lease-expiry",
                    "engine-timeout",
                    "github-unknown",
                    "verification-failed",
                    "review-unavailable",
                    "target-drift",
                    "acceptance-rejected",
                )
            ),
        )

    def test_drills_module_stays_offline_and_deterministic(self) -> None:
        source = (SRC / "groundwork" / "drills.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertFalse(
            imported & set(FORBIDDEN_IMPORTS),
            f"drills must not import {sorted(imported & set(FORBIDDEN_IMPORTS))}",
        )
        for name in IGNORED_ENVIRONMENT:
            self.assertNotIn(f"os.{name}", source, f"drills must not read os.{name}")
        self.assertNotIn("subprocess", source)
        self.assertNotIn("requests", source)


if __name__ == "__main__":
    unittest.main()
