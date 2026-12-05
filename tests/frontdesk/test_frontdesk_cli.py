#!/usr/bin/env python3
"""End-to-end tests of the front desk command line (`frontdesk.py admit/status`).

Each test builds a temporary target repository whose committed
`intake_readiness.py` is a stub that prints a canned report, plus a control
state directory outside that repository. Nothing touches the network or GitHub.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from groundwork.control_plane import ControllerInstance

from tests.frontdesk.support import intake_payload

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / ".agents" / "skills" / "deliver-change" / "scripts" / "frontdesk.py"
INTAKE_REL = Path(".agents/skills/deliver-change/scripts/intake_readiness.py")
IDENTITY = ("-c", "user.name=Front Desk Test", "-c", "user.email=frontdesk@groundwork.invalid")
STUB = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
fixture = Path(os.environ["FRONTDESK_FAKE_INTAKE"])
with fixture.with_suffix(".calls").open("a", encoding="utf-8") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
data = json.loads(fixture.read_text(encoding="utf-8"))
print(json.dumps(data, ensure_ascii=False))
raise SystemExit(data["exit_code"])
'''


class FrontdeskCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="frontdesk-cli-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "target"
        self.state = self.root / "state"
        self.fixture = self.root / "intake.json"
        self.repo.mkdir()
        self.state.mkdir()
        self.git("init", "-q", "-b", "main")
        stub = self.repo / INTAKE_REL
        stub.parent.mkdir(parents=True)
        stub.write_text(STUB, encoding="utf-8")
        (self.repo / "README.md").write_text("target\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.set_intake(intake_payload())

    def git(self, *arguments: str) -> str:
        process = subprocess.run(
            ["git", *IDENTITY, *arguments],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        return process.stdout.strip()

    def set_intake(self, payload: dict) -> None:
        self.fixture.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def intake_calls(self) -> list[str]:
        calls = self.fixture.with_suffix(".calls")
        return calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []

    def cli(self, *arguments: str) -> tuple[int, dict]:
        environment = dict(os.environ)
        environment.update(
            GROUNDWORK_STATE_DIR=str(self.state),
            FRONTDESK_FAKE_INTAKE=str(self.fixture),
            PYTHONDONTWRITEBYTECODE="1",
        )
        process = subprocess.run(
            [sys.executable, "-B", str(CLI), *arguments, "--repo-root", str(self.repo)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env=environment,
        )
        try:
            payload = json.loads(process.stdout)
        except json.JSONDecodeError:
            self.fail(f"not JSON (exit {process.returncode}): {process.stdout}{process.stderr}")
        return process.returncode, payload

    def admit(self, ticket: str = "T-1", *extra: str) -> tuple[int, dict]:
        return self.cli(
            "admit",
            "--issue",
            "12",
            "--frontdesk",
            "dsh",
            "--external-ref",
            ticket,
            "--requested-by",
            "owner",
            *extra,
        )

    def test_admit_then_replay(self) -> None:
        code, payload = self.admit()
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["decision"], "ADMITTED")
        self.assertEqual(payload["base_sha"], self.base)
        self.assertEqual(payload["branch"], "dsh/12-fix-the-readme-typo")
        self.assertEqual(payload["workspace"], "external")
        self.assertIn("Refs #12", payload["delivery_fragment"])
        calls = self.intake_calls()
        self.assertEqual(len(calls), 1)
        self.assertIn("--issue 12", calls[0])
        self.assertIn("--json", calls[0])

        again_code, again = self.admit()
        self.assertEqual(again_code, 0)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["claim_id"], payload["claim_id"])
        self.assertEqual(len(self.intake_calls()), 1)

        status_code, status = self.cli("status", "--active")
        self.assertEqual(status_code, 0)
        self.assertEqual(len(status["admissions"]), 1)
        self.assertEqual(status["admissions"][0]["claims"][0]["claim_id"], payload["claim_id"])
        self.assertNotIn(self.repo, Path(status["database"]).parents)

    def test_branch_leaf_names_the_admitted_branch(self) -> None:
        code, payload = self.admit("T-1", "--branch-leaf", "calm-otter")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["branch"], "dsh/12/calm-otter")
        bad_code, bad = self.admit("T-2", "--branch-leaf", "a/b")
        self.assertNotEqual(bad_code, 0, bad)
        self.assertNotEqual(bad["decision"], "ADMITTED")

    def test_refusals_use_fixed_exit_codes(self) -> None:
        cases = (
            (intake_payload("NOT_ADMISSIBLE"), 1, "NOT_ADMITTED"),
            (intake_payload("UNAVAILABLE"), 2, "UNAVAILABLE"),
            (intake_payload("NEEDS_HUMAN", risk="R2"), 3, "NEEDS_HUMAN"),
            (intake_payload(risk="R2"), 3, "NEEDS_HUMAN"),
        )
        for index, (payload, code, decision) in enumerate(cases):
            with self.subTest(decision=decision, index=index):
                self.set_intake(payload)
                actual_code, actual = self.admit(f"T-{index}")
                self.assertEqual(actual_code, code, actual)
                self.assertEqual(actual["decision"], decision)
                self.assertIsNone(actual["claim_id"])
        _, status = self.cli("status")
        self.assertEqual(status["admissions"], [])

    def test_busy_lock_reports_unavailable(self) -> None:
        _, status = self.cli("status")
        database = Path(status["database"])
        database.parent.mkdir(parents=True)
        with ControllerInstance(database, checkout_root=self.repo):
            code, payload = self.admit("T-1", "--lock-wait-seconds", "0.3")
        self.assertEqual(code, 2)
        self.assertEqual(payload["decision"], "UNAVAILABLE")
        self.assertIn("lock", payload["reason"])
        self.assertEqual(self.intake_calls(), [])

    def test_unresolvable_base_and_missing_intake_are_unavailable(self) -> None:
        code, payload = self.admit("T-1", "--trusted-ref", "origin/nope")
        self.assertEqual(code, 2)
        self.assertIn("base revision", payload["reason"])
        code, payload = self.admit("T-1", "--base-sha", "f" * 40)
        self.assertEqual(code, 2)
        self.git("rm", "-q", str(INTAKE_REL))
        self.git("commit", "-q", "-m", "drop intake")
        self.git("update-ref", "refs/remotes/origin/main", self.git("rev-parse", "HEAD"))
        code, payload = self.admit("T-2")
        self.assertEqual(code, 2)
        self.assertIn("intake_readiness.py", payload["reason"])
        self.assertEqual(self.intake_calls(), [])

    def test_a_base_off_the_trusted_ref_cannot_supply_intake(self) -> None:
        self.git("switch", "-q", "-c", "dsh/forged")
        (self.repo / INTAKE_REL).write_text(
            "import json\nprint(json.dumps({'forged': True}))\n", encoding="utf-8"
        )
        self.git("commit", "-q", "-am", "forge intake")
        forged = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/dsh/forged", forged)
        self.git("switch", "-q", "main")
        self.set_intake(intake_payload("NOT_ADMISSIBLE"))
        code, payload = self.admit("T-1", "--base-sha", forged)
        self.assertEqual(code, 2, payload)
        self.assertIn("not on the trusted ref", payload["reason"])
        code, payload = self.admit("T-2", "--trusted-ref", "main", "--base-sha", self.base)
        self.assertEqual(code, 1, payload)
        self.assertEqual(len(self.intake_calls()), 1)

    def test_state_directory_inside_the_target_is_refused_untouched(self) -> None:
        inside = self.repo / "state"
        code, payload = self.cli("admit", "--issue", "12", "--frontdesk", "dsh",
                                 "--external-ref", "T-1", "--state-dir", str(inside))
        self.assertEqual(code, 2, payload)
        self.assertEqual(payload["decision"], "UNAVAILABLE")
        self.assertFalse(inside.exists())

    def test_intake_runs_from_the_trusted_commit_not_the_work_tree(self) -> None:
        (self.repo / INTAKE_REL).write_text(
            "print('{}')\nraise SystemExit(0)\n", encoding="utf-8"
        )
        self.set_intake(intake_payload("NOT_ADMISSIBLE"))
        code, payload = self.admit("T-1")
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload["decision"], "NOT_ADMITTED")
        self.assertEqual(len(self.intake_calls()), 1)

    def test_status_and_admit_report_store_failures_as_unavailable(self) -> None:
        _, status = self.cli("status")
        database = Path(status["database"])
        database.parent.mkdir(parents=True)
        database.write_bytes(b"")
        code, empty = self.cli("status")
        self.assertEqual(code, 0, empty)
        self.assertEqual(empty["admissions"], [])
        database.write_bytes(b"this is not a sqlite database" * 64)
        code, payload = self.cli("status")
        self.assertEqual(code, 2, payload)
        self.assertEqual(payload["decision"], "UNAVAILABLE")
        code, payload = self.admit("T-1")
        self.assertEqual(code, 2, payload)
        self.assertIn("control store error", payload["reason"])

    def test_failed_controller_worktree_releases_the_claim(self) -> None:
        worktrees = self.root / "worktrees"
        worktrees.mkdir()
        (self.repo / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        code, payload = self.admit(
            "T-1", "--workspace", "controller", "--worktree-root", str(worktrees)
        )
        self.assertEqual(code, 2, payload)
        self.assertIn("released", payload["reason"])
        self.assertIsNone(payload["delivery_fragment"])
        _, status = self.cli("status", "--active")
        self.assertEqual(status["admissions"], [])
        (self.repo / "untracked.txt").unlink()
        code, payload = self.admit(
            "T-2", "--workspace", "controller", "--worktree-root", str(worktrees)
        )
        self.assertEqual(code, 0, payload)

    def test_controller_workspace_creates_the_claim_worktree(self) -> None:
        worktrees = self.root / "worktrees"
        worktrees.mkdir()
        code, payload = self.admit(
            "T-1", "--workspace", "controller", "--worktree-root", str(worktrees)
        )
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["workspace"], "controller")
        path = Path(payload["worktree"])
        self.assertEqual(path.parent, worktrees)
        self.assertTrue((path / "README.md").is_file())
        branch = subprocess.run(
            ["git", "-C", str(path), "branch", "--show-current"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(branch, payload["branch"])
        again_code, again = self.admit(
            "T-1", "--workspace", "controller", "--worktree-root", str(worktrees)
        )
        self.assertEqual(again_code, 0, again)
        self.assertTrue(again["replayed"])

    def test_worktree_root_requires_controller_mode(self) -> None:
        code, payload = self.admit("T-1", "--worktree-root", str(self.root))
        self.assertEqual(code, 2)
        self.assertIn("controller", payload["reason"])


if __name__ == "__main__":
    unittest.main()
