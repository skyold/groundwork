#!/usr/bin/env python3
"""Unit tests for the local-first verification runner."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock


RUNNER_PATH = Path(__file__).resolve().parents[1] / "scripts/verify_repo.py"
SPEC = importlib.util.spec_from_file_location("verify_repo", RUNNER_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"cannot load {RUNNER_PATH}")
VERIFY = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = VERIFY
SPEC.loader.exec_module(VERIFY)

CHECK_REPO_PATH = Path(__file__).resolve().parents[1] / "scripts/check_repo.py"
CHECK_SPEC = importlib.util.spec_from_file_location("check_repo", CHECK_REPO_PATH)
if CHECK_SPEC is None or CHECK_SPEC.loader is None:
    raise RuntimeError(f"cannot load {CHECK_REPO_PATH}")
CHECK_REPO = importlib.util.module_from_spec(CHECK_SPEC)
sys.modules[CHECK_SPEC.name] = CHECK_REPO
CHECK_SPEC.loader.exec_module(CHECK_REPO)


def manifest(checks: list[dict[str, object]]) -> bytes:
    return json.dumps(
        {"schema_version": VERIFY.MANIFEST_SCHEMA_VERSION, "checks": checks}
    ).encode()


def check(
    check_id: str = "example-check",
    *,
    command: object | None = None,
    max_output_bytes: object = 65536,
    required_for: object | None = None,
) -> dict[str, object]:
    return {
        "id": check_id,
        "description": "Example verification check.",
        "command": [sys.executable, "-c", "print('ok')"]
        if command is None
        else command,
        "timeout_seconds": 10,
        "max_output_bytes": max_output_bytes,
        "required_for": ["R1", "R2", "R3"] if required_for is None else required_for,
    }


def receipt(
    *,
    checks: list[dict[str, object]] | None = None,
    overall_status: str = "passed",
    gate_error: str | None = None,
    final_gate_eligible: bool = True,
) -> dict[str, object]:
    receipt_checks = (
        [{"id": "example-check", "status": "passed", "returncode": 0}]
        if checks is None
        else checks
    )
    value: dict[str, object] = {
        "schema_version": VERIFY.RECEIPT_SCHEMA_VERSION,
        "run_id": "run",
        "runner": {},
        "started_at": "start",
        "finished_at": "finish",
        "risk": "R2",
        "target": {
            "commit": "a",
            "head_commit": "a",
            "tree": "b",
            "clean": True,
            "post_check": {"clean": True},
            "stable_during_run": True,
        },
        "development_mode": False,
        "final_gate_eligible": final_gate_eligible,
        "manifest": {},
        "environment": {},
        "gate_error": gate_error,
        "checks": receipt_checks,
        "summary": VERIFY.receipt_summary(receipt_checks),
        "overall_status": overall_status,
    }
    return VERIFY.add_receipt_digest(value)


class ManifestTests(unittest.TestCase):
    def test_valid_manifest_and_risk_selection(self) -> None:
        payload = manifest(
            [
                check("r0-check", required_for=["R0", "R1", "R2", "R3"]),
                check("r2-check", required_for=["R2", "R3"]),
            ]
        )
        checks, digest = VERIFY.parse_manifest(payload)

        self.assertEqual(len(digest), 64)
        self.assertEqual(
            [item.check_id for item in VERIFY.select_checks(checks, "R2")],
            ["r0-check", "r2-check"],
        )

    def test_duplicate_ids_are_rejected(self) -> None:
        with self.assertRaisesRegex(VERIFY.VerificationError, "duplicate"):
            VERIFY.parse_manifest(manifest([check(), check()]))

    def test_shell_string_is_rejected(self) -> None:
        with self.assertRaisesRegex(VERIFY.VerificationError, "argv"):
            VERIFY.parse_manifest(manifest([check(command="python3 -c 'print(1)'")]))

    def test_empty_risk_selection_is_rejected(self) -> None:
        checks, _ = VERIFY.parse_manifest(manifest([check(required_for=["R3"])]))
        with self.assertRaisesRegex(VERIFY.VerificationError, "no checks"):
            VERIFY.select_checks(checks, "R0")

    def test_non_cumulative_risk_selection_is_rejected(self) -> None:
        with self.assertRaisesRegex(VERIFY.VerificationError, "cumulative"):
            VERIFY.parse_manifest(manifest([check(required_for=["R1", "R2"])]))

    def test_output_limit_is_required_and_bounded(self) -> None:
        with self.assertRaisesRegex(VERIFY.VerificationError, "max_output_bytes"):
            VERIFY.parse_manifest(manifest([check(max_output_bytes=None)]))
        with self.assertRaisesRegex(VERIFY.VerificationError, "max_output_bytes"):
            VERIFY.parse_manifest(
                manifest(
                    [
                        check(
                            max_output_bytes=VERIFY.MAX_CONFIGURED_OUTPUT_BYTES + 1
                        )
                    ]
                )
            )

    def test_manifest_is_loaded_from_and_matches_the_target_commit(self) -> None:
        head = VERIFY.run_git(["rev-parse", "HEAD"])
        current_payload = VERIFY.DEFAULT_MANIFEST.read_bytes()
        with mock.patch.object(
            VERIFY,
            "target_blob",
            return_value=current_payload,
        ):
            payload = VERIFY.manifest_payload_for_target(
                VERIFY.DEFAULT_MANIFEST,
                head,
            )

        self.assertEqual(payload, current_payload)
        with self.assertRaisesRegex(VERIFY.VerificationError, "tracked"):
            VERIFY.target_blob(
                head,
                ".agents/verification/not-tracked-manifest.json",
            )
        with mock.patch.object(VERIFY, "target_blob", return_value=b"{}"):
            with self.assertRaisesRegex(VERIFY.VerificationError, "do not match"):
                VERIFY.manifest_payload_for_target(
                    VERIFY.DEFAULT_MANIFEST,
                    head,
                )


class GitReplaceRefTests(unittest.TestCase):
    def git(self, repo: Path, *arguments: str) -> str:
        completed = subprocess.run(
            ["git", "-C", str(repo), *arguments],
            check=True,
            capture_output=True,
            text=True,
        )
        return completed.stdout.strip()

    def test_replace_refs_cannot_rewrite_the_verified_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            self.git(repo, "init", "--quiet")
            manifest = repo / "manifest.json"
            manifest.write_bytes(b'{"original": true}\n')
            self.git(repo, "add", "manifest.json")
            self.git(
                repo,
                "-c", "user.name=verify-test",
                "-c", "user.email=verify-test@example.invalid",
                "-c", "commit.gpgsign=false",
                "commit", "--quiet", "-m", "original",
            )
            original = self.git(repo, "rev-parse", "HEAD^{commit}")
            original_tree = self.git(repo, "rev-parse", "HEAD^{tree}")
            manifest.write_bytes(b'{"replacement": true}\n')
            self.git(repo, "add", "manifest.json")
            self.git(
                repo,
                "-c", "user.name=verify-test",
                "-c", "user.email=verify-test@example.invalid",
                "-c", "commit.gpgsign=false",
                "commit", "--quiet", "-m", "replacement",
            )
            replacement = self.git(repo, "rev-parse", "HEAD^{commit}")
            self.git(repo, "reset", "--quiet", "--hard", original)
            self.git(repo, "replace", original, replacement)
            self.assertNotEqual(
                self.git(repo, "rev-parse", "HEAD^{tree}"), original_tree
            )
            with mock.patch.object(VERIFY, "ROOT", repo):
                self.assertEqual(
                    VERIFY.target_blob(original, "manifest.json"),
                    b'{"original": true}\n',
                )
                state = VERIFY.target_state(original)
        self.assertEqual(state["commit"], original)
        self.assertEqual(state["tree"], original_tree)
        self.assertTrue(state["clean"])


class YamlSyntaxTests(unittest.TestCase):
    def test_repository_github_yaml_uses_the_supported_subset(self) -> None:
        yaml_files = sorted((VERIFY.ROOT / ".github").rglob("*.yml"))
        yaml_files += sorted((VERIFY.ROOT / ".github").rglob("*.yaml"))

        self.assertTrue(yaml_files)
        for path in yaml_files:
            with self.subTest(path=path.relative_to(VERIFY.ROOT)):
                parsed = CHECK_REPO.parse_restricted_yaml(
                    path.read_text(encoding="utf-8")
                )
                self.assertIsInstance(parsed, dict)

    def test_non_github_yaml_is_outside_the_restricted_subset(self) -> None:
        relative = Path(".agents/review/dsh/composition.lock.yml")
        source = VERIFY.ROOT / relative
        self.assertTrue(source.is_file())
        self.assertIsNone(
            CHECK_REPO.restricted_yaml_error(
                relative, source.read_text(encoding="utf-8")
            )
        )
        self.assertIsNotNone(
            CHECK_REPO.restricted_yaml_error(
                Path(".github/ISSUE_TEMPLATE/bad.yml"), "root:\n   child: value\n"
            )
        )
        self.assertIsNone(
            CHECK_REPO.restricted_yaml_error(Path("README.md"), "root:\n   child: 1\n")
        )

    def test_unclosed_flow_collection_is_rejected(self) -> None:
        with self.assertRaisesRegex(
            CHECK_REPO.YamlSyntaxError,
            "flow collections",
        ):
            CHECK_REPO.parse_restricted_yaml(
                "blank_issues_enabled: false\ncontact_links: [\n"
            )

    def test_invalid_indentation_and_quotes_are_rejected(self) -> None:
        with self.assertRaisesRegex(CHECK_REPO.YamlSyntaxError, "indentation"):
            CHECK_REPO.parse_restricted_yaml("root:\n   child: value\n")
        with self.assertRaisesRegex(CHECK_REPO.YamlSyntaxError, "unterminated"):
            CHECK_REPO.parse_restricted_yaml('title: "broken\n')


class CheckExecutionTests(unittest.TestCase):
    def spec(
        self,
        source: str,
        *,
        timeout: float = 2,
        max_output_bytes: int = 1024,
    ) -> object:
        return VERIFY.CheckSpec(
            check_id="execution-check",
            description="Execution test.",
            command=(sys.executable, "-c", source),
            timeout_seconds=timeout,
            max_output_bytes=max_output_bytes,
            required_for=("R1",),
        )

    def test_pass_and_fail_are_distinct(self) -> None:
        passed = VERIFY.run_check(
            self.spec("print('pass')"),
            environment=VERIFY.safe_environment(),
        )
        failed = VERIFY.run_check(
            self.spec("raise SystemExit(7)"),
            environment=VERIFY.safe_environment(),
        )

        self.assertEqual(passed["status"], "passed")
        self.assertEqual(passed["returncode"], 0)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["returncode"], 7)

    def test_timeout_is_recorded(self) -> None:
        result = VERIFY.run_check(
            self.spec("import time; time.sleep(1)", timeout=0.05),
            environment=VERIFY.safe_environment(),
        )

        self.assertEqual(result["status"], "timed_out")
        self.assertIsNone(result["returncode"])

    def test_missing_executable_is_unavailable(self) -> None:
        unavailable = VERIFY.CheckSpec(
            check_id="missing-check",
            description="Missing executable.",
            command=("groundwork-command-that-does-not-exist",),
            timeout_seconds=1,
            max_output_bytes=1024,
            required_for=("R1",),
        )

        result = VERIFY.run_check(
            unavailable,
            environment=VERIFY.safe_environment(),
        )

        self.assertEqual(result["status"], "unavailable")
        self.assertIsNone(result["returncode"])

    def test_output_is_hashed_but_only_a_bounded_tail_is_retained(self) -> None:
        stdout = b"a" * 4096
        stderr = b"b" * 4096
        source = (
            "import os; "
            f"os.write(1, {stdout!r}); "
            f"os.write(2, {stderr!r})"
        )

        rendered = io.StringIO()
        with redirect_stderr(rendered):
            result = VERIFY.run_check(
                self.spec(source, max_output_bytes=32),
                environment=VERIFY.safe_environment(),
            )

        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["stdout"]["bytes"], len(stdout))
        self.assertEqual(
            result["stdout"]["sha256"],
            hashlib.sha256(stdout).hexdigest(),
        )
        self.assertEqual(result["stdout"]["captured_bytes"], 32)
        self.assertTrue(result["stdout"]["truncated"])
        self.assertTrue(result["stdout"]["complete"])
        self.assertEqual(result["stderr"]["bytes"], len(stderr))
        self.assertEqual(
            result["stderr"]["sha256"],
            hashlib.sha256(stderr).hexdigest(),
        )
        self.assertEqual(result["stderr"]["captured_bytes"], 32)
        self.assertTrue(result["stderr"]["truncated"])
        self.assertTrue(result["stderr"]["complete"])
        self.assertLess(len(rendered.getvalue().encode()), 512)

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_background_descendant_is_terminated_and_fails_check(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pid_path = Path(directory) / "child.pid"
            child_source = "import time; time.sleep(60)"
            source = (
                "import pathlib, subprocess, sys; "
                "child = subprocess.Popen("
                f"[sys.executable, '-c', {child_source!r}], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
                "stderr=subprocess.DEVNULL); "
                f"pathlib.Path({str(pid_path)!r}).write_text(str(child.pid))"
            )
            result = VERIFY.run_check(
                self.spec(source),
                environment=VERIFY.safe_environment(),
            )
            child_pid = int(pid_path.read_text(encoding="utf-8"))
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    try:
                        os.kill(child_pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.02)
                else:
                    self.fail("background descendant remained alive")
            finally:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        self.assertEqual(result["status"], "failed")
        self.assertIn("descendant", result["error"])


class TargetAndReceiptTests(unittest.TestCase):
    def test_dirty_target_requires_explicit_development_mode(self) -> None:
        allowed, reason = VERIFY.target_gate(
            requested_commit="a",
            head_commit="a",
            clean=False,
            allow_dirty=False,
        )
        development_allowed, _ = VERIFY.target_gate(
            requested_commit="a",
            head_commit="a",
            clean=False,
            allow_dirty=True,
        )

        self.assertFalse(allowed)
        self.assertIn("dirty", reason)
        self.assertTrue(development_allowed)

    def test_development_receipt_cannot_be_final_gate_eligible(self) -> None:
        value = receipt(final_gate_eligible=False)
        value.pop("receipt_digest")
        value["development_mode"] = True
        VERIFY.add_receipt_digest(value)

        VERIFY.validate_receipt_structure(value)
        value.pop("receipt_digest")
        value["final_gate_eligible"] = True
        VERIFY.add_receipt_digest(value)
        with self.assertRaisesRegex(
            VERIFY.VerificationError,
            "final_gate_eligible",
        ):
            VERIFY.validate_receipt_structure(value)

    def test_receipt_target_state_requires_a_consistent_gate_error(self) -> None:
        value = receipt(final_gate_eligible=False)
        value.pop("receipt_digest")
        value["target"]["stable_during_run"] = False
        VERIFY.add_receipt_digest(value)

        with self.assertRaisesRegex(VERIFY.VerificationError, "gate_error"):
            VERIFY.validate_receipt_structure(value)

    def test_non_head_target_is_rejected(self) -> None:
        allowed, reason = VERIFY.target_gate(
            requested_commit="a",
            head_commit="b",
            clean=True,
            allow_dirty=False,
        )

        self.assertFalse(allowed)
        self.assertIn("HEAD", reason)

    def test_target_drift_is_detected(self) -> None:
        before = {
            "commit": "a",
            "head_commit": "a",
            "tree": "tree-a",
            "branch": "branch-a",
            "clean": True,
            "dirty_entry_count": 0,
            "dirty_entries_sha256": "empty",
        }
        unchanged = dict(before)
        changed = dict(before, head_commit="b")

        self.assertTrue(VERIFY.target_unchanged(before, unchanged))
        self.assertFalse(VERIFY.target_unchanged(before, changed))

    def test_receipt_digest_detects_mutation(self) -> None:
        receipt = VERIFY.add_receipt_digest({"overall_status": "passed"})
        self.assertTrue(VERIFY.verify_receipt_digest(receipt))

        receipt["overall_status"] = "failed"
        self.assertFalse(VERIFY.verify_receipt_digest(receipt))

    def test_receipt_structure_is_enforced(self) -> None:
        value = receipt()
        VERIFY.validate_receipt_structure(value)

        value.pop("manifest")
        with self.assertRaisesRegex(VERIFY.VerificationError, "manifest"):
            VERIFY.validate_receipt_structure(value)

    def test_passed_receipt_requires_nonempty_checks(self) -> None:
        value = receipt(checks=[])

        with self.assertRaisesRegex(VERIFY.VerificationError, "require checks"):
            VERIFY.validate_receipt_structure(value)

    def test_receipt_check_ids_and_summary_are_consistent(self) -> None:
        duplicate_checks = [
            {"id": "same-check", "status": "passed", "returncode": 0},
            {"id": "same-check", "status": "passed", "returncode": 0},
        ]
        duplicate = receipt(checks=duplicate_checks)
        with self.assertRaisesRegex(VERIFY.VerificationError, "duplicated"):
            VERIFY.validate_receipt_structure(duplicate)

        inconsistent = receipt()
        inconsistent.pop("receipt_digest")
        inconsistent["summary"]["passed"] = 0
        VERIFY.add_receipt_digest(inconsistent)
        with self.assertRaisesRegex(VERIFY.VerificationError, "summary"):
            VERIFY.validate_receipt_structure(inconsistent)

    def test_failed_receipt_cannot_be_final_gate_eligible(self) -> None:
        value = receipt(
            checks=[{"id": "failed-check", "status": "failed", "returncode": 7}],
            overall_status="failed",
            final_gate_eligible=True,
        )

        with self.assertRaisesRegex(
            VERIFY.VerificationError,
            "final_gate_eligible",
        ):
            VERIFY.validate_receipt_structure(value)

    def test_safe_environment_drops_secret_values(self) -> None:
        environment = VERIFY.safe_environment(
            {
                "PATH": "/bin",
                "OPENAI_API_KEY": "not-forwarded",
                "GITHUB_TOKEN": "not-forwarded",
            }
        )

        self.assertIn("PATH", environment)
        self.assertNotIn("OPENAI_API_KEY", environment)
        self.assertNotIn("GITHUB_TOKEN", environment)

    def test_output_inside_repository_is_rejected(self) -> None:
        with self.assertRaisesRegex(VERIFY.VerificationError, "outside"):
            VERIFY.resolve_output(str(VERIFY.ROOT / "receipt.json"))

    def test_receipt_output_is_created_exclusively(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "receipt.json"
            VERIFY.write_receipt_exclusive(path, "first\n")

            with self.assertRaisesRegex(VERIFY.VerificationError, "already exists"):
                VERIFY.write_receipt_exclusive(path, "replacement\n")

            self.assertEqual(path.read_text(encoding="utf-8"), "first\n")


class ExternalCiBoundaryTests(unittest.TestCase):
    """Guard D-096: hosted CI is not a pipeline node.

    Reintroducing a workflow is a governance change, not a local convenience,
    so these tests fail closed instead of letting the decision drift.
    """

    def test_baseline_requires_no_hosted_workflow(self) -> None:
        workflows = [
            name
            for name in CHECK_REPO.REQUIRED_FILES
            if name.startswith(".github/workflows/")
        ]
        self.assertEqual(workflows, [])

    def test_repository_ships_no_executable_workflow(self) -> None:
        directory = CHECK_REPO.ROOT / ".github" / "workflows"
        if not directory.is_dir():
            return
        found = sorted(
            path.relative_to(CHECK_REPO.ROOT).as_posix()
            for path in directory.iterdir()
            if path.is_file() and path.suffix in {".yml", ".yaml"}
        )
        self.assertEqual(found, [], "外部 CI 已退出流程节点（D-096）")


class AdapterEntryTests(unittest.TestCase):
    """Agent-specific discovery entries must stay pointers to the canonical sources."""

    NAMES = {"deliver-change"}
    FRONTMATTER = "---\nname: deliver-change\ndescription: Do the thing.\n---\n"

    def build(self, root: Path, adapter: str | None, instruction: str | None) -> None:
        canonical = root / ".agents/skills/deliver-change/SKILL.md"
        canonical.parent.mkdir(parents=True)
        canonical.write_text(self.FRONTMATTER + "body\n", encoding="utf-8")
        if adapter is not None:
            entry = root / ".claude/skills/deliver-change/SKILL.md"
            entry.parent.mkdir(parents=True)
            entry.write_text(adapter, encoding="utf-8")
        if instruction is not None:
            (root / "CLAUDE.md").write_text(instruction, encoding="utf-8")

    def errors(self, adapter: str | None, instruction: str | None) -> list[str]:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self.build(root, adapter, instruction)
            return CHECK_REPO.adapter_entry_errors(root, self.NAMES)

    def test_pointer_entries_pass(self) -> None:
        adapter = self.FRONTMATTER + "Follow .agents/skills/deliver-change/SKILL.md\n"
        self.assertEqual(self.errors(adapter, "@AGENTS.md\n\nnote\n"), [])

    def test_drifted_description_is_rejected(self) -> None:
        adapter = (
            "---\nname: deliver-change\ndescription: Different.\n---\n"
            "Follow .agents/skills/deliver-change/SKILL.md\n"
        )
        errors = self.errors(adapter, "@AGENTS.md\n")
        self.assertTrue(any("differ" in error for error in errors), errors)

    def test_entry_without_pointer_is_rejected(self) -> None:
        errors = self.errors(self.FRONTMATTER + "A copied body.\n", "@AGENTS.md\n")
        self.assertTrue(any("must point to" in error for error in errors), errors)

    def test_instruction_entry_must_import_agents(self) -> None:
        adapter = self.FRONTMATTER + "Follow .agents/skills/deliver-change/SKILL.md\n"
        errors = self.errors(adapter, "Some rules copied here.\n")
        self.assertTrue(any("@AGENTS.md" in error for error in errors), errors)

    def test_missing_entry_is_reported_by_required_files(self) -> None:
        for relative in (
            "CLAUDE.md",
            ".claude/skills/deliver-change/SKILL.md",
            ".claude/skills/validate-change/SKILL.md",
        ):
            self.assertIn(relative, CHECK_REPO.REQUIRED_FILES)


if __name__ == "__main__":
    unittest.main()
