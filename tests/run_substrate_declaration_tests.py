#!/usr/bin/env python3
"""Tests for the substrate declaration and the parameterized boundary scan.

Issue #86 A1-A4. Every test drives the real checker as a subprocess against a
temporary repository, so the assertions observe exit codes and diagnostics
rather than re-implementing the scan.

The point of these tests is not that a package may be renamed. It is that the
rename cannot move the security oracle: the declaration names a source root and
a package, the boundary slots stay package-relative constants, and every other
way of touching the declaration fails closed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / ".agents/skills/deliver-change/scripts/check_autonomy_boundary.py"
DECLARATION = ".agents/substrate.json"
PROBE = ".agents/skills/demo/scripts/probe.py"
BOUNDARY_SOURCE = 'import subprocess\nGIT = "git"\nsubprocess.run([GIT, "status"])\n'

BASE_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": os.environ.get("HOME", "/tmp"),
    "LANG": "C.UTF-8",
}


def declaration(*, source_root: str = "src", package: str = "app") -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "project": {"name": "Declared Fixture"},
            "layout": {"source_root": source_root, "package": package},
        },
        indent=2,
    )


class DeclarationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "src").mkdir()
        (self.root / ".agents/skills/demo/scripts").mkdir(parents=True)
        self.write(PROBE, "import json\n")
        self.write(DECLARATION, declaration())

    def write(self, relative: str, text: str) -> None:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def run_check(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--root", str(self.root), "--json"],
            capture_output=True,
            text=True,
            env=BASE_ENV,
            check=False,
        )

    def report(self) -> dict:
        result = self.run_check()
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return json.loads(result.stdout)

    def assert_rejected(self, fragment: str) -> None:
        result = self.run_check()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(fragment, result.stderr)

    # A2: the declared package root decides which modules are boundary slots.
    def test_boundary_slots_follow_the_declared_package(self) -> None:
        self.write("src/app/control_plane/worktrees.py", BOUNDARY_SOURCE)
        self.write("src/app/engines/local_patch.py", BOUNDARY_SOURCE)
        report = self.report()
        self.assertEqual(report["status"], "clean", report["violations"])
        self.assertEqual(report["files_scanned"], 3)

    def test_the_same_source_outside_a_slot_is_still_a_violation(self) -> None:
        self.write("src/app/other.py", BOUNDARY_SOURCE)
        report = self.report()
        self.assertEqual(report["status"], "violated")
        self.assertEqual(
            sorted(item["rule"] for item in report["violations"]),
            ["runtime-process-call", "runtime-process-import"],
        )

    def test_an_undeclared_package_cannot_claim_a_slot(self) -> None:
        self.write("src/app/control_plane/worktrees.py", BOUNDARY_SOURCE)
        self.write(DECLARATION, declaration(package="other"))
        report = self.report()
        self.assertEqual(report["status"], "violated")
        self.assertEqual(report["files_scanned"], 2)
        self.assertEqual(
            sorted(item["rule"] for item in report["violations"]),
            ["runtime-process-call", "runtime-process-import"],
        )

    def test_a_nested_package_prefix_is_rejected(self) -> None:
        self.write(DECLARATION, declaration(package="app/control_plane"))
        self.assert_rejected("layout.package must be a single Python identifier")

    # A3: every malformed declaration fails closed instead of defaulting.
    def test_missing_declaration_fails_closed(self) -> None:
        (self.root / DECLARATION).unlink()
        self.assert_rejected("missing declaration")

    def test_invalid_json_fails_closed(self) -> None:
        self.write(DECLARATION, "{oops")
        self.assert_rejected("not valid JSON")

    def test_unknown_schema_version_fails_closed(self) -> None:
        document = json.loads(declaration())
        document["schema_version"] = 2
        self.write(DECLARATION, json.dumps(document))
        self.assert_rejected("schema_version must be 1")

    def test_boolean_schema_version_fails_closed(self) -> None:
        document = json.loads(declaration())
        document["schema_version"] = True
        self.write(DECLARATION, json.dumps(document))
        self.assert_rejected("schema_version must be 1")

    def test_missing_key_fails_closed(self) -> None:
        document = json.loads(declaration())
        del document["layout"]["package"]
        self.write(DECLARATION, json.dumps(document))
        self.assert_rejected("missing layout keys: package")

    def test_wrong_type_fails_closed(self) -> None:
        document = json.loads(declaration())
        document["layout"]["package"] = 7
        self.write(DECLARATION, json.dumps(document))
        self.assert_rejected("layout.package must be a string")

    def test_empty_project_name_fails_closed(self) -> None:
        document = json.loads(declaration())
        document["project"]["name"] = "   "
        self.write(DECLARATION, json.dumps(document))
        self.assert_rejected("project.name must be a non-empty string")

    def test_absolute_source_root_fails_closed(self) -> None:
        self.write(DECLARATION, declaration(source_root="/tmp"))
        self.assert_rejected("layout.source_root must be a repository-relative path")

    def test_parent_traversal_fails_closed(self) -> None:
        self.write(DECLARATION, declaration(source_root="../src"))
        self.assert_rejected("layout.source_root must be a repository-relative path")

    def test_missing_source_root_directory_fails_closed(self) -> None:
        self.write(DECLARATION, declaration(source_root="runtime"))
        self.assert_rejected("scan root is missing: runtime")

    # A4: no declaration field can exempt a file or widen the boundary.
    def test_an_exemption_field_is_rejected(self) -> None:
        document = json.loads(declaration())
        document["exempt_files"] = ["src/app/other.py"]
        self.write(DECLARATION, json.dumps(document))
        self.assert_rejected("unknown keys: exempt_files")

    def test_an_extra_project_field_is_rejected(self) -> None:
        document = json.loads(declaration())
        document["project"]["forbidden_modules"] = []
        self.write(DECLARATION, json.dumps(document))
        self.assert_rejected("unknown project keys: forbidden_modules")

    def test_an_extra_layout_field_is_rejected(self) -> None:
        document = json.loads(declaration())
        document["layout"]["boundary_modules"] = ["src/app/other.py"]
        self.write(DECLARATION, json.dumps(document))
        self.assert_rejected("unknown layout keys: boundary_modules")

    # A1: the repository's own scan is unchanged by the parameterization.
    def test_repository_report_shape_is_unchanged(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--root", str(REPO_ROOT), "--json"],
            capture_output=True,
            text=True,
            env=BASE_ENV,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "clean")
        self.assertEqual(report["files_scanned"], 32)
        self.assertEqual(
            sorted(report),
            ["files_scanned", "root", "schema_version", "status", "violations"],
        )


if __name__ == "__main__":
    unittest.main()
