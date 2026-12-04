#!/usr/bin/env python3
"""Verification-surface classification (ADR-016 rule 4)."""

from __future__ import annotations

import unittest

from groundwork.frontdesk import (
    manifest_command_paths,
    touches_verification_surface,
    verification_surface_changes,
)


class SurfaceTests(unittest.TestCase):
    def test_surface_paths(self) -> None:
        for path in (
            ".agents/verification/manifest.json",
            ".agents/verification/new-check.json",
            ".agents/policy/l2-bundle.json",
            ".agents/skills/deliver-change/scripts/verify_repo.py",
            ".agents/skills/deliver-change/scripts/check_repo.py",
            ".agents/skills/deliver-change/scripts/intake_readiness.py",
            "AGENTS.md",
            "doc/06_decision_register.md",
            "./AGENTS.md",
        ):
            with self.subTest(path=path):
                self.assertTrue(touches_verification_surface(path))

    def test_case_and_normalisation_variants(self) -> None:
        for path in (
            ".Agents/Verification/manifest.json",
            ".AGENTS/POLICY/x",
            "agents.md",
            ".agents/skills/deliver-change/scripts/VERIFY_REPO.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(touches_verification_surface(path))

    def test_ancestor_replacement_counts(self) -> None:
        for path in (".agents", ".agents/skills", ".agents/skills/deliver-change/scripts", "doc"):
            with self.subTest(path=path):
                self.assertTrue(touches_verification_surface(path))

    def test_ordinary_paths(self) -> None:
        for path in (
            "src/app.py",
            "README.md",
            ".agents/skills/deliver-change/SKILL.md",
            ".agents/verification-notes.md",
            "doc/07_other.md",
            "tests/test_app.py",
        ):
            with self.subTest(path=path):
                self.assertFalse(touches_verification_surface(path))

    def test_empty_path_fails_closed(self) -> None:
        self.assertTrue(touches_verification_surface(""))
        self.assertTrue(touches_verification_surface("./"))

    def test_quoted_git_paths_fail_closed(self) -> None:
        self.assertTrue(
            touches_verification_surface('".agents/verification/\\346\\265\\213.json"')
        )
        self.assertTrue(touches_verification_surface('"src/\\346.py"'))

    def test_manifest_paths_extend_the_surface(self) -> None:
        manifest = {
            "schema_version": 2,
            "checks": [
                {"id": "a", "command": ["python3", "-B", "tests/run_app_tests.py"]},
                {"id": "b", "command": ["python3", "tools/lint.py", "--root", "."]},
                {"id": "c", "command": ["python3", "-m", "unittest"]},
            ],
        }
        paths = manifest_command_paths(manifest)
        self.assertEqual(
            paths, ("tests/run_app_tests.py", "tools/lint.py", "unittest", "unittest.py")
        )
        self.assertFalse(touches_verification_surface("tests/run_app_tests.py"))
        changed = verification_surface_changes(
            ["tests/run_app_tests.py", "tests/test_app.py", "Tools/Lint.py"], extra=paths
        )
        self.assertEqual(changed, ("Tools/Lint.py", "tests/run_app_tests.py"))

    def test_manifest_programs_directories_and_modules(self) -> None:
        manifest = {
            "checks": [
                {"command": ["tests/run.sh"]},
                {"command": ["./check.py", "--strict"]},
                {"command": ["python3", "-m", "pytest", "tests/unit"]},
                {"command": ["python3", "-m", "unittest", "discover", "-s", "suite"]},
                {"command": ["python3", "-m", "pkg.checks"]},
            ]
        }
        extra = manifest_command_paths(manifest)
        for path in (
            "tests/run.sh",
            "check.py",
            "tests/unit/conftest.py",
            "suite/test_x.py",
            "pkg/checks.py",
            "pkg/checks/__init__.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(touches_verification_surface(path, extra=extra))
        self.assertFalse(touches_verification_surface("src/app.py", extra=extra))

    def test_unreadable_manifest_raises(self) -> None:
        for manifest in (
            {},
            {"checks": "x"},
            {"checks": [{"command": "python3 x.py"}]},
            {"checks": [{"command": []}]},
        ):
            with self.subTest(manifest=manifest):
                with self.assertRaises(ValueError):
                    manifest_command_paths(manifest)

    def test_changes_are_sorted_and_deduplicated(self) -> None:
        changed = verification_surface_changes(
            ["src/a.py", "AGENTS.md", ".agents/policy/x", "AGENTS.md"]
        )
        self.assertEqual(changed, (".agents/policy/x", "AGENTS.md"))
        with self.assertRaises(TypeError):
            verification_surface_changes("AGENTS.md")


if __name__ == "__main__":
    unittest.main()
