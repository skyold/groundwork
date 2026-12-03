#!/usr/bin/env python3
"""Tests for the base-side L2 policy verifier (Issue #77)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.policy_support import (  # noqa: E402
    BUNDLE_REL,
    L2_PATHS,
    LOCK_REL,
    read_entries,
    rewrite_bundle,
    write_lock,
    write_policy_fixture,
)

CHECKER = ROOT / ".agents/skills/deliver-change/scripts/check_l2_externally.py"
CHECKER_REL = ".agents/skills/deliver-change/scripts/check_l2_policy.py"


def git(repo: Path, *arguments: str) -> str:
    argv = ["git", "-C", str(repo), *arguments]
    completed = subprocess.run(argv, check=True, capture_output=True, text=True)
    return completed.stdout


class ExternalPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="l2-external-test-")
        self.addCleanup(self._temporary.cleanup)
        self.repo = Path(self._temporary.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        # The base commit carries a real checker: copy the repository's own.
        target = self.repo / CHECKER_REL
        target.parent.mkdir(parents=True)
        target.write_bytes((ROOT / CHECKER_REL).read_bytes())
        self.sealed = write_policy_fixture(self.repo)
        self.base = self.commit("base")
        # The verifier only trusts a base that is on the published main history.
        git(self.repo, "update-ref", "refs/remotes/origin/main", self.base)

    def commit(self, message: str) -> str:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD").strip()

    def check(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        argv = [
            sys.executable,
            "-B",
            str(CHECKER),
            "--repo",
            str(self.repo),
            "--json",
            *arguments,
        ]
        return subprocess.run(argv, capture_output=True, text=True)

    def register_and_change(self) -> str:
        (self.repo / L2_PATHS[0]).write_text("next AGENTS.md\n", encoding="utf-8")
        return rewrite_bundle(self.repo, read_entries(self.repo))

    def plan_content(self, path: str, text: str) -> str:
        """The digest the intended content will produce, before writing it."""
        entries = read_entries(self.repo)
        entries[path] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        from tests.policy_support import bundle_digest

        return bundle_digest(entries)

    def test_accepts_a_registered_pending_change(self) -> None:
        planned = "next AGENTS.md\n"
        next_digest = self.plan_content(L2_PATHS[0], planned)
        write_lock(self.repo, self.sealed, pending=next_digest)
        registration = self.commit("register")
        # Registration merges to main before the content change is verified.
        git(self.repo, "update-ref", "refs/remotes/origin/main", registration)
        (self.repo / L2_PATHS[0]).write_text(planned, encoding="utf-8")
        self.assertEqual(rewrite_bundle(self.repo, read_entries(self.repo)), next_digest)
        head = self.commit("change")
        completed = self.check("--base", registration, "--head", head)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["overall"], "passed")
        self.assertEqual(result["l2_policy_digest"], next_digest)
        self.assertEqual(result["mode"], "pending-consumed")
        self.assertEqual(result["base_sha"], registration)
        self.assertEqual(result["base_source"], "explicit-ancestor-of-origin-main")
        self.assertEqual(result["head_sha"], head)
        self.assertEqual(
            result["base_tree"],
            git(self.repo, "rev-parse", f"{registration}^{{tree}}").strip(),
        )
        self.assertEqual(
            result["head_tree"],
            git(self.repo, "rev-parse", f"{head}^{{tree}}").strip(),
        )
        workspace = Path(result["workspace"])
        self.assertFalse(workspace.is_relative_to(self.repo.resolve()))

    def test_refuses_a_bundle_that_hides_a_tampered_digest(self) -> None:
        (self.repo / L2_PATHS[0]).write_text("tampered rules\n", encoding="utf-8")
        rewrite_bundle(self.repo, read_entries(self.repo))
        head = self.commit("self-consistent tamper")
        completed = self.check("--base", self.base, "--head", head)
        self.assertEqual(completed.returncode, 71, completed.stdout + completed.stderr)
        self.assertIn("neither sealed", json.loads(completed.stdout)["error"])

    def test_refuses_a_bundle_that_narrows_the_l2_set(self) -> None:
        entries = read_entries(self.repo)
        del entries[L2_PATHS[-1]]
        rewrite_bundle(self.repo, entries)
        head = self.commit("narrow the set")
        completed = self.check("--base", self.base, "--head", head)
        self.assertEqual(completed.returncode, 71, completed.stdout + completed.stderr)

    def test_refuses_a_head_that_registers_its_own_digest(self) -> None:
        # Registering and changing in one range is a self-sign, refused before
        # the lock is even consulted (exit 72 rather than 71).
        next_digest = self.register_and_change()
        write_lock(self.repo, self.sealed, pending=next_digest)
        head = self.commit("self registration")
        completed = self.check("--base", self.base, "--head", head)
        self.assertEqual(completed.returncode, 72, completed.stdout + completed.stderr)
        self.assertIn(
            "registration, content and settlement",
            json.loads(completed.stdout)["error"],
        )

    def test_refuses_an_unregistered_l2_change(self) -> None:
        self.register_and_change()
        head = self.commit("change without registration")
        completed = self.check("--base", self.base, "--head", head)
        self.assertEqual(completed.returncode, 71, completed.stdout + completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["overall"], "failed")
        self.assertIn("neither sealed", result["error"])

    def test_refuses_a_missing_bundle(self) -> None:
        (self.repo / BUNDLE_REL).unlink()
        head = self.commit("drop the bundle")
        completed = self.check("--base", self.base, "--head", head)
        self.assertEqual(completed.returncode, 71)

    def test_refuses_a_self_signed_change(self) -> None:
        checker = self.repo / CHECKER_REL
        checker.write_text(
            "import sys\nprint('{\"overall\": \"passed\"}')\nsys.exit(0)\n",
            encoding="utf-8",
        )
        (self.repo / L2_PATHS[0]).write_text("rewritten rules\n", encoding="utf-8")
        head = self.commit("self sign")
        completed = self.check("--base", self.base, "--head", head)
        self.assertEqual(completed.returncode, 72, completed.stdout + completed.stderr)
        self.assertIn("self-sign", json.loads(completed.stdout)["error"])

    def test_refuses_l2_content_together_with_the_lock(self) -> None:
        (self.repo / L2_PATHS[0]).write_text("rewritten rules\n", encoding="utf-8")
        rewrite_bundle(self.repo, read_entries(self.repo))
        write_lock(self.repo, "f" * 64)
        head = self.commit("content plus lock")
        completed = self.check("--base", self.base, "--head", head)
        self.assertEqual(completed.returncode, 72, completed.stdout + completed.stderr)
        self.assertIn(
            "registration, content and settlement",
            json.loads(completed.stdout)["error"],
        )

    def test_an_unknown_option_is_a_usage_error(self) -> None:
        argv = [
            sys.executable,
            "-B",
            str(CHECKER),
            "--repo",
            str(self.repo),
            "--json",
            "--bogus",
        ]
        completed = subprocess.run(argv, capture_output=True, text=True)
        self.assertEqual(completed.returncode, 70, completed.stdout + completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["exit_code"], 70)

    def test_uses_the_base_checker_even_when_the_head_rewrites_it(self) -> None:
        checker = self.repo / CHECKER_REL
        checker.write_text(
            "import sys\nprint('{\"overall\": \"passed\"}')\nsys.exit(0)\n",
            encoding="utf-8",
        )
        head = self.commit("rewrite the checker")
        completed = self.check("--base", self.base, "--head", head)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        result = json.loads(completed.stdout)
        base_checker = git(self.repo, "cat-file", "blob", f"{self.base}:{CHECKER_REL}")
        self.assertEqual(
            result["checker_sha256"],
            hashlib.sha256(base_checker.encode("utf-8")).hexdigest(),
        )
        head_checker = (self.repo / CHECKER_REL).read_bytes()
        self.assertNotEqual(
            result["checker_sha256"], hashlib.sha256(head_checker).hexdigest()
        )

    def test_refuses_an_unresolvable_base(self) -> None:
        completed = self.check("--base", "does-not-exist", "--head", "HEAD")
        self.assertEqual(completed.returncode, 70)

    def test_refuses_a_base_that_is_not_on_the_published_main(self) -> None:
        (self.repo / "notes.txt").write_text("candidate\n", encoding="utf-8")
        candidate = self.commit("candidate commit")
        completed = self.check("--base", candidate, "--head", candidate)
        self.assertEqual(completed.returncode, 70, completed.stdout + completed.stderr)
        self.assertIn("not an ancestor of origin/main", json.loads(completed.stdout)["error"])

    def test_refuses_to_guess_a_base_without_a_published_main(self) -> None:
        git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        completed = self.check("--head", "HEAD")
        self.assertEqual(completed.returncode, 70, completed.stdout + completed.stderr)
        self.assertIn("refs/remotes/origin/main", json.loads(completed.stdout)["error"])


if __name__ == "__main__":
    unittest.main()
