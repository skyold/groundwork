#!/usr/bin/env python3
"""Verification-surface classification (ADR-016 rule 4)."""

from __future__ import annotations

import unittest

from groundwork.frontdesk import (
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
            ".agents/skills/deliver-change/scripts/intake_readiness.py",
            ".agents/verification-notes.md",
            "doc/07_other.md",
            "tests/test_app.py",
        ):
            with self.subTest(path=path):
                self.assertFalse(touches_verification_surface(path))

    def test_empty_path_fails_closed(self) -> None:
        self.assertTrue(touches_verification_surface(""))
        self.assertTrue(touches_verification_surface("./"))

    def test_changes_are_sorted_and_deduplicated(self) -> None:
        changed = verification_surface_changes(
            ["src/a.py", "AGENTS.md", ".agents/policy/x", "AGENTS.md"]
        )
        self.assertEqual(changed, (".agents/policy/x", "AGENTS.md"))
        with self.assertRaises(TypeError):
            verification_surface_changes("AGENTS.md")


if __name__ == "__main__":
    unittest.main()
