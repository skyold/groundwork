#!/usr/bin/env python3
"""End-to-end tests of `frontdesk.py gate` and `settle` (Requirement #5 W3b).

See tests/frontdesk/gate_support.py for the fixture: a local origin standing in
for GitHub, a controller clone, a fake gh and this checkout's real
verify_repo.py running a one-check manifest. Nothing touches the network.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from groundwork.control_plane import operation_key

from tests.frontdesk.gate_support import BRANCH, CLI, MANIFEST, PR_NUMBER, GateCliFixture


def load_cli():
    spec = importlib.util.spec_from_file_location("frontdesk_gate_cli_under_test", CLI)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(module)
    return module


def verification_facts(database: Path) -> list[dict]:
    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            "SELECT payload_json FROM events WHERE kind = 'work_item.verification_recorded'"
        ).fetchall()
    return [json.loads(row[0]) for row in rows]


class GateFlowTests(GateCliFixture):
    def test_pass_rerun_comment_once_then_settle(self) -> None:
        admitted = self.admit()
        head = self.deliver("fine, typo fixed\n")
        self.open_pr(head)

        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 0, result)
        self.assertEqual(result["decision"], "PASSED")
        self.assertEqual(result["head_sha"], head)
        self.assertEqual(result["risk"], "R1")
        self.assertEqual(result["required_review"], "I1")
        self.assertRegex(result["receipt_digest"], r"^[0-9a-f]{64}$")
        self.assertEqual(result["comment"]["status"], "succeeded")
        comments = self.comments()
        self.assertEqual(len(comments), 1)
        body = comments[0]["body"]
        self.assertIn(head, body)
        self.assertIn(result["receipt_digest"], body)
        self.assertIn("<!-- groundwork-op:", body)
        self.assertEqual(comments[0]["endpoint"], f"repos/example/repo/issues/{PR_NUMBER}/comments")
        self.assertEqual(self.verification_leftovers(), ["verify"])

        # A rerun verifies afresh (a new receipt) but comments only once.
        code, again = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 0, again)
        self.assertNotEqual(again["receipt_digest"], result["receipt_digest"])
        self.assertTrue(again["comment"]["deduplicated"])
        self.assertEqual(len(self.comments()), 1)
        self.assertEqual(len(verification_facts(self.state_dir() / "control.sqlite3")), 2)
        self.assertEqual(
            [(line["command"], line["decision"]) for line in self.northstar()],
            [("gate", "PASSED")],
        )

        _, status = self.cli("status")
        (entry,) = status["admissions"]
        self.assertEqual(entry["work_item_state"], "VALIDATING")

        code, refused = self.cli("settle", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 4, refused)
        self.set_pr_state("MERGED")
        code, settled = self.cli("settle", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 0, settled)
        self.assertEqual(settled["decision"], "SETTLED")
        self.assertEqual(settled["claim"], "released")
        self.assertEqual(settled["claim_id"], admitted["claim_id"])
        code, repeated = self.cli("settle", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 0, repeated)
        self.assertEqual(repeated["claim"], "already")
        self.assertEqual(
            [(line["command"], line["decision"]) for line in self.northstar()],
            [("gate", "PASSED"), ("settle", "REFUSED"), ("settle", "SETTLED")],
        )
        code, after = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 4, after)

    def test_failure_requests_changes_and_a_fix_passes(self) -> None:
        self.admit()
        broken = self.deliver("broken\n")
        self.open_pr(broken)
        code, failed = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 1, failed)
        self.assertEqual(failed["decision"], "FAILED")
        _, status = self.cli("status")
        self.assertEqual(status["admissions"][0]["work_item_state"], "CHANGES_REQUESTED")

        fixed = self.deliver("fixed\n")
        self.open_pr(fixed)
        code, passed = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 0, passed)
        self.assertEqual(len(self.comments()), 2)
        self.assertIn("FAILED", self.comments()[0]["body"])
        self.assertIn("PASSED", self.comments()[1]["body"])

    def test_a_forged_fact_is_never_adopted(self) -> None:
        """A passed fact the code under test wrote into the store changes nothing."""
        admitted = self.admit()
        broken = self.deliver("broken\n")
        self.open_pr(broken)
        database = self.state_dir() / "control.sqlite3"
        forged = {
            "kind": "work_item.verification_recorded",
            "run_id": "forged",
            "head_sha": broken,
            "status": "passed",
            "digest": "f" * 64,
            "recorded_at": "2026-12-05T00:00:00Z",
        }
        with sqlite3.connect(database) as connection:
            connection.execute(
                "INSERT INTO events (at, kind, subject, payload_json) VALUES (?, ?, ?, ?)",
                (
                    "2026-12-05T00:00:00Z",
                    "work_item.verification_recorded",
                    f"work_item:{admitted['work_item_id']}",
                    json.dumps(forged),
                ),
            )
        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 1, result)
        self.assertEqual(result["decision"], "FAILED")

    def test_surface_changes_need_a_human_and_run_nothing(self) -> None:
        self.admit()
        for path in ("tests/check_feature.py", ".agents/verification/manifest.json"):
            with self.subTest(path=path):
                head = self.deliver("print('lenient')\n", path=path)
                self.open_pr(head)
                code, result = self.cli("gate", "--pr", str(PR_NUMBER))
                self.assertEqual(code, 3, result)
                self.assertEqual(result["decision"], "NEEDS_HUMAN")
                self.assertIn(path, result["surface_changes"])
                self.assertIsNone(result["receipt_digest"])
                self.assertIn(path, self.comments()[-1]["body"])
        self.assertFalse((self.state_dir() / "receipts").exists())

    def test_a_stale_base_runs_no_outdated_checks(self) -> None:
        """main changed its manifest after admission: the old copy cannot judge."""
        self.admit()
        manifest = dict(MANIFEST)
        manifest["checks"] = [dict(MANIFEST["checks"][0], timeout_seconds=30)]
        self.write(
            self.origin / ".agents/verification/manifest.json",
            json.dumps(manifest, indent=2) + "\n",
        )
        self.git(self.origin, "commit", "-q", "-am", "tighten the manifest")
        self.git(self.target, "fetch", "-q", "origin")
        head = self.deliver("fine, delivered\n")
        self.open_pr(head)
        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 3, result)
        self.assertIn(".agents/verification/manifest.json", result["surface_changes"])
        self.assertIn("rebase", result["reasons"][0])

    def test_a_merge_during_verification_records_nothing(self) -> None:
        self.admit()
        self.deliver("fine, delivered\n")
        head = self.deliver("merge me\n", path="src/merge-during-gate")
        self.open_pr(head)
        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 4, result)
        self.assertIn("MERGED", result["reasons"][0])
        self.assertEqual(self.comments(), [])
        self.assertEqual(verification_facts(self.state_dir() / "control.sqlite3"), [])
        _, status = self.cli("status")
        self.assertEqual(status["admissions"][0]["work_item_state"], "CLAIMED")


class GatePrecheckTests(GateCliFixture):
    def test_delivery_rule_breaks_need_a_human_before_any_fetch(self) -> None:
        self.admit()
        head = self.deliver("fine, delivered\n")
        cases = (
            {"isDraft": False},
            {"body": "Closes #12"},
            {"body": "Refs #12\nFixes https://github.invalid/example/repo/issues/12"},
            {"body": "no reference"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self.open_pr(head, publish=False, **overrides)
                code, result = self.cli("gate", "--pr", str(PR_NUMBER))
                self.assertEqual(code, 3, result)
                self.assertEqual(result["decision"], "NEEDS_HUMAN")
        self.assertEqual(self.git(self.target, "for-each-ref", "refs/groundwork"), "")

    def test_foreign_branches_and_closed_prs_are_refused_without_comment(self) -> None:
        self.admit()
        head = self.deliver("fine, delivered\n")
        cases = (
            {"headRefName": "someone/else"},
            {"state": "CLOSED"},
            {"isCrossRepository": True},
            {"createdAt": "2000-01-01T00:00:00Z"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self.open_pr(head, **overrides)
                code, result = self.cli("gate", "--pr", str(PR_NUMBER))
                self.assertEqual(code, 4, result)
        self.assertEqual(self.comments(), [])
        _, status = self.cli("status")
        self.assertEqual(status["admissions"][0]["work_item_state"], "CLAIMED")

    def test_settle_refuses_an_older_pull_request_on_a_reused_branch(self) -> None:
        admitted = self.admit()
        head = self.deliver("fine, delivered\n")
        self.open_pr(head, state="CLOSED", createdAt="2000-01-01T00:00:00Z")
        code, result = self.cli("settle", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 4, result)
        _, status = self.cli("status", "--active")
        self.assertEqual(status["admissions"][0]["claims"][0]["claim_id"], admitted["claim_id"])

    def test_no_admission_database_is_refused(self) -> None:
        head = self.deliver("fine, delivered\n")
        self.open_pr(head)
        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 4, result)
        self.assertEqual(result["decision"], "REFUSED")

    def test_a_moved_head_is_unavailable(self) -> None:
        self.admit()
        first = self.deliver("fine, delivered\n")
        second = self.deliver("still fine\n")
        self.open_pr(second, publish=False)
        self.git(self.origin, "update-ref", f"refs/pull/{PR_NUMBER}/head", first)
        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 2, result)
        self.assertIn("head moved", result["reasons"][0])
        self.assertEqual(self.comments(), [])

    def test_a_head_off_the_admitted_base_needs_a_human(self) -> None:
        self.admit()
        self.git(self.origin, "switch", "-q", "--orphan", BRANCH)
        self.write(self.origin / "src/feature.txt", "unrelated\n")
        self.git(self.origin, "add", "src/feature.txt")
        self.git(self.origin, "commit", "-q", "-m", "unrelated history")
        head = self.git(self.origin, "rev-parse", "HEAD")
        self.git(self.origin, "switch", "-q", "-f", "main")
        self.open_pr(head)
        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 3, result)
        self.assertIn("does not descend", result["reasons"][0])

    def test_risky_local_config_and_lease_bounds_are_unavailable(self) -> None:
        self.admit()
        head = self.deliver("fine, delivered\n")
        self.open_pr(head)
        code, result = self.cli("gate", "--pr", str(PR_NUMBER), "--lease-seconds", "999999999")
        self.assertEqual(code, 2, result)
        self.git(self.target, "config", "core.sshCommand", "ssh -o ProxyCommand=evil")
        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 2, result)
        self.assertIn("core.sshcommand", result["reason"].casefold())
        self.assertEqual(self.comments(), [])

    def test_config_bypasses_and_a_foreign_repository_are_unavailable(self) -> None:
        self.admit()
        head = self.deliver("fine, delivered\n")
        self.open_pr(head)
        self.git(self.target, "config", "extensions.worktreeConfig", "true")
        self.git(self.target, "config", "--worktree", "core.sshCommand", "touch pwned")
        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 2, result)
        self.assertIn("worktreeconfig", result["reason"].casefold())
        self.git(self.target, "config", "--unset", "extensions.worktreeConfig")
        (self.target / ".git" / "config.worktree").unlink()
        alternates = self.target / ".git" / "objects" / "info" / "alternates"
        alternates.write_text(str(self.origin / ".git" / "objects") + "\n", encoding="utf-8")
        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 2, result)
        self.assertIn("alternates", result["reason"])
        alternates.unlink()
        self.open_pr(head, url=f"https://github.invalid/other/repo/pull/{PR_NUMBER}")
        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 2, result)
        self.assertIn("not the bound example/repo", result["reason"])
        self.open_pr(head)
        code, result = self.cli("gate", "--pr", str(PR_NUMBER), "--no-comment")
        self.assertEqual(code, 0, result)


class GateWritebackTests(GateCliFixture):
    def test_unknown_comment_outcome_is_reconciled_without_a_duplicate(self) -> None:
        self.admit()
        head = self.deliver("fine, delivered\n")
        self.open_pr(head)
        (self.fakegh / "lose-response").touch()
        code, first = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 0, first)
        self.assertEqual(first["comment"]["status"], "unknown")
        self.assertEqual(len(self.comments()), 1)

        (self.fakegh / "lose-response").unlink()
        code, second = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 0, second)
        self.assertIn(second["comment"]["status"], ("succeeded", "reconciled"))
        self.assertEqual(len(self.comments()), 1)

    def test_api_outage_leaves_no_comment_and_a_retry_writes_one(self) -> None:
        self.admit()
        head = self.deliver("fine, delivered\n")
        self.open_pr(head)
        (self.fakegh / "api-down").touch()
        code, first = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 0, first)
        self.assertEqual(first["comment"]["status"], "unknown")
        (self.fakegh / "api-down").unlink()
        code, second = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 0, second)
        self.assertEqual(len(self.comments()), 1)

    def test_a_pasted_marker_from_another_account_does_not_count(self) -> None:
        self.admit()
        head = self.deliver("fine, delivered\n")
        self.open_pr(head)
        payload = {"pr": PR_NUMBER, "head_sha": head, "decision": "PASSED"}
        key = operation_key(
            f"frontdesk-gate:pr:{PR_NUMBER}:attempt:1", "frontdesk.gate-comment", payload
        )
        self.add_foreign_comment(f"looks good\n<!-- groundwork-op:{key} -->\n")
        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 0, result)
        self.assertEqual(result["comment"]["status"], "succeeded")
        self.assertEqual(
            [comment["author"] for comment in self.comments()],
            ["frontdesk-bot", "groundwork-bot"],
        )

    def test_no_comment_flag_writes_nothing(self) -> None:
        self.admit()
        head = self.deliver("fine, delivered\n")
        self.open_pr(head)
        code, result = self.cli("gate", "--pr", str(PR_NUMBER), "--no-comment")
        self.assertEqual(code, 0, result)
        self.assertIsNone(result["comment"])
        self.assertFalse(any(call[0] == "api" for call in self.gh_calls()))


class VerificationRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cli = load_cli()
        temporary = tempfile.TemporaryDirectory(prefix="frontdesk-verify-unit-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_environment_carries_no_tokens_and_a_throwaway_home(self) -> None:
        with mock.patch.dict(
            os.environ, {"GH_TOKEN": "x", "GITHUB_TOKEN": "y", "HOME": "/Users/real"}
        ):
            environment = self.cli.verification_environment(self.root / "h", self.root / "t")
        self.assertNotIn("GH_TOKEN", environment)
        self.assertNotIn("GITHUB_TOKEN", environment)
        self.assertEqual(environment["HOME"], str(self.root / "h"))
        self.assertEqual(environment["TMPDIR"], str(self.root / "t"))

    def test_an_exit_code_that_disagrees_or_a_planted_receipt_is_unavailable(self) -> None:
        worktree = self.root / "worktree"
        script = worktree / ".agents/skills/deliver-change/scripts/verify_repo.py"
        script.parent.mkdir(parents=True)
        script.write_text(
            "import sys\n"
            "out = sys.argv[sys.argv.index('--output') + 1]\n"
            "open(out, 'w').write('{}')\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        output = self.root / "receipt.json"
        with self.assertRaises(self.cli.CommandUnavailable) as caught:
            self.cli.run_verification(
                worktree, risk="R1", head_sha="a" * 40, output=output, check_ids=("x",)
            )
        self.assertIn("exited 2", str(caught.exception))
        with self.assertRaises(self.cli.CommandUnavailable) as caught:
            self.cli.run_verification(
                worktree, risk="R1", head_sha="a" * 40, output=output, check_ids=("x",)
            )
        self.assertIn("already exists", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
