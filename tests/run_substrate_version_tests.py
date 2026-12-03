#!/usr/bin/env python3
"""Tests for the substrate version checker (ADR-015 C1, Issue #120).

Every test builds a throwaway git repository so the checker's git calls run
against real history: the positive path, the four refusals the Issue names
(missing field, malformed field, unresolvable commit, substrate drift without a
version bump), and the seal semantics of `substrate_commit`: it names the commit
whose declaration already carries the current version, so a bump is two
commits (raise, then seal) and a base pointer is never accepted as a seal.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ".agents/skills/deliver-change/scripts"
CHECKER = REPO_ROOT / SCRIPTS / "check_substrate_version.py"
BOUNDARY = REPO_ROOT / SCRIPTS / "check_substrate_boundary.py"
L2_CHECKER = REPO_ROOT / SCRIPTS / "check_l2_policy.py"
DECLARATION = ".agents/substrate.json"
MANIFEST = ".agents/substrate.manifest.json"
RULES = ".agents/substrate-rules.md"
E_PATHS = [".agents/skills", RULES, DECLARATION, MANIFEST]
NO_SUCH_COMMIT = "0" * 40

BASE_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": os.environ.get("HOME", "/tmp"),
    "LANG": "C.UTF-8",
}


def load_checker():
    spec = importlib.util.spec_from_file_location("_version_under_test", CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["_version_under_test"] = module
    spec.loader.exec_module(module)
    return module


CHECKER_MODULE = load_checker()


class FixtureRepo:
    def __init__(self, root: Path) -> None:
        self.root = root

    def git(self, *arguments: str) -> str:
        result = subprocess.run(
            [
                "git",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "user.name=Fixture",
                "-c",
                "commit.gpgsign=false",
                *arguments,
            ],
            cwd=self.root,
            capture_output=True,
            text=True,
            env=BASE_ENV,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(f"git {arguments} failed: {result.stderr}")
        return result.stdout.strip()

    def write(self, relative: str, text: str) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def declare(self, version: object = "1.0", commit: object = None,
                *, drop: tuple[str, ...] = ()) -> None:
        document: dict[str, object] = {
            "schema_version": 1,
            "project": {"name": "Fixture"},
            "layout": {"source_root": "src", "package": "fixture"},
        }
        if version is not None:
            document["substrate_version"] = version
        if commit is not None:
            document["substrate_commit"] = commit
        for key in drop:
            document.pop(key, None)
        self.write(DECLARATION, json.dumps(document, indent=2) + "\n")

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-qm", message, "--allow-empty")
        return self.git("rev-parse", "HEAD")


class SubstrateVersionTest(unittest.TestCase):
    """Fixture history: base (no version) -> intro (1.0, points at base) -> seal (1.0, points at intro)."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="substrate-version-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.repo = FixtureRepo(self.root)
        self.repo.git("init", "-q", "-b", "main", ".")
        scripts = self.root / SCRIPTS
        scripts.mkdir(parents=True)
        shutil.copyfile(BOUNDARY, scripts / BOUNDARY.name)
        shutil.copyfile(L2_CHECKER, scripts / L2_CHECKER.name)
        self.repo.write(MANIFEST, json.dumps({"schema_version": 1, "e_paths": E_PATHS}))
        self.repo.write(RULES, "# rules v0\n")
        self.repo.write("README.md", "# fixture\n")
        self.repo.declare(version=None)
        self.base = self.repo.commit("baseline without version")
        self.repo.declare("1.0", self.base)
        self.intro = self.repo.commit("introduce substrate_version 1.0")
        self.repo.declare("1.0", self.intro)
        self.seal = self.repo.commit("seal 1.0")

    def run_main(self, *arguments: str) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = CHECKER_MODULE.main(["--root", str(self.root), *arguments])
        return code, out.getvalue(), err.getvalue()

    def bump(self, version: str) -> str:
        """Perform the two-commit bump dance and return the sealing commit."""
        self.repo.declare(version, self.repo.git("rev-parse", "HEAD"))
        first = self.repo.commit(f"raise to {version}")
        self.repo.declare(version, first)
        return self.repo.commit(f"seal {version}")

    # Positive path -------------------------------------------------------

    def test_a_sealed_introduction_passes(self) -> None:
        code, out, err = self.run_main("--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["substrate_version"], "1.0")
        self.assertEqual(report["substrate_commit"], self.intro)
        self.assertIsNone(report["previous_version"], "the base had no version")
        self.assertTrue(report["declaration_repointed"])

    def test_a_non_substrate_change_needs_no_bump(self) -> None:
        self.repo.write("README.md", "# fixture, edited\n")
        self.repo.commit("outside the substrate")
        code, _, err = self.run_main()
        self.assertEqual(code, 0, err)

    def test_the_repository_itself_is_checked_by_the_final_gate(self) -> None:
        # In this checkout the result depends on whether the seal commit exists
        # yet; the test only asserts the checker reads the real declaration and
        # fails closed rather than erroring out.
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = CHECKER_MODULE.main(["--root", str(REPO_ROOT), "--json"])
        self.assertIn(code, (0, 1), err.getvalue())
        if code == 0:
            report = json.loads(out.getvalue())
            self.assertRegex(report["substrate_version"], r"^\d+\.\d+$")
            self.assertRegex(report["substrate_commit"], r"^[0-9a-f]{40}$")

    # Refusal 1: missing field --------------------------------------------

    def test_missing_version_field_fails(self) -> None:
        self.repo.declare("1.0", self.intro, drop=("substrate_version",))
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("missing field(s): substrate_version", err)

    def test_missing_commit_field_fails(self) -> None:
        self.repo.declare("1.0", self.intro, drop=("substrate_commit",))
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("missing field(s): substrate_commit", err)

    # Refusal 2: malformed field ------------------------------------------

    def test_malformed_version_fails(self) -> None:
        for bad in ("1", "v1.0", "01.0", "1.0.0", "1.", 1.0, True, ""):
            with self.subTest(version=bad):
                self.repo.declare(bad, self.intro)
                code, _, err = self.run_main()
                self.assertEqual(code, 1)
                self.assertIn("substrate_version must be MAJOR.MINOR", err)

    def test_malformed_commit_fails(self) -> None:
        for bad in (self.intro[:12], self.intro.upper(), "g" + self.intro[1:], 7, ""):
            with self.subTest(commit=bad):
                self.repo.declare("1.0", bad)
                code, _, err = self.run_main()
                self.assertEqual(code, 1)
                self.assertIn("substrate_commit must be 40 lowercase hex", err)

    # Refusal 3: unresolvable commit --------------------------------------

    def test_unresolvable_commit_fails(self) -> None:
        self.repo.declare("1.0", NO_SUCH_COMMIT)
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("does not resolve to a commit", err)

    def test_a_commit_outside_this_history_fails(self) -> None:
        self.repo.git("checkout", "-q", "-b", "elsewhere", self.intro)
        self.repo.write("README.md", "# elsewhere\n")
        foreign = self.repo.commit("foreign line")
        self.repo.git("checkout", "-q", "main")
        self.repo.declare("1.0", foreign)
        self.repo.commit("point at a commit outside main")
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("is not an ancestor of HEAD", err)

    # Refusal 4: substrate drift without a version bump -------------------

    def test_committed_substrate_change_without_bump_fails(self) -> None:
        self.repo.write(RULES, "# rules v1\n")
        self.repo.commit("edit the substrate, keep 1.0")
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("without a version bump", err)
        self.assertIn(RULES, err)

    def test_uncommitted_substrate_change_without_bump_fails(self) -> None:
        self.repo.write(RULES, "# rules, edited but not committed\n")
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("without a version bump", err)

    def test_untracked_substrate_file_without_bump_fails(self) -> None:
        self.repo.write(".agents/skills/new/SKILL.md", "# new skill\n")
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn(".agents/skills/new/SKILL.md", err)

    def test_changing_the_declaration_beyond_the_seal_fails(self) -> None:
        document = json.loads((self.root / DECLARATION).read_text(encoding="utf-8"))
        document["project"]["name"] = "Renamed"
        self.repo.write(DECLARATION, json.dumps(document))
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("beyond substrate_commit", err)

    # Seal semantics ------------------------------------------------------

    def test_a_seal_pointing_at_an_older_version_fails(self) -> None:
        # The intro commit itself: its declaration names the base, where no
        # version existed. A base pointer is not a seal.
        self.repo.git("checkout", "-q", "--detach", self.intro)
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("is None but the tree declares '1.0'", err)
        self.assertIn("record that commit as substrate_commit", err)

    def test_the_first_bump_commit_fails_until_sealed(self) -> None:
        self.repo.write(RULES, "# rules v1\n")
        self.repo.declare("1.1", self.intro)
        first = self.repo.commit("raise to 1.1 without sealing")
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("is '1.0' but the tree declares '1.1'", err)
        self.repo.declare("1.1", first)
        self.repo.commit("seal 1.1")
        code, out, err = self.run_main("--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["substrate_version"], "1.1")
        self.assertEqual(report["substrate_commit"], first)
        self.assertEqual(report["previous_version"], "1.0")

    def test_successive_bumps_pass_and_record_the_previous_version(self) -> None:
        self.repo.write(RULES, "# rules v1\n")
        self.bump("1.1")
        self.repo.write(RULES, "# rules v2\n")
        self.bump("2.0")
        code, out, err = self.run_main("--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["previous_version"], "1.1")

    def test_a_version_that_does_not_increase_fails(self) -> None:
        for lower in ("1.0", "0.9"):
            with self.subTest(version=lower):
                self.repo.git("checkout", "-q", "-B", f"try-{lower.replace('.', '-')}", self.seal)
                self.repo.write(RULES, f"# rules for {lower}\n")
                self.bump(lower)
                code, _, err = self.run_main()
                self.assertEqual(code, 1)
                self.assertIn(f"substrate_version {lower} does not increase over 1.0", err)

    # Inputs and surfaces --------------------------------------------------

    def test_missing_manifest_is_an_input_error(self) -> None:
        (self.root / MANIFEST).unlink()
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("missing declaration", err)

    def test_missing_declaration_is_an_input_error(self) -> None:
        (self.root / DECLARATION).unlink()
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("missing declaration", err)

    def test_outside_a_git_repository_is_an_input_error(self) -> None:
        shutil.rmtree(self.root / ".git")
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("not inside a git work tree", err)

    def test_no_skip_surface_exists(self) -> None:
        options = {
            option
            for action in CHECKER_MODULE.build_parser()._actions
            for option in action.option_strings
        }
        self.assertEqual(options, {"-h", "--help", "--root", "--json"})
        source = CHECKER.read_text(encoding="utf-8")
        self.assertNotIn("SKIP", source)


if __name__ == "__main__":
    unittest.main()
