#!/usr/bin/env python3
"""Runs the DSH binding's prepare command against the gate fixture (W4).

DSH runs `.agents/frontdesk/dsh/prepare.sh` before a ticket's first
assignment, with the ticket described in `DSH_SUPERAGENT_*` variables. These
tests stand in for DSH: an admitted ticket gets its directory on the branch DSH
binds pull requests by, the agent's delivery passes the release gate, and every
refusal fails the prepare command without creating the directory.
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

PREPARE = ROOT / ".agents" / "frontdesk" / "dsh" / "prepare.sh"
NAME = "calm-otter"
BRANCH = f"dsh/12/{NAME}"


@unittest.skipIf(shutil.which("sh") is None, "POSIX sh is required")
class DshPrepareTests(GateCliFixture):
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
        self.tickets = self.root / "tickets"
        self.tickets.mkdir()
        self.dir = self.tickets / NAME
        # prepare.sh runs python3 from PATH; make that this interpreter.
        shim = self.bin / "python3"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        shim.chmod(shim.stat().st_mode | stat.S_IXUSR)

    def prepare(
        self, *extra: str, controller: Path | None = None, **variables: str
    ) -> subprocess.CompletedProcess[str]:
        environment = self.environment()
        environment.update(
            DSH_SUPERAGENT_GITHUB_REPOSITORY="example/repo",
            DSH_SUPERAGENT_GITHUB_NUMBER="12",
            DSH_SUPERAGENT_GITHUB_PR_HEAD="",
            DSH_SUPERAGENT_TICKET="TK-1",
            DSH_SUPERAGENT_NAME=NAME,
            DSH_SUPERAGENT_DIR=str(self.dir),
            GROUNDWORK_SH=self.SHELL,
        )
        environment.update(variables)
        return subprocess.run(
            [
                self.SHELL,
                str(PREPARE),
                "--controller",
                str(controller or self.target),
                "--work-clone",
                str(self.work),
                "--gh-repo",
                "example/repo",
                *extra,
            ],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
            env=environment,
        )

    def notes(self) -> Path:
        git_dir = self.git(self.dir, "rev-parse", "--absolute-git-dir")
        return Path(git_dir) / "groundwork-delivery.md"

    def active_admissions(self) -> list:
        _, status = self.cli("status", "--active")
        return status["admissions"]

    def test_admitted_ticket_gets_its_worktree_and_passes_the_gate(self) -> None:
        process = self.prepare()
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.git(self.dir, "branch", "--show-current"), BRANCH)
        self.assertEqual(self.git(self.dir, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git(self.dir, "status", "--porcelain"), "")
        notes = self.notes().read_text(encoding="utf-8")
        for needle in (BRANCH, self.base, "Refs #12", "Draft PR"):
            self.assertIn(needle, notes)
        self.assertIn(notes.strip(), process.stdout)
        [admission] = self.active_admissions()
        self.assertEqual(admission["claims"][0]["branch"], BRANCH)

        # The agent delivers on the ticket's branch; DSH would push it and
        # open the Draft PR, which binds to the ticket by the branch's leaf.
        (self.dir / "src" / "feature.txt").write_text("fine, delivered\n", encoding="utf-8")
        self.git(self.dir, "commit", "-q", "-am", "Deliver (Refs #12)")
        head = self.git(self.dir, "rev-parse", "HEAD")
        self.git(self.origin, "fetch", "-q", str(self.work), f"refs/heads/{BRANCH}")
        self.open_pr(head, headRefName=BRANCH)
        code, gated = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 0, gated)
        self.assertEqual(gated["decision"], "PASSED")

        # A retried ticket reuses its worktree and keeps the agent's work.
        again = self.prepare()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(self.git(self.dir, "rev-parse", "HEAD"), head)

    def test_deleted_ticket_directory_is_created_again(self) -> None:
        self.assertEqual(self.prepare().returncode, 0)
        shutil.rmtree(self.dir)
        process = self.prepare()
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.git(self.dir, "branch", "--show-current"), BRANCH)

    def test_failure_after_admission_is_recovered_by_a_retry(self) -> None:
        # A stray branch of the same name that does not descend from the base.
        self.git(self.work, "switch", "-q", "--orphan", BRANCH)
        self.git(self.work, "commit", "-q", "--allow-empty", "-m", "stray")
        self.git(self.work, "switch", "-q", "main")
        process = self.prepare()
        self.assertEqual(process.returncode, 2, process.stdout + process.stderr)
        self.assertIn("the admission stands", process.stderr)
        self.assertFalse(self.dir.exists())
        self.git(self.work, "branch", "-q", "-D", BRANCH)
        again = self.prepare()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(len(self.active_admissions()), 1)
        self.assertEqual(self.git(self.dir, "rev-parse", "HEAD"), self.base)

    def test_existing_branch_from_the_base_is_checked_out(self) -> None:
        self.git(self.work, "branch", BRANCH, self.base)
        process = self.prepare()
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.git(self.dir, "branch", "--show-current"), BRANCH)

    def test_refresh_admits_from_the_current_trusted_ref(self) -> None:
        self.write(self.origin / "docs.txt", "newer\n")
        self.git(self.origin, "add", "docs.txt")
        self.git(self.origin, "commit", "-q", "-m", "newer main")
        tip = self.git(self.origin, "rev-parse", "HEAD")
        process = self.prepare(DSH_SUPERAGENT_GITHUB_REPOSITORY="Example/Repo")
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.git(self.dir, "rev-parse", "HEAD"), tip)

    def test_worktree_on_another_branch_is_refused_before_admission(self) -> None:
        self.git(self.work, "worktree", "add", "-q", "-b", "other", str(self.dir), self.base)
        process = self.prepare()
        self.assertEqual(process.returncode, 2, process.stdout + process.stderr)
        self.assertIn("not this ticket's branch", process.stderr)
        self.assertEqual(self.active_admissions(), [])

    def test_existing_empty_directory_is_used(self) -> None:
        self.dir.mkdir()
        process = self.prepare()
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.git(self.dir, "branch", "--show-current"), BRANCH)

    def test_foreign_directory_is_refused(self) -> None:
        self.dir.mkdir()
        (self.dir / "leftover").write_text("x\n", encoding="utf-8")
        process = self.prepare()
        self.assertEqual(process.returncode, 2, process.stdout + process.stderr)
        self.assertIn("not this ticket's worktree", process.stderr)

    def test_refusals_fail_the_prepare_command_and_create_nothing(self) -> None:
        self.intake.write_text(
            json.dumps(intake_payload("NOT_ADMISSIBLE", decision="补齐合同段落")),
            encoding="utf-8",
        )
        cases = (
            ("not admissible", {}, (), None, 1, "NOT_ADMITTED"),
            ("pull request ticket", {"DSH_SUPERAGENT_GITHUB_PR_HEAD": "refs/pull/3/head"},
             (), None, 1, "only Change Issues"),
            ("other repository", {"DSH_SUPERAGENT_GITHUB_REPOSITORY": "other/repo"},
             (), None, 2, "not the bound repository"),
            ("bad number", {"DSH_SUPERAGENT_GITHUB_NUMBER": "12a"}, (), None, 2, "issue number"),
            ("missing ticket", {"DSH_SUPERAGENT_TICKET": ""}, (), None, 2, "TICKET"),
            ("shared clone", {}, (), self.work, 2, "same repository"),
            ("unknown option", {}, ("--force",), None, 2, "unknown argument"),
            ("bad leaf", {"DSH_SUPERAGENT_NAME": "a/b"}, (), None, 2, "UNAVAILABLE"),
            ("relative directory", {"DSH_SUPERAGENT_DIR": "tickets/x"}, (), None, 2,
             "absolute path"),
        )
        for label, variables, extra, controller, code, needle in cases:
            with self.subTest(label):
                process = self.prepare(*extra, controller=controller, **variables)
                self.assertEqual(process.returncode, code, process.stdout + process.stderr)
                self.assertIn(needle, process.stderr)
                self.assertFalse(self.dir.exists())
        self.assertEqual(self.active_admissions(), [])
        self.assertEqual(self.git(self.work, "branch", "--list", "dsh/*"), "")


@unittest.skipIf(shutil.which("dash") is None, "dash is not installed")
class DshPrepareDashTests(DshPrepareTests):
    """The same cases under dash, a strict POSIX shell."""

    SHELL = "dash"


if __name__ == "__main__":
    unittest.main()
