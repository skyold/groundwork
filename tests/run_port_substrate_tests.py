#!/usr/bin/env python3
"""Tests for the substrate derivation generator (Issue #86 A5-A7).

The generator is the only place that bootstraps an L2 policy lock, so these
tests check the two things that make that safe: the derived repository verifies
out of the box, and the tool cannot produce a lock nobody confirmed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GENERATOR = REPO_ROOT / "scripts/port_substrate.py"
CHECK_REPO = ".agents/skills/deliver-change/scripts/check_repo.py"
L2_CHECKER = ".agents/skills/deliver-change/scripts/check_l2_policy.py"
LOCK = ".agents/policy/l2-policy.lock.json"
DECLARATION = ".agents/substrate.json"
FORBIDDEN = ("groundwork", "Groundwork", "groundwork.local")
ORACLE_TERMS = ("place_order", "withdraw", "kubectl")

BASE_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": os.environ.get("HOME", "/tmp"),
    "LANG": "C.UTF-8",
}


def git(target: Path, *arguments: str) -> None:
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "user.name=Fixture",
            *arguments,
        ],
        cwd=target,
        capture_output=True,
        text=True,
        env=BASE_ENV,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"git {arguments} failed: {result.stderr}")


def derive(target: Path, *, name: str = "Acme Research", package: str = "acme",
           confirmed_by: str | None = "skyold",
           dry_run: bool = False) -> subprocess.CompletedProcess[str]:
    command = [
        sys.executable,
        "-B",
        str(GENERATOR),
        "--target",
        str(target),
        "--name",
        name,
        "--package",
        package,
    ]
    if confirmed_by is not None:
        command += ["--confirmed-by", confirmed_by]
    if dry_run:
        command.append("--dry-run")
    return subprocess.run(
        command, capture_output=True, text=True, env=BASE_ENV, check=False
    )


class DerivationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.target = cls.root / "derived"
        result = derive(cls.target)
        if result.returncode != 0:
            raise AssertionError(result.stdout + result.stderr)
        cls.report = json.loads(result.stdout)
        git(cls.target, "init", "-q", ".")
        git(cls.target, "add", "-A")
        git(cls.target, "commit", "-qm", "derived")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def read(self, relative: str) -> str:
        return (self.target / relative).read_text(encoding="utf-8")

    # A5: the derived repository verifies with its own copied tooling.
    def test_check_repo_passes_in_the_derived_repository(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", str(self.target / CHECK_REPO)],
            cwd=self.target,
            capture_output=True,
            text=True,
            env=BASE_ENV,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Repository validation passed", result.stdout)

    def test_check_l2_policy_passes_in_the_derived_repository(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", str(self.target / L2_CHECKER), "--json"],
            cwd=self.target,
            capture_output=True,
            text=True,
            env=BASE_ENV,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "verify")
        self.assertEqual(report["overall"], "passed")
        self.assertEqual(report["lock_digest"], report["l2_policy_digest"])

    def test_the_derived_digest_is_not_the_source_digest(self) -> None:
        source = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / L2_CHECKER), "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            env=BASE_ENV,
            check=False,
        )
        self.assertEqual(source.returncode, 0, source.stderr)
        self.assertNotEqual(
            json.loads(source.stdout)["l2_policy_digest"],
            self.report["l2_bundle_digest"],
        )

    def test_the_lock_names_the_confirmer_and_the_date(self) -> None:
        lock = json.loads(self.read(LOCK))
        self.assertEqual(lock["confirmed_by"], "skyold")
        self.assertEqual(lock["schema_version"], 2)
        self.assertEqual(lock["bundle_digest"], self.report["l2_bundle_digest"])

    def test_derivation_is_deterministic(self) -> None:
        second = self.root / "again"
        result = derive(second, name="Acme Research", package="acme")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout)["l2_bundle_digest"],
            self.report["l2_bundle_digest"],
        )

    # A7: no source-project identifier survives, and the safety oracle does.
    def test_no_source_project_identifier_remains(self) -> None:
        offenders = []
        for path in sorted(self.target.rglob("*")):
            if not path.is_file() or ".git" in path.parts:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for term in FORBIDDEN:
                if term in text:
                    offenders.append(f"{path.relative_to(self.target)}: {term}")
        self.assertEqual(offenders, [])

    def test_the_declaration_describes_the_new_project(self) -> None:
        document = json.loads(self.read(DECLARATION))
        self.assertEqual(document["project"]["name"], "Acme Research")
        self.assertEqual(document["layout"]["package"], "acme")

    def test_the_safety_oracle_is_copied_verbatim(self) -> None:
        text = self.read(".agents/skills/deliver-change/scripts/check_autonomy_boundary.py")
        for term in ORACLE_TERMS:
            self.assertIn(term, text)

    def test_policy_slots_are_draft_skeletons(self) -> None:
        for slot in (
            "AGENTS.md",
            "doc/00_project_charter.md",
            "doc/01_personal_operating_model.md",
            "doc/03_risk_execution_ledger_and_operations.md",
            "doc/05_delivery_roadmap_and_gates.md",
            "doc/06_decision_register.md",
        ):
            text = self.read(slot)
            self.assertIn("DRAFT", text, slot)
            self.assertIn("派生骨架", text, slot)

    def test_the_runtime_package_is_an_empty_skeleton(self) -> None:
        package = self.target / "src/acme"
        self.assertTrue((package / "__init__.py").is_file())
        self.assertEqual(
            sorted(item.name for item in package.iterdir()), ["__init__.py"]
        )


class RefusalTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.target = Path(self._tmp.name) / "derived"

    def assert_no_lock(self) -> None:
        self.assertFalse((self.target / LOCK).exists())

    # A6: a lock nobody confirmed must be impossible to produce.
    def test_missing_confirmer_is_refused(self) -> None:
        result = derive(self.target, confirmed_by=None)
        self.assertNotEqual(result.returncode, 0)
        self.assert_no_lock()

    def test_blank_confirmer_is_refused(self) -> None:
        result = derive(self.target, confirmed_by="   ")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("--confirmed-by must name a human", result.stderr)
        self.assert_no_lock()

    def test_invalid_package_is_refused(self) -> None:
        for package in ("acme-core", "src/acme", "1acme", ""):
            with self.subTest(package=package):
                result = derive(self.target, package=package)
                self.assertNotEqual(result.returncode, 0)
                self.assert_no_lock()

    def test_non_empty_target_is_refused(self) -> None:
        self.target.mkdir(parents=True)
        (self.target / "keep.txt").write_text("x\n", encoding="utf-8")
        result = derive(self.target)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("target is not empty", result.stderr)
        self.assert_no_lock()

    def test_dry_run_writes_nothing(self) -> None:
        result = derive(self.target, dry_run=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.target.exists())
        self.assertTrue(json.loads(result.stdout)["dry_run"])


# --- Pinned derivation (Issue #120 C1) --------------------------------------

FIXTURE_TREES = (".agents", ".github", ".codex", ".claude", "doc", "scripts", "src", "tests")
FIXTURE_FILES = ("AGENTS.md", "CLAUDE.md", "README.md")
VERIFY_REPO = ".agents/skills/deliver-change/scripts/verify_repo.py"


def _ignore_caches(_directory: str, names: list[str]) -> set[str]:
    return {name for name in names if name in ("__pycache__", ".ruff_cache", ".pytest_cache")}


class PinnedFixture:
    """A throwaway git repository holding the current working tree as one commit.

    The pinned mode reads refs, not the working tree, so the tests need a
    repository whose HEAD already contains the files under test (including
    uncommitted edits in this checkout). Building it from the working tree
    keeps the tests honest about what they derive from.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True)
        for tree in FIXTURE_TREES:
            source = REPO_ROOT / tree
            if source.is_dir():
                shutil.copytree(source, root / tree, ignore=_ignore_caches)
        for name in FIXTURE_FILES:
            shutil.copyfile(REPO_ROOT / name, root / name)
        git(root, "init", "-q", "-b", "main", ".")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "fixture substrate")
        git(root, "tag", "v-fixture")
        self.fixture_commit = self.rev_parse("v-fixture")
        declaration = json.loads((root / DECLARATION).read_text(encoding="utf-8"))
        self.version = declaration["substrate_version"]
        # Negative refs, each on its own branch off the fixture commit.
        self.branch("no-declaration", lambda: git(root, "rm", "-q", DECLARATION))
        declaration_without_version = {
            key: value
            for key, value in declaration.items()
            if key not in ("substrate_version", "substrate_commit")
        }
        self.branch(
            "no-version",
            lambda: (root / DECLARATION).write_text(
                json.dumps(declaration_without_version, indent=2) + "\n", encoding="utf-8"
            ),
        )
        leak = root / ".agents/evals/fixture-leak.bin"
        self.branch(
            "leak",
            lambda: leak.write_bytes(b"\xff\xfe not utf-8 groundwork\n"),
        )
        git(root, "checkout", "-q", "main")

    def rev_parse(self, ref: str) -> str:
        result = subprocess.run(
            ["git", "rev-parse", f"{ref}^{{commit}}"],
            cwd=self.root, capture_output=True, text=True, env=BASE_ENV, check=True,
        )
        return result.stdout.strip()

    def branch(self, name: str, mutate) -> None:
        git(self.root, "checkout", "-q", "-b", name, "v-fixture")
        mutate()
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", name)
        git(self.root, "checkout", "-q", "main")

    def derive(self, target: Path, *extra: str, name: str = "Acme Research",
               package: str = "acme") -> subprocess.CompletedProcess[str]:
        command = [
            sys.executable, "-B", str(self.root / "scripts/port_substrate.py"),
            "--target", str(target), "--name", name, "--package", package,
            "--confirmed-by", "skyold", *extra,
        ]
        return subprocess.run(command, capture_output=True, text=True, env=BASE_ENV, check=False)


