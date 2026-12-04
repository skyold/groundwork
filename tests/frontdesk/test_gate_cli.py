#!/usr/bin/env python3
"""End-to-end tests of `frontdesk.py gate` and `settle` (Requirement #5 W3b).

See tests/frontdesk/gate_support.py for the fixture: a local origin standing in
for GitHub, a controller clone, a fake gh and this checkout's real
verify_repo.py running a one-check manifest. Nothing touches the network.
"""

from __future__ import annotations

import re
import sqlite3
import unittest

from tests.frontdesk.gate_support import BRANCH, PR_NUMBER, GateCliFixture


class GateFlowTests(GateCliFixture):
    def test_pass_replay_comment_once_then_settle(self) -> None:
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
        self.assertFalse(result["replayed"])
        self.assertEqual(result["comment"]["status"], "succeeded")
        comments = self.comments()
        self.assertEqual(len(comments), 1)
        body = comments[0]["body"]
        self.assertIn(head, body)
        self.assertIn(result["receipt_digest"], body)
        self.assertIn("<!-- groundwork-op:", body)
        self.assertEqual(comments[0]["endpoint"], f"repos/example/repo/issues/{PR_NUMBER}/comments")
        self.assertEqual(self.verification_leftovers(), ["verify"])

        code, again = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 0, again)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["receipt_digest"], result["receipt_digest"])
        self.assertTrue(again["comment"]["deduplicated"])
        self.assertEqual(len(self.comments()), 1)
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


class GatePrecheckTests(GateCliFixture):
    def test_delivery_rule_breaks_need_a_human_before_any_fetch(self) -> None:
        self.admit()
        head = self.deliver("fine, delivered\n")
        cases = (
            {"isDraft": False},
            {"body": "Closes #12"},
            {"body": "no reference"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self.open_pr(head, publish=False, **overrides)
                code, result = self.cli("gate", "--pr", str(PR_NUMBER))
                self.assertEqual(code, 3, result)
                self.assertEqual(result["decision"], "NEEDS_HUMAN")
        self.assertEqual(
            self.git(self.target, "for-each-ref", "refs/groundwork"), ""
        )

    def test_unknown_branch_and_closed_pr_are_refused_without_comment(self) -> None:
        self.admit()
        head = self.deliver("fine, delivered\n")
        self.open_pr(head, headRefName="someone/else")
        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 4, result)
        self.open_pr(head, state="CLOSED")
        code, result = self.cli("gate", "--pr", str(PR_NUMBER))
        self.assertEqual(code, 4, result)
        self.assertEqual(self.comments(), [])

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

    def test_no_comment_flag_writes_nothing(self) -> None:
        self.admit()
        head = self.deliver("fine, delivered\n")
        self.open_pr(head)
        code, result = self.cli("gate", "--pr", str(PR_NUMBER), "--no-comment")
        self.assertEqual(code, 0, result)
        self.assertIsNone(result["comment"])
        self.assertFalse(any(call[0] == "api" for call in self.gh_calls()))

    def test_verification_environment_carries_no_credentials(self) -> None:
        self.admit()
        head = self.deliver("fine, delivered\n")
        self.open_pr(head)
        code, result = self.cli("gate", "--pr", str(PR_NUMBER), "--no-comment")
        self.assertEqual(code, 0, result)
        receipt_note = [note for note in result.get("notes", []) if note.startswith("receipt: ")]
        self.assertEqual(len(receipt_note), 1)
        receipt = receipt_note[0].split(": ", 1)[1]
        with open(receipt, encoding="utf-8") as handle:
            text = handle.read()
        self.assertNotIn("GH_TOKEN", text)
        self.assertNotIn("FAKE_GH_DIR", text)
        self.assertNotRegex(text, re.compile(r"GROUNDWORK_STATE_DIR"))
        database = self.state_dir() / "control.sqlite3"
        with sqlite3.connect(database) as connection:
            kinds = [row[0] for row in connection.execute("SELECT kind FROM events")]
        self.assertIn("work_item.verification_recorded", kinds)


if __name__ == "__main__":
    unittest.main()
