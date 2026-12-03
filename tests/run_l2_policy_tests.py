#!/usr/bin/env python3
"""Dependency-free tests for the deterministic L2 policy bundle and lock check.

Every test drives the real script as a subprocess against a temporary checkout,
so the tests observe exit codes and output instead of re-implementing the
verification logic. The current repository is also verified as-is.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / ".agents/skills/deliver-change/scripts/check_l2_policy.py"
BUNDLE_REL = ".agents/policy/l2-policy.bundle.json"
LOCK_REL = ".agents/policy/l2-policy.lock.json"
DIGEST_DOMAIN = "l2-policy-bundle-v1"
L2_FILES = (
    "AGENTS.md", "doc/00_project_charter.md", "doc/01_personal_operating_model.md",
    "doc/03_risk_execution_ledger_and_operations.md",
    "doc/05_delivery_roadmap_and_gates.md", "doc/06_decision_register.md",
)

ADMISSIBLE_VERIFY_MODES = ("verify", "pending-consumed")

BASE_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": os.environ.get("HOME", "/tmp"),
    "LANG": "C.UTF-8",
}


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def canonical_digest(entries: list[tuple[str, str]]) -> str:
    digest = hashlib.sha256()
    digest.update((DIGEST_DOMAIN + "\n").encode("utf-8"))
    for path, file_digest in sorted(entries):
        digest.update(f"{path}\n{file_digest}\n".encode("utf-8"))
    return digest.hexdigest()


def run(
    args: list[str],
    root: Path | None = None,
    stdin_text: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    executable = SCRIPT
    if root is not None:
        # The CLI has no root override: run a copy in the fixture checkout.
        executable = root / SCRIPT.relative_to(REPO_ROOT)
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    command = [sys.executable, "-B", str(executable)]
    command.extend(args)
    environment = dict(BASE_ENV)
    if env:
        environment.update(env)
    return subprocess.run(
        command,
        input=stdin_text,
        text=True,
        capture_output=True,
        env=environment,
        timeout=120,
    )


# --- temporary checkout helpers -------------------------------------------------


def write_text(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def file_entries(root: Path) -> list[dict[str, str]]:
    return [
        {"path": relative, "sha256": sha256_bytes((root / relative).read_bytes())}
        for relative in L2_FILES
    ]


def write_bundle(
    root: Path,
    files: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    document: dict[str, Any] = {
        "schema_version": 1,
        "algorithm": "sha256",
        "files": files if files is not None else file_entries(root),
    }
    if extra:
        document.update(extra)
    write_text(root, BUNDLE_REL, json.dumps(document, indent=2) + "\n")


def bundle_digest(root: Path) -> str:
    document = json.loads((root / BUNDLE_REL).read_text(encoding="utf-8"))
    return canonical_digest([(entry["path"], entry["sha256"]) for entry in document["files"]])


def write_lock(
    root: Path,
    digest: str | None = None,
    extra: dict[str, Any] | None = None,
    drop: tuple[str, ...] = (),
) -> None:
    document: dict[str, Any] = {
        "schema_version": 2,
        "algorithm": "sha256",
        "bundle_digest": digest if digest is not None else bundle_digest(root),
        "locked_at": "2026-11-09",
        "confirmed_by": "skyold",
        "reason": "temporary test fixture",
        "decision_refs": ["ADR-011", "D-100"],
        "issue": "#33",
    }
    for key in drop:
        document.pop(key, None)
    if extra:
        document.update(extra)
    write_text(root, LOCK_REL, json.dumps(document, indent=2) + "\n")


def make_checkout(test_case: unittest.TestCase) -> Path:
    temporary = tempfile.TemporaryDirectory()
    test_case.addCleanup(temporary.cleanup)
    root = Path(temporary.name)
    for relative in L2_FILES:
        write_text(root, relative, f"# {relative}\n")
    write_bundle(root)
    write_lock(root)
    return root


def admissible_content_digests(root: Path) -> set[str]:
    """Digests the repository may legitimately show: the sealed one and, during a
    pre-registered update, the next one."""
    lock = json.loads((root / LOCK_REL).read_text(encoding="utf-8"))
    admissible = {lock["bundle_digest"]}
    pending = lock.get("pending") or {}
    if pending.get("bundle_digest"):
        admissible.add(pending["bundle_digest"])
    return admissible


def consume_pending(root: Path, relative: str, new_text: str) -> tuple[str, str]:
    """Move a fixture checkout into the pending-consumed state: the lock names the
    next digest while the content and bundle have already moved to it."""
    sealed = bundle_digest(root)
    next_digest = intended_digest(root, relative, new_text)
    write_lock(root, digest=sealed, extra={"pending": pending_entry(root, next_digest)})
    write_text(root, relative, new_text)
    write_bundle(root)
    return sealed, next_digest


def write_changed_files(root: Path, contents: str) -> Path:
    path = root / "changed-files.txt"
    path.write_text(contents, encoding="utf-8")
    return path


# --- tests --------------------------------------------------------------------


class RepositoryStateTests(unittest.TestCase):
    def test_current_repository_verifies(self) -> None:
        result = run([])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("L2 policy bundle: OK", result.stdout)
        self.assertIn(bundle_digest(REPO_ROOT), result.stdout)

    def test_print_digest_matches_repository_content(self) -> None:
        result = run(["--print-digest"])
        self.assertEqual(result.returncode, 0, result.stderr)
        digest = bundle_digest(REPO_ROOT)
        self.assertEqual(result.stdout.strip(), digest)
        # The sealed digest and, while an approved update is in flight, the
        # registered next digest are both legitimate: the repository is not
        # required to be sealed at every commit it verifies.
        self.assertIn(digest, admissible_content_digests(REPO_ROOT))

    def test_json_verify_output_is_machine_readable(self) -> None:
        result = run(["--json"])
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["overall"], "passed")
        self.assertIn(payload["mode"], ADMISSIBLE_VERIFY_MODES)
        self.assertEqual(payload["l2_policy_digest"], bundle_digest(REPO_ROOT))
        self.assertIn(payload["l2_policy_digest"], admissible_content_digests(REPO_ROOT))

    def test_script_has_no_subprocess_or_network_surface(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        for forbidden in ("import subprocess", "subprocess.", "urllib", "http.client", "import requests", "import socket", "socket."):
            self.assertNotIn(forbidden, source, f"script must not use {forbidden}")


class RepositoryStateAdmissibilityTests(unittest.TestCase):
    """The live-repository assertions above must hold during a pending window too.

    They used to require a sealed repository, which no L2 content change can
    satisfy: verification of a three-stage update failed in exactly the stage
    that needs it most. This fixture pins the broader rule.
    """

    def test_consumed_pending_state_satisfies_the_live_assertions(self) -> None:
        root = make_checkout(self)
        sealed, next_digest = consume_pending(root, "doc/06_decision_register.md", "# doc/06 v2\n")
        payload = json.loads(run(["--json"], root=root).stdout)
        self.assertEqual(payload["overall"], "passed")
        self.assertEqual(payload["mode"], "pending-consumed")
        self.assertTrue(payload["consumed_pending"])
        self.assertEqual(payload["l2_policy_digest"], next_digest)
        # The narrow rule (content digest == lock bundle_digest) rejects this state,
        # so the assertion below is what keeps the regression fixed.
        self.assertNotEqual(next_digest, sealed)
        self.assertIn(payload["l2_policy_digest"], admissible_content_digests(root))
        self.assertIn(payload["mode"], ADMISSIBLE_VERIFY_MODES)

    def test_sealed_state_satisfies_the_live_assertions(self) -> None:
        root = make_checkout(self)
        payload = json.loads(run(["--json"], root=root).stdout)
        self.assertEqual(payload["mode"], "verify")
        self.assertEqual(admissible_content_digests(root), {payload["l2_policy_digest"]})


class PositiveTests(unittest.TestCase):
    def test_temporary_checkout_verifies(self) -> None:
        root = make_checkout(self)
        result = run([], root=root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(bundle_digest(root), result.stdout)

    def test_digest_is_independent_of_file_order(self) -> None:
        root = make_checkout(self)
        entries = file_entries(root)
        write_bundle(root, files=list(reversed(entries)))
        write_lock(root)
        first = run(["--print-digest"], root=root)
        second = run(["--print-digest"], root=root)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout, second.stdout)
        self.assertEqual(run([], root=root).returncode, 0)

    def test_changed_files_without_lock_or_l2_content_passes(self) -> None:
        root = make_checkout(self)
        listing = write_changed_files(root, "doc/09_local_verification_and_review_resilience.md\n")
        result = run(["--changed-files", str(listing)], root=root)
        self.assertEqual(result.returncode, 0, result.stderr)


class IntegrityFailureTests(unittest.TestCase):
    def test_tampered_l2_file_fails_with_digest_mismatch(self) -> None:
        root = make_checkout(self)
        write_text(root, "AGENTS.md", "# agent instructions (edited)\n")
        result = run([], root=root)
        self.assertEqual(result.returncode, 71, result.stdout)
        self.assertIn("digest mismatch", result.stderr)
        self.assertIn("AGENTS.md", result.stderr)

    def test_missing_l2_file_fails(self) -> None:
        root = make_checkout(self)
        (root / "AGENTS.md").unlink()
        result = run([], root=root)
        self.assertEqual(result.returncode, 71)
        self.assertIn("unreadable", result.stderr)

    def test_missing_lock_fails_closed(self) -> None:
        root = make_checkout(self)
        (root / LOCK_REL).unlink()
        result = run([], root=root)
        self.assertEqual(result.returncode, 71)
        self.assertIn("lock unreadable", result.stderr)

    def test_malformed_bundle_fails(self) -> None:
        root = make_checkout(self)
        write_text(root, BUNDLE_REL, "{not json\n")
        result = run([], root=root)
        self.assertEqual(result.returncode, 71)
        self.assertIn("not valid JSON", result.stderr)

    def test_stale_lock_digest_fails_without_fallback(self) -> None:
        root = make_checkout(self)
        write_lock(root, digest="0" * 64)
        result = run([], root=root)
        self.assertEqual(result.returncode, 71)
        self.assertIn("lock mismatch", result.stderr)

    def test_lock_without_confirmed_human_fails(self) -> None:
        root = make_checkout(self)
        write_lock(root, drop=("confirmed_by",))
        result = run([], root=root)
        self.assertEqual(result.returncode, 71)
        self.assertIn("confirmed_by", result.stderr)

    def test_lock_with_bad_schema_version_fails(self) -> None:
        root = make_checkout(self)
        write_lock(root, extra={"schema_version": 3})
        result = run([], root=root)
        self.assertEqual(result.returncode, 71)
        self.assertIn("schema_version", result.stderr)

    def test_bundle_scope_must_match_confirmed_set(self) -> None:
        for case in ("missing", "extra", "control"):
            root = make_checkout(self)
            entries = file_entries(root)
            if case == "missing":
                entries = entries[1:]
            elif case == "extra":
                write_text(root, "extra.md", "x\n")
                entries = entries + [{"path": "extra.md", "sha256": sha256_bytes(b"x\n")}]
            else:
                entries = entries + [{"path": "doc/bad\npath.md", "sha256": sha256_bytes(b"x")}]
            write_bundle(root, files=entries)
            write_lock(root)
            result = run([], root=root)
            self.assertEqual(result.returncode, 70, case)
            expected = "control characters" if case == "control" else "exactly the user-confirmed v1 policy files"
            self.assertIn(expected, result.stderr, case)

    def test_duplicate_bundle_entry_fails(self) -> None:
        root = make_checkout(self)
        entries = file_entries(root)
        write_bundle(root, files=entries + [entries[0]])
        write_lock(root)
        result = run([], root=root)
        self.assertEqual(result.returncode, 71)
        self.assertIn("more than once", result.stderr)

    def test_json_error_output_is_machine_readable(self) -> None:
        root = make_checkout(self)
        write_text(root, "AGENTS.md", "tampered\n")
        result = run(["--json"], root=root)
        self.assertEqual(result.returncode, 71)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["overall"], "failed")
        self.assertEqual(payload["exit_code"], 71)


class ConfigurationSurfaceTests(unittest.TestCase):
    def test_unknown_flag_is_rejected(self) -> None:
        root = make_checkout(self)
        for flag in (["--skip"], ["--root", str(root)]):
            result = run(flag, root=root)
            self.assertEqual(result.returncode, 70)
            self.assertIn("unknown arguments rejected", result.stderr)

    def test_forbidden_environment_override_is_rejected(self) -> None:
        root = make_checkout(self)
        result = run([], root=root, env={"L2_POLICY_SKIP": "1"})
        self.assertEqual(result.returncode, 70)
        self.assertIn("forbidden environment override", result.stderr)

    def test_arbitrary_l2_environment_key_is_rejected(self) -> None:
        root = make_checkout(self)
        result = run([], root=root, env={"L2_POLICY_FUTURE_BYPASS": "1"})
        self.assertEqual(result.returncode, 70)

    def test_print_digest_and_changed_files_are_exclusive(self) -> None:
        root = make_checkout(self)
        result = run(["--print-digest", "--changed-files", "-"], root=root, stdin_text="AGENTS.md\n")
        self.assertEqual(result.returncode, 70)

    def test_unknown_bundle_key_is_rejected(self) -> None:
        root = make_checkout(self)
        write_bundle(root, extra={"skip_verification": True})
        write_lock(root)
        result = run([], root=root)
        self.assertEqual(result.returncode, 70)
        self.assertIn("unknown keys", result.stderr)

    def test_unknown_lock_key_is_rejected(self) -> None:
        root = make_checkout(self)
        write_lock(root, extra={"allow_override": True})
        result = run([], root=root)
        self.assertEqual(result.returncode, 70)
        self.assertIn("unknown keys", result.stderr)


class PathSafetyTests(unittest.TestCase):
    def test_absolute_path_is_rejected(self) -> None:
        root = make_checkout(self)
        write_bundle(root, files=[{"path": "/etc/passwd", "sha256": sha256_bytes(b"x")}])
        write_lock(root)
        result = run([], root=root)
        self.assertEqual(result.returncode, 70)
        self.assertIn("relative POSIX path", result.stderr)

    def test_parent_traversal_is_rejected(self) -> None:
        root = make_checkout(self)
        write_bundle(root, files=[{"path": "../outside.md", "sha256": sha256_bytes(b"x")}])
        write_lock(root)
        result = run([], root=root)
        self.assertEqual(result.returncode, 70)
        self.assertIn("escapes the repository", result.stderr)

    def test_symlinked_l2_file_is_rejected(self) -> None:
        root = make_checkout(self)
        (root / "linked.md").symlink_to(root / "AGENTS.md")
        entries = file_entries(root) + [{"path": "linked.md", "sha256": sha256_bytes((root / "AGENTS.md").read_bytes())}]
        entries.sort(key=lambda entry: entry["path"])
        write_bundle(root, files=entries)
        write_lock(root)
        result = run([], root=root)
        self.assertEqual(result.returncode, 70)
        self.assertIn("symlink", result.stderr)

        nested = make_checkout(self)
        (nested / "doc").rename(nested / "real_doc")
        (nested / "doc").symlink_to(nested / "real_doc")
        result = run([], root=nested)
        self.assertEqual(result.returncode, 70)
        self.assertIn("symlink", result.stderr)


class SelfSignTests(unittest.TestCase):
    def test_l2_content_and_lock_in_one_change_is_rejected(self) -> None:
        root = make_checkout(self)
        listing = write_changed_files(root, "AGENTS.md\n" + LOCK_REL + "\n")
        result = run(["--changed-files", str(listing)], root=root)
        self.assertEqual(result.returncode, 72)
        self.assertIn("self-sign violation", result.stderr)
        self.assertIn("AGENTS.md", result.stderr)

    def test_lock_change_alone_is_allowed(self) -> None:
        root = make_checkout(self)
        listing = write_changed_files(root, LOCK_REL + "\n")
        result = run(["--changed-files", str(listing)], root=root)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_l2_content_change_alone_is_allowed(self) -> None:
        root = make_checkout(self)
        listing = write_changed_files(root, "AGENTS.md\n")
        result = run(["--changed-files", str(listing)], root=root)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_self_sign_accepts_standard_input(self) -> None:
        root = make_checkout(self)
        result = run(
            ["--changed-files", "-"],
            root=root,
            stdin_text="doc/00_project_charter.md\n" + LOCK_REL + "\n",
        )
        self.assertEqual(result.returncode, 72)
        self.assertIn("self-sign violation", result.stderr)

    def test_self_sign_normalizes_dot_slash_paths(self) -> None:
        root = make_checkout(self)
        listing = write_changed_files(root, "./AGENTS.md\n./" + LOCK_REL + "\n")
        result = run(["--changed-files", str(listing)], root=root)
        self.assertEqual(result.returncode, 72)

    def test_missing_changed_files_input_is_a_configuration_error(self) -> None:
        root = make_checkout(self)
        result = run(["--changed-files", "does-not-exist.txt"], root=root)
        self.assertEqual(result.returncode, 70)


def pending_entry(root: Path, digest: str) -> dict[str, str]:
    return {
        "bundle_digest": digest,
        "registered_at": "2026-11-17",
        "confirmed_by": "skyold",
        "reason": "sync L2 text after D-103",
        "decision_refs": ["https://github.com/skyold/groundwork/issues/36"],
        "issue": "#36",
    }


def intended_digest(root: Path, changed_relative: str, new_text: str) -> str:
    entries = []
    for relative in L2_FILES:
        payload = new_text if relative == changed_relative else (root / relative).read_text(encoding="utf-8")
        entries.append((relative, sha256_bytes(payload.encode("utf-8"))))
    return canonical_digest(entries)


REGISTER_ARGS = [
    "--register",
    "--confirmed-by",
    "skyold",
    "--approval-ref",
    "https://github.com/skyold/groundwork/issues/36",
    "--issue",
    "#36",
    "--reason",
    "sync L2 text after D-103",
    "--registered-at",
    "2026-11-17",
]


class PendingRegistrationTests(unittest.TestCase):
    def test_two_stage_update_verifies_and_settles(self) -> None:
        root = make_checkout(self)
        sealed = bundle_digest(root)
        digest = intended_digest(root, "AGENTS.md", "# AGENTS.md v2\n")

        registered = run(REGISTER_ARGS + ["--next-digest", digest, "--json"], root=root)
        self.assertEqual(registered.returncode, 0, registered.stderr)
        self.assertTrue(json.loads(registered.stdout)["pending_registered"])
        still_sealed = json.loads(run(["--json"], root=root).stdout)
        self.assertEqual(still_sealed["mode"], "verify")
        self.assertTrue(still_sealed["pending_registered"])
        self.assertEqual(still_sealed["lock_digest"], sealed)

        # Stage two: content and bundle move, the lock stays untouched.
        write_text(root, "AGENTS.md", "# AGENTS.md v2\n")
        write_bundle(root)
        self.assertEqual(bundle_digest(root), digest)
        consumed = json.loads(run(["--json"], root=root).stdout)
        self.assertEqual(consumed["mode"], "pending-consumed")
        self.assertTrue(consumed["consumed_pending"])
        self.assertEqual(consumed["l2_policy_digest"], digest)
        self.assertEqual(consumed["lock_digest"], sealed)
        self.assertEqual(consumed["pending_confirmed_by"], "skyold")

        settled = run(["--settle", "--settled-at", "2026-11-18", "--json"], root=root)
        self.assertEqual(settled.returncode, 0, settled.stderr)
        lock = json.loads((root / LOCK_REL).read_text(encoding="utf-8"))
        self.assertNotIn("pending", lock)
        self.assertEqual(lock["bundle_digest"], digest)
        self.assertEqual(lock["locked_at"], "2026-11-18")
        after = json.loads(run(["--json"], root=root).stdout)
        self.assertEqual(after["mode"], "verify")
        self.assertEqual(after["l2_policy_digest"], digest)
        self.assertFalse(after["pending_registered"])

    def test_register_rejects_the_sealed_digest(self) -> None:
        root = make_checkout(self)
        result = run(REGISTER_ARGS + ["--next-digest", bundle_digest(root)], root=root)
        self.assertEqual(result.returncode, 73)
        self.assertIn("already sealed", result.stderr)

    def test_register_rejects_a_second_pending_digest(self) -> None:
        root = make_checkout(self)
        first = intended_digest(root, "AGENTS.md", "# AGENTS.md v2\n")
        second = intended_digest(root, "AGENTS.md", "# AGENTS.md v3\n")
        self.assertEqual(run(REGISTER_ARGS + ["--next-digest", first], root=root).returncode, 0)
        again = run(REGISTER_ARGS + ["--next-digest", second], root=root)
        self.assertEqual(again.returncode, 73)
        self.assertIn("not settled yet", again.stderr)

    def test_register_requires_human_confirmation_metadata(self) -> None:
        root = make_checkout(self)
        digest = intended_digest(root, "AGENTS.md", "# AGENTS.md v2\n")
        for flag in ("--confirmed-by", "--approval-ref", "--issue", "--reason", "--registered-at"):
            with self.subTest(flag=flag):
                fresh = make_checkout(self)
                index = REGISTER_ARGS.index(flag)
                args = REGISTER_ARGS[:index] + REGISTER_ARGS[index + 2 :]
                result = run(args + ["--next-digest", digest], root=fresh)
                self.assertEqual(result.returncode, 70, result.stderr)
                self.assertIn(flag, result.stderr)

    def test_register_requires_a_lock_clean_tree(self) -> None:
        root = make_checkout(self)
        write_text(root, "AGENTS.md", "# AGENTS.md edited before registration\n")
        digest = intended_digest(root, "AGENTS.md", "# AGENTS.md v2\n")
        result = run(REGISTER_ARGS + ["--next-digest", digest], root=root)
        self.assertEqual(result.returncode, 71)
        self.assertIn("digest mismatch", result.stderr)

    def test_unregistered_digest_still_fails(self) -> None:
        root = make_checkout(self)
        digest = intended_digest(root, "AGENTS.md", "# AGENTS.md v2\n")
        self.assertEqual(run(REGISTER_ARGS + ["--next-digest", digest], root=root).returncode, 0)
        write_text(root, "AGENTS.md", "# AGENTS.md something else\n")
        write_bundle(root)
        result = run(["--json"], root=root)
        self.assertEqual(result.returncode, 71)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["overall"], "failed")
        self.assertIn("neither sealed", payload["error"])

    def test_settle_requires_a_pending_digest(self) -> None:
        root = make_checkout(self)
        result = run(["--settle", "--settled-at", "2026-11-18"], root=root)
        self.assertEqual(result.returncode, 73)
        self.assertIn("no pending digest", result.stderr)

    def test_settle_requires_a_date(self) -> None:
        root = make_checkout(self)
        self.assertEqual(run(["--settle"], root=root).returncode, 70)

    def test_settle_rejects_an_unconsumed_change(self) -> None:
        root = make_checkout(self)
        digest = intended_digest(root, "AGENTS.md", "# AGENTS.md v2\n")
        self.assertEqual(run(REGISTER_ARGS + ["--next-digest", digest], root=root).returncode, 0)
        result = run(["--settle", "--settled-at", "2026-11-18"], root=root)
        self.assertEqual(result.returncode, 71)
        self.assertIn("not the pending digest", result.stderr)

    def test_lock_schema_one_is_rejected(self) -> None:
        root = make_checkout(self)
        lock = json.loads((root / LOCK_REL).read_text(encoding="utf-8"))
        lock["schema_version"] = 1
        write_text(root, LOCK_REL, json.dumps(lock, indent=2) + "\n")
        result = run(["--json"], root=root)
        self.assertEqual(result.returncode, 71)
        self.assertIn("schema_version must be 2", json.loads(result.stdout)["error"])

    def test_pending_block_unknown_key_fails_closed(self) -> None:
        root = make_checkout(self)
        lock = json.loads((root / LOCK_REL).read_text(encoding="utf-8"))
        block = pending_entry(root, "f" * 64)
        block["skip"] = True
        lock["pending"] = block
        write_text(root, LOCK_REL, json.dumps(lock, indent=2) + "\n")
        result = run(["--json"], root=root)
        self.assertEqual(result.returncode, 70)
        self.assertIn("unknown keys", json.loads(result.stdout)["error"])

    def test_pending_block_missing_key_is_an_integrity_failure(self) -> None:
        root = make_checkout(self)
        lock = json.loads((root / LOCK_REL).read_text(encoding="utf-8"))
        block = pending_entry(root, "f" * 64)
        del block["decision_refs"]
        lock["pending"] = block
        write_text(root, LOCK_REL, json.dumps(lock, indent=2) + "\n")
        result = run(["--json"], root=root)
        self.assertEqual(result.returncode, 71)
        self.assertIn("missing required keys", json.loads(result.stdout)["error"])

    def test_candidate_digest_ignores_a_stale_bundle(self) -> None:
        root = make_checkout(self)
        digest = intended_digest(root, "AGENTS.md", "# AGENTS.md v2\n")
        write_text(root, "AGENTS.md", "# AGENTS.md v2\n")
        candidate = run(["--print-candidate-digest", "--json"], root=root)
        self.assertEqual(candidate.returncode, 0, candidate.stderr)
        self.assertEqual(json.loads(candidate.stdout)["candidate_digest"], digest)
        self.assertIn("does not mean the tree passes", json.loads(candidate.stdout)["note"])
        stale = run(["--json"], root=root)
        self.assertEqual(stale.returncode, 71)


def main() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