def forbidden_offenders(target: Path) -> list[str]:
    offenders = []
    for path in sorted(target.rglob("*")):
        if not path.is_file() or ".git" in path.parts:
            continue
        data = path.read_bytes()
        for term in FORBIDDEN:
            if term.encode("utf-8") in data:
                offenders.append(f"{path.relative_to(target)}: {term}")
    return offenders


class PinnedDerivationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.fixture = PinnedFixture(cls.root / "substrate")
        cls.target = cls.root / "derived"
        result = cls.fixture.derive(cls.target, "--substrate", "v-fixture")
        if result.returncode != 0:
            raise AssertionError(result.stdout + result.stderr)
        cls.report = json.loads(result.stdout)
        cls.stderr = result.stderr
        git(cls.target, "init", "-q", ".")
        git(cls.target, "add", "-A")
        git(cls.target, "commit", "-qm", "derived")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_the_report_names_the_pinned_source(self) -> None:
        substrate = self.report["substrate"]
        self.assertEqual(substrate["mode"], "pinned")
        self.assertEqual(substrate["ref"], "v-fixture")
        self.assertEqual(substrate["commit"], self.fixture.fixture_commit)
        self.assertEqual(substrate["version"], self.fixture.version)
        self.assertNotIn("非固定版本", self.stderr)

    def test_the_declaration_records_version_and_commit(self) -> None:
        document = json.loads((self.target / DECLARATION).read_text(encoding="utf-8"))
        self.assertEqual(document["project"]["name"], "Acme Research")
        self.assertEqual(document["layout"]["package"], "acme")
        self.assertEqual(document["substrate_version"], self.fixture.version)
        self.assertEqual(document["substrate_commit"], self.fixture.fixture_commit)

    def test_no_source_project_identifier_remains(self) -> None:
        self.assertEqual(forbidden_offenders(self.target), [])

    def test_the_derived_repository_passes_its_own_r0_gate(self) -> None:
        receipt = self.root / "receipt-r0.json"
        result = subprocess.run(
            [
                sys.executable, "-B", str(self.target / VERIFY_REPO),
                "--risk", "R0", "--target", "HEAD", "--output", str(receipt),
            ],
            cwd=self.target, capture_output=True, text=True, env=BASE_ENV, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        document = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(document["overall_status"], "passed")
        self.assertTrue(document["final_gate_eligible"])

    def test_the_working_tree_is_not_read(self) -> None:
        rules = self.fixture.root / ".agents/substrate-rules.md"
        marker = "WORKTREE-ONLY-MARKER-" + self.fixture.fixture_commit[:8]
        original = rules.read_text(encoding="utf-8")
        rules.write_text(original + f"\n{marker}\n", encoding="utf-8")
        try:
            target = self.root / "derived-again"
            result = self.fixture.derive(target, "--substrate", "v-fixture")
            self.assertEqual(result.returncode, 0, result.stderr)
            derived = (target / ".agents/substrate-rules.md").read_text(encoding="utf-8")
            self.assertNotIn(marker, derived)
            self.assertEqual(
                json.loads(result.stdout)["l2_bundle_digest"], self.report["l2_bundle_digest"]
            )
        finally:
            rules.write_text(original, encoding="utf-8")

    def test_working_tree_mode_still_works_and_warns(self) -> None:
        target = self.root / "derived-worktree"
        result = self.fixture.derive(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("非固定版本派生", result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["substrate"]["mode"], "working-tree")
        document = json.loads((target / DECLARATION).read_text(encoding="utf-8"))
        self.assertNotIn("substrate_version", document)
        self.assertNotIn("substrate_commit", document)
        self.assertEqual(forbidden_offenders(target), [])


class PinnedRefusalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.fixture = PinnedFixture(cls.root / "substrate")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def setUp(self) -> None:
        self.target = self.root / f"derived-{self._testMethodName}"

    def assert_refused(self, result: subprocess.CompletedProcess[str], message: str) -> None:
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(message, result.stderr)
        self.assertFalse((self.target / LOCK).exists())

    def test_unknown_ref_is_refused(self) -> None:
        result = self.fixture.derive(self.target, "--substrate", "no-such-ref")
        self.assert_refused(result, "substrate ref not found")
        self.assertFalse(self.target.exists())

    def test_ref_without_declaration_is_refused(self) -> None:
        result = self.fixture.derive(self.target, "--substrate", "no-declaration")
        self.assert_refused(result, "has no .agents/substrate.json")
        self.assertFalse(self.target.exists())

    def test_ref_without_version_is_refused(self) -> None:
        result = self.fixture.derive(self.target, "--substrate", "no-version")
        self.assert_refused(result, "declares no usable substrate_version")
        self.assertFalse(self.target.exists())

    def test_surviving_source_identifier_fails_and_removes_the_tree(self) -> None:
        result = self.fixture.derive(self.target, "--substrate", "leak")
        self.assert_refused(result, "still contains source project identifiers")
        self.assertIn("fixture-leak.bin: groundwork", result.stderr)
        self.assertFalse(self.target.exists())

    def test_dry_run_reports_the_pinned_plan_without_writing(self) -> None:
        result = self.fixture.derive(self.target, "--substrate", "v-fixture", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["substrate"]["commit"], self.fixture.fixture_commit)
        self.assertFalse(self.target.exists())


if __name__ == "__main__":
    unittest.main()
