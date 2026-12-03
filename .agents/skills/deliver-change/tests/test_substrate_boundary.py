#!/usr/bin/env python3
"""Exercise the substrate boundary checker."""

from __future__ import annotations

import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
CHECKER = REPO / ".agents/skills/deliver-change/scripts/check_substrate_boundary.py"
L2_CHECKER = REPO / ".agents/skills/deliver-change/scripts/check_l2_policy.py"
DECLARATION = ".agents/substrate.manifest.json"
REPORT_KEYS = [
    "e_entries",
    "e_files",
    "l2_paths",
    "overlap",
    "root",
    "schema_version",
    "status",
]


def load_checker():
    spec = importlib.util.spec_from_file_location("_boundary_under_test", CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["_boundary_under_test"] = module
    spec.loader.exec_module(module)
    return module


CHECKER_MODULE = load_checker()


def declaration(entries: list[str], *, version: object = 1) -> str:
    return json.dumps({"schema_version": version, "e_paths": entries}, indent=2)


class SubstrateBoundaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="substrate-boundary-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        # The checker imports the slot list from the policy checker, so every
        # fixture needs a real copy of it. Copying keeps the fixture honest:
        # no test hardcodes the slot list a second time.
        target = self.root / ".agents/skills/deliver-change/scripts/check_l2_policy.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(L2_CHECKER, target)

    def write(self, relative: str, text: str) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def publish(self, entries: list[str], **kwargs: object) -> None:
        self.write(DECLARATION, declaration(entries, **kwargs))

    def run_main(self, *arguments: str) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = CHECKER_MODULE.main(["--root", str(self.root), *arguments])
        return code, out.getvalue(), err.getvalue()

    def test_repository_itself_is_disjoint_after_the_split(self) -> None:
        report = CHECKER_MODULE.scan(REPO)
        self.assertEqual(report["status"], "disjoint")
        self.assertEqual(report["overlap"], [])
        self.assertNotIn("AGENTS.md", report["e_entries"])
        self.assertGreater(report["e_files"], 0)

    def test_declaring_an_l2_slot_immediately_reports_overlap(self) -> None:
        self.write("AGENTS.md", "VALUE = 1\n")
        self.publish(["AGENTS.md"])
        code, out, _ = self.run_main("--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "overlap")
        self.assertEqual(payload["overlap"], ["AGENTS.md"])

    def test_disjoint_fixture_stays_clean(self) -> None:
        self.write("src/app/module.py", "VALUE = 1\n")
        self.write("support/tool.py", "VALUE = 2\n")
        self.publish(["src"])
        code, out, _ = self.run_main("--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "disjoint")
        self.assertEqual(payload["overlap"], [])
        self.assertEqual(payload["e_files"], 1)

    def test_overlap_reports_every_shared_path(self) -> None:
        self.write("AGENTS.md", "# fixture\n")
        self.write("doc/00_project_charter.md", "# fixture\n")
        self.publish(["AGENTS.md", "doc"])
        code, out, _ = self.run_main("--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "overlap")
        self.assertEqual(
            payload["overlap"], ["AGENTS.md", "doc/00_project_charter.md"]
        )

    def test_enforce_turns_overlap_into_a_failure(self) -> None:
        self.write("AGENTS.md", "# fixture\n")
        self.publish(["AGENTS.md"])
        code, _, err = self.run_main("--enforce")
        self.assertEqual(code, 1)
        self.assertIn("holds authority over an L2 policy slot", err)

    def test_enforce_passes_a_disjoint_tree(self) -> None:
        self.write("support/tool.py", "VALUE = 1\n")
        self.publish(["support"])
        code, _, _ = self.run_main("--enforce")
        self.assertEqual(code, 0)

    def test_missing_declaration_is_rejected(self) -> None:
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("missing declaration", err)

    def test_invalid_json_is_rejected(self) -> None:
        self.write(DECLARATION, "{")
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("not valid JSON", err)

    def test_unknown_keys_are_rejected(self) -> None:
        self.write(
            DECLARATION,
            json.dumps(
                {"schema_version": 1, "e_paths": ["src"], "exempt": ["AGENTS.md"]}
            ),
        )
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("unknown keys: exempt", err)

    def test_missing_keys_are_rejected(self) -> None:
        self.write(DECLARATION, json.dumps({"schema_version": 1}))
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("missing keys: e_paths", err)

    def test_schema_version_mismatch_is_rejected(self) -> None:
        self.write("support/tool.py", "VALUE = 1\n")
        self.publish(["support"], version=2)
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("schema_version must be 1", err)

    def test_boolean_schema_version_is_rejected(self) -> None:
        self.write("support/tool.py", "VALUE = 1\n")
        self.publish(["support"], version=True)
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("schema_version must be 1", err)

    def test_empty_path_set_is_rejected(self) -> None:
        self.publish([])
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("e_paths must be a non-empty array", err)

    def test_non_string_entry_is_rejected(self) -> None:
        self.write(DECLARATION, json.dumps({"schema_version": 1, "e_paths": [1]}))
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("e_paths[0] must be a non-empty string", err)

    def test_absolute_entry_is_rejected(self) -> None:
        self.publish(["/etc/passwd"])
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("must be relative", err)

    def test_parent_escape_is_rejected(self) -> None:
        self.publish(["../outside"])
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("must not escape the root", err)

    def test_missing_entry_is_rejected(self) -> None:
        self.publish(["support"])
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("does not exist", err)

    def test_missing_policy_checker_is_rejected(self) -> None:
        (self.root / ".agents/skills/deliver-change/scripts/check_l2_policy.py").unlink()
        self.write("support/tool.py", "VALUE = 1\n")
        self.publish(["support"])
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("cannot locate the policy checker", err)

    def test_directory_entry_skips_caches_and_reports_file_count(self) -> None:
        self.write("support/tool.py", "VALUE = 1\n")
        self.write("support/__pycache__/tool.cpython-313.pyc", "binary\n")
        self.write("support/.DS_Store", "binary\n")
        self.publish(["support"])
        code, out, _ = self.run_main("--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["e_files"], 1)
        self.assertEqual(payload["e_entries"], ["support"])

    def test_report_keys_are_stable(self) -> None:
        self.write("support/tool.py", "VALUE = 1\n")
        self.publish(["support"])
        _, out, _ = self.run_main("--json")
        self.assertEqual(sorted(json.loads(out)), REPORT_KEYS)

    def test_human_output_names_the_overlap(self) -> None:
        self.write("AGENTS.md", "# fixture\n")
        self.publish(["AGENTS.md"])
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("substrate boundary: overlap (1 file(s))", out)
        self.assertIn("  AGENTS.md", out)

    def test_human_output_reports_disjoint(self) -> None:
        self.write("support/tool.py", "VALUE = 1\n")
        self.publish(["support"])
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("substrate boundary: disjoint (1 substrate file(s))", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
