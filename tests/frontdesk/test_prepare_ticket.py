#!/usr/bin/env python3
"""Runs the shared ticket preparation as a front desk without a branch leaf.

`.agents/frontdesk/prepare_ticket.sh` is what every binding uses to admit a
ticket and create its directory; the DSH binding passes a branch leaf
(`test_dsh_prepare.py`). These tests cover the other shape, used by the
desktop app binding: the admitted branch is `<agent>/<issue>-<slug>`.
"""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import sys
import unittest
from pathlib import Path

from tests.frontdesk.gate_support import PR_NUMBER, ROOT, GateCliFixture
from tests.frontdesk.support import intake_payload

PREPARE = ROOT / ".agents" / "frontdesk" / "prepare_ticket.sh"
BRANCH = "claude/12-fix-the-readme-typo"


@unittest.skipIf(shutil.which("sh") is None, "POSIX sh is required")
class PrepareTicketTests(GateCliFixture):
    SHELL = "sh"

    def setUp(self) -> None:
        super().setUp()
        self.work = self.root / "work"
        subprocess.run(
            ["git", "clone", "-q", str(self.origin), str(self.work)],
            check=True,
            capture_output=True,
            timeout=60,
        )
        self.dir = self.root / "tickets" / "issue-12"
        shim = self.bin / "python3"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        shim.chmod(shim.stat().st_mode | stat.S_IXUSR)

    def prepare(self, *overrides: str, drop: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
        options = {
            "--controller": str(self.target),
            "--work-clone": str(self.work),
            "--gh-repo": "example/repo",
            "--issue": "12",
            "--frontdesk": "desktop",
            "--agent-id": "claude",
            "--ticket": "issue12-1",
            "--dir": str(self.dir),
            "--requested-by": "owner",
        }
        for option in drop:
            options.pop(option)
        arguments = [item for pair in options.items() for item in pair]
        return subprocess.run(
            [self.SHELL, str(PREPARE), *arguments, *overrides],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
            env=self.environment(),
        )

    def active_admissions(self) -> list:
        _, status = self.cli("status", "--active")
        return status["admissions"]

    def test_admitted_ticket_is_prepared_and_its_delivery_passes_the_gate(self) -> None:
        process = self.prepare()
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertIn(f"on branch {BRANCH} from {self.base}", process.stdout)
        self.assertEqual(self.git(self.dir, "branch", "--show-current"), BRANCH)
        self.assertEqual(self.git(self.dir, "status", "--porcelain"), "")
        git_dir = Path(self.git(self.dir, "rev-parse", "--absolute-git-dir"))
        notes = (git_dir / "groundwork-delivery.md").read_text(encoding="utf-8")
        for needle in (BRANCH, self.base, "Refs #12", "desktop/issue12-1"):
            self.assertIn(needle, notes)

        (self.dir / "src" / "feature.txt").write_text("fine, delivered\n", encoding="utf-8")
        self.git(self.dir, "commit", "-q", "-am", "Deliver (Refs #12)")
        head = self.git(self.dir, "rev-parse", "HEAD")
        self.git(self.origin, "fetch", "-q", str(self.work), f"refs/heads/{BRANCH}")
        self.open_pr(head, headRefName=BRANCH)
        code, gated = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 0, gated)
        self.assertEqual(gated["decision"], "PASSED")

        again = self.prepare()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(self.git(self.dir, "rev-parse", "HEAD"), head)

    def test_worktree_on_another_slug_of_the_issue_is_refused_after_admission(self) -> None:
        self.git(self.work, "worktree", "add", "-q", "-b", "claude/12-other", str(self.dir), self.base)
        process = self.prepare()
        self.assertEqual(process.returncode, 2, process.stdout + process.stderr)
        self.assertIn("not the admitted branch", process.stderr)
        self.assertIn("the admission stands", process.stderr)

    def test_existing_local_branch_from_the_base_is_checked_out(self) -> None:
        self.git(self.work, "branch", BRANCH, self.base)
        process = self.prepare()
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.git(self.dir, "branch", "--show-current"), BRANCH)

    def test_refusals_create_nothing(self) -> None:
        self.intake.write_text(
            json.dumps(intake_payload("NOT_ADMISSIBLE", decision="补齐合同段落")),
            encoding="utf-8",
        )
        cases = (
            ("not admissible", (), (), 1, "NOT_ADMITTED"),
            ("missing ticket", (), ("--ticket",), 2, "--ticket is required"),
            ("missing directory", (), ("--dir",), 2, "--dir is required"),
            ("relative directory", ("--dir", "tickets/x"), (), 2, "absolute path"),
            ("bad issue", ("--issue", "012"), (), 2, "not an issue number"),
            ("unknown option", ("--force",), (), 2, "unknown argument"),
        )
        for label, overrides, drop, code, needle in cases:
            with self.subTest(label):
                process = self.prepare(*overrides, drop=drop)
                self.assertEqual(process.returncode, code, process.stdout + process.stderr)
                self.assertIn(needle, process.stderr)
                self.assertFalse(self.dir.exists())
        self.assertEqual(self.active_admissions(), [])

    def test_worktree_of_another_issue_is_refused_before_admission(self) -> None:
        self.git(self.work, "worktree", "add", "-q", "-b", "claude/120-x", str(self.dir), self.base)
        process = self.prepare()
        self.assertEqual(process.returncode, 2, process.stdout + process.stderr)
        self.assertIn("not this ticket's branch", process.stderr)
        self.assertEqual(self.active_admissions(), [])


@unittest.skipIf(shutil.which("dash") is None, "dash is not installed")
class PrepareTicketDashTests(PrepareTicketTests):
    """The same cases under dash, a strict POSIX shell."""

    SHELL = "dash"


if __name__ == "__main__":
    unittest.main()
