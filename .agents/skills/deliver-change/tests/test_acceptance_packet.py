#!/usr/bin/env python3
"""Tests for build_acceptance_packet.py."""

import hashlib
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import sqlite3
import struct
import tempfile
import unittest
import zlib
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[4]
SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "build_acceptance_packet.py"
SPEC = importlib.util.spec_from_file_location("build_acceptance_packet", SCRIPT)
PACKET = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PACKET)
REVIEWER = PACKET.TrustedCheckout.at_head(REPO).reviewer()
VERIFY_REL = ".agents/skills/deliver-change/scripts/verify_repo.py"
MANIFEST_REL = ".agents/verification/manifest.json"


def file_sha(relative):
    return hashlib.sha256((REPO / relative).read_bytes()).hexdigest()


RUNNER_SHA = file_sha(".agents/skills/validate-change/scripts/run_sealed_review.py")
REQUEST_SCHEMA_SHA = file_sha(".agents/review/request_schema.json")
RECEIPT_SCHEMA_SHA = file_sha(".agents/review/receipt_schema.json")
OUTPUT_SCHEMA_SHA = file_sha(".agents/review/output_schema.json")
ROLE_SHA = file_sha(".codex/agents/reviewer.toml")
COMPOSITION_CONTRACT_REL = PACKET.REVIEW_COMPOSITION_CONTRACT_REL
COMPOSITION_CONTRACT_SHA = json.loads(
    (REPO / COMPOSITION_CONTRACT_REL).read_text(encoding="utf-8")
)["canonical_composition_sha256"]
PINNED_BINARY_SHA = json.loads(
    (REPO / COMPOSITION_CONTRACT_REL).read_text(encoding="utf-8")
)["dsh_sha256"]
REVIEW_BASE = "b" * 40
ISSUE_TEXT = """### 问题与证据

描述。

### 验收标准与 oracle

- [ ] 验收项一至少八个字符
- [ ] 验收项二至少八个字符

### 范围

- 内容

Parent requirement: #29

Work graph: #29
"""
COVERAGE = {"1": {"status": "met", "evidence": "tests/test_a.py::test_one"},
            "2": {"status": "met", "evidence": "tests/test_a.py::test_two"}}
FINDINGS = [{"id": "F1", "severity": "P2", "disposition": "fixed",
             "evidence_ref": "commit 1234567", "note": "已修复"}]
REPORT = {
    "schema_version": 1,
    "verdict": "no_findings",
    "findings": [],
    "coverage": ["tests/test_acceptance_packet.py exercises the builder"],
    "remaining_uncertainty": ["none"],
    "reason": "No defect was found in the changed files.",
}
REPORT_BYTES = (
    json.dumps(REPORT, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
).encode("utf-8")
REPORT_WITH_FINDINGS = {
    "schema_version": 1,
    "verdict": "findings",
    "findings": [{
        "priority": "P2",
        "title": "Example finding",
        "file": "a.py",
        "line": 1,
        "evidence": "evidence",
        "impact": "impact",
        "correction": "correction",
    }],
    "coverage": ["one file"],
    "remaining_uncertainty": ["none"],
    "reason": "One defect was found.",
}
REPORT_WITH_FINDINGS_BYTES = (
    json.dumps(REPORT_WITH_FINDINGS, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
).encode("utf-8")
MANIFEST_DOCUMENT = {
    "schema_version": 2,
    "checks": [
        {
            "id": "repository-baseline",
            "description": "repository baseline",
            "command": ["python3", "-B", "check_repo.py"],
            "timeout_seconds": 300,
            "max_output_bytes": 65536,
            "required_for": ["R0", "R1", "R2", "R3"],
        },
        {
            "id": "r2-selection",
            "description": "R2 selection probe",
            "command": ["python3", "-B", "r2.py"],
            "timeout_seconds": 60,
            "max_output_bytes": 4096,
            "required_for": ["R2", "R3"],
        },
    ],
}
MANIFEST_BYTES = json.dumps(MANIFEST_DOCUMENT, sort_keys=True).encode("utf-8")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def reseal(receipt):
    body = dict(receipt)
    body.pop("receipt_digest", None)
    receipt["receipt_digest"] = {
        "algorithm": "sha256",
        "scope": "canonical receipt without receipt_digest",
        "value": hashlib.sha256(canonical(body).encode("utf-8")).hexdigest(),
    }
    return receipt


def review_receipt(commit, report_bytes=REPORT_BYTES, verdict="no_findings", **overrides):
    body = {
        "schema_version": 1,
        "run_id": "VR-i2a-1",
        "status": "completed",
        "risk": "R2",
        "target": {
            "base_sha": REVIEW_BASE,
            "head_sha": commit,
            "merge_base_sha": REVIEW_BASE,
            "complete_comparison": True,
            "changed_files": ["a.py"],
        },
        "adapter": {
            "name": "dsh",
            "base_url": None,
            "provider": REVIEWER.DSH_PROVIDER,
            "model": REVIEWER.DSH_MODEL,
            "reasoning_effort": "low",
            "tool_version": REVIEWER.DSH_SUPPORTED_VERSION,
            "executable_sha256": PINNED_BINARY_SHA,
            "overlay_sha256": "b" * 64,
            "runtime_patch_sha256": "c" * 64,
            "composition_sha256": "d" * 64,
            "canonical_composition_sha256": COMPOSITION_CONTRACT_SHA,
            "composition_contract_sha256": "e" * 64,
            "composition_lock_sha256": COMPOSITION_CONTRACT_SHA,
            "generic_storage_isolated": True,
        },
        "boundaries": {
            "runner_retries": 0,
            "sandbox": "read-only",
            "approval_policy": "never",
            "ephemeral": True,
            "daemon": False,
            "websockets": False,
            "prompt_transport": "stdin",
            "disabled_features": list(REVIEWER.DSH_DISABLED_ROWS),
            "provider_retry_control": "config_forced_zero",
            "provider_http_max_retries": 0,
            "provider_stream_max_retries": 0,
            "observed_cli_notices": 0,
            "observed_tool_calls": 0,
            "observed_unknown_items": 0,
            "tool_catalog_visibility": "session_request_header",
            "provider_request_count_visibility": "session_request_header",
        },
        "execution": {
            "adapter_invocation_count": 1,
            "exit_code": 0,
            "terminal_completed": True,
            "process_group_verified": True,
            "process_group_remaining": False,
            "request_header_count": 1,
            "observed_retry_events": 0,
            "durable_terminal_kind": "completed",
            "session_sha256": "f" * 64,
            "session_audit_error": None,
            "sleep_inhibition": "unavailable-non-darwin",
        },
        "usage": {
            "cost_visibility": "not_exposed_by_dsh_cli",
            "cost_value": None,
            "token_visibility": "not_exposed_by_dsh_cli",
            "input_tokens": None,
            "cached_input_tokens": None,
            "output_tokens": None,
        },
        "result": {
            "verdict": verdict,
            "report_written": True,
            "report_sha256": hashlib.sha256(report_bytes).hexdigest(),
            "report_bytes": len(report_bytes),
            "diagnostic_code": "completed",
        },
        "input": {
            "request_sha256": "e" * 64,
            "prompt_sha256": "e" * 64,
            "output_schema_sha256": OUTPUT_SCHEMA_SHA,
            "role_sha256": ROLE_SHA,
        },
        "runner": {
            "version": "1.3",
            "sha256": RUNNER_SHA,
            "request_schema_sha256": REQUEST_SCHEMA_SHA,
            "receipt_schema_sha256": RECEIPT_SCHEMA_SHA,
        },
    }
    body.update(overrides)
    return body


def author_run(commit, **overrides):
    run = {
        "id": "run-author-1",
        "head_sha": commit,
        "status": "succeeded",
        "agent_role": "developer",
        "engine_name": "codex",
        "engine_version": "0.163.0",
        "model_identity": "deepseek/deepseek-flash",
        "role_package_version": "1.0.0",
        "toolset_version": "1.0.0",
        "prompt_digest": "1" * 64,
        "base_sha": REVIEW_BASE,
    }
    run.update(overrides)
    return run


def author_evidence(commit, **overrides):
    body = {"schema_version": 1, "run": author_run(commit, **overrides)}
    return body


def verification_check(
    check_id="repository-baseline",
    description="repository baseline",
    command=None,
    timeout_seconds=300,
    max_output_bytes=65536,
    status="passed",
    **overrides,
):
    if command is None:
        command = ["python3", "-B", "check_repo.py"]
    check = {
        "id": check_id,
        "description": description,
        "command": command,
        "timeout_seconds": timeout_seconds,
        "max_output_bytes": max_output_bytes,
        "started_at": "2026-11-11T00:00:00Z",
        "finished_at": "2026-11-11T00:00:01Z",
        "duration_seconds": 1.0,
        "status": status,
        "returncode": 0 if status == "passed" else (None if status in {"timed_out", "unavailable"} else 1),
        "error": None,
        "stdout": "",
        "stderr": "",
    }
    check.update(overrides)
    return check


def verification_checks():
    return [
        verification_check(),
        verification_check(
            "r2-selection",
            "R2 selection probe",
            ["python3", "-B", "r2.py"],
            60,
            4096,
        ),
    ]


def verification_receipt(commit, **overrides):
    checks = overrides.pop("checks", verification_checks())
    body = {
        "schema_version": 3,
        "run_id": "local-20261111T000000Z-abc",
        "runner": {"version": "3", "path": VERIFY_REL, "sha256": file_sha(VERIFY_REL)},
        "started_at": "2026-11-11T00:00:00Z",
        "finished_at": "2026-11-11T00:01:00Z",
        "risk": "R2",
        "target": {
            "commit": commit,
            "head_commit": commit,
            "tree": "t" * 40,
            "clean": True,
            "post_check": {"clean": True},
            "stable_during_run": True,
        },
        "development_mode": False,
        "final_gate_eligible": True,
        "manifest": {"path": MANIFEST_REL, "sha256": hashlib.sha256(MANIFEST_BYTES).hexdigest()},
        "environment": {"python": "3.11", "platform": "darwin"},
        "gate_error": None,
        "checks": checks,
        "summary": {
            "passed": sum(1 for check in checks if check["status"] == "passed"),
            "failed": sum(1 for check in checks if check["status"] == "failed"),
            "timed_out": sum(1 for check in checks if check["status"] == "timed_out"),
            "unavailable": sum(1 for check in checks if check["status"] == "unavailable"),
        },
        "overall_status": "passed",
    }
    body.update(overrides)
    body["receipt_digest"] = {
        "algorithm": "sha256",
        "scope": "canonical receipt without receipt_digest",
        "value": hashlib.sha256(canonical(body).encode("utf-8")).hexdigest(),
    }
    return body


class AcceptancePacketTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()
        runner = self.repo / VERIFY_REL
        runner.parent.mkdir(parents=True)
        shutil.copyfile(REPO / VERIFY_REL, runner)
        manifest = self.repo / MANIFEST_REL
        manifest.parent.mkdir(parents=True)
        manifest.write_bytes(MANIFEST_BYTES)
        for relative in (
            PACKET.REVIEW_RUNNER_REL,
            PACKET.REVIEW_CONTRACT_REL + "/request_schema.json",
            PACKET.REVIEW_CONTRACT_REL + "/receipt_schema.json",
            PACKET.REVIEW_CONTRACT_REL + "/output_schema.json",
            PACKET.REVIEW_ROLE_REL,
            PACKET.REVIEW_COMPOSITION_CONTRACT_REL,
        ):
            target = self.repo / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO / relative, target)
        self.git_dir = self.repo / ".git"
        (self.git_dir / "refs" / "heads").mkdir(parents=True)
        (self.git_dir / "objects").mkdir()
        self.commit_checkout()
        self.files = {
            "issue": self.write("issue.md", ISSUE_TEXT),
            "receipt": self.write_json("receipt.json", verification_receipt(self.sha)),
            "review": self.write_json("review-receipt.json", review_receipt(self.sha)),
            "report": self.write_bytes("review-report.json", REPORT_BYTES),
            "author": self.write_json("author.json", author_evidence(self.sha)),
            "manifest": self.write_bytes("manifest.json", MANIFEST_BYTES),
            "findings": self.write_json("findings.json", FINDINGS),
            "coverage": self.write_json("coverage.json", COVERAGE),
        }

    def tearDown(self):
        self._tmp.cleanup()

    def write_head(self, head, sha):
        (self.git_dir / "HEAD").write_text(head + "\n", encoding="utf-8")
        if head.startswith("ref: "):
            path = self.git_dir / head[len("ref: "):].strip()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(sha + "\n", encoding="utf-8")

    def write_git_object(self, objects, kind, payload):
        raw = f"{kind} {len(payload)}\0".encode("ascii") + payload
        sha = hashlib.sha1(raw).hexdigest()
        path = objects / sha[:2] / sha[2:]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(zlib.compress(raw))
        return sha

    def commit_checkout(self, gitlinks=None):
        """Create loose git objects, a commit and its index for the fixture repo.

        gitlinks maps a worktree-relative path to the gitlink commit SHA it
        should record; the directory is committed as a mode 160000 entry and
        its contents are not traversed (submodule worktree content).
        """
        gitlinks = dict(gitlinks or {})
        objects = self.git_dir / "objects"
        self.worktree_entries = {}

        def tree_for(directory, prefix):
            rows = []
            for child in directory.iterdir():
                if child.name == ".git":
                    continue
                relative = f"{prefix}{child.name}"
                if relative in gitlinks:
                    sha = gitlinks[relative]
                    self.worktree_entries[relative] = (0o160000, sha, 0)
                    rows.append((child.name, 0o160000, sha))
                    continue
                if child.is_symlink():
                    payload = os.fsencode(os.readlink(child))
                    sha = self.write_git_object(objects, "blob", payload)
                    self.worktree_entries[relative] = (0o120000, sha, len(payload))
                    rows.append((child.name, 0o120000, sha))
                elif child.is_dir():
                    rows.append((child.name, 0o40000, tree_for(child, relative + "/")))
                else:
                    payload = child.read_bytes()
                    sha = self.write_git_object(objects, "blob", payload)
                    self.worktree_entries[relative] = (0o100644, sha, len(payload))
                    rows.append((child.name, 0o100644, sha))
            rows.sort(
                key=lambda row: (row[0] + "/" if row[1] == 0o40000 else row[0]).encode()
            )
            body = b"".join(
                f"{mode:o} {name}\0".encode("utf-8") + bytes.fromhex(sha)
                for name, mode, sha in rows
            )
            return self.write_git_object(objects, "tree", body)

        tree_sha = tree_for(self.repo, "")
        commit = (
            f"tree {tree_sha}\n"
            "author Fixture <fixture@example.com> 1700000000 +0000\n"
            "committer Fixture <fixture@example.com> 1700000000 +0000\n"
            "\nfixture commit\n"
        ).encode("utf-8")
        self.sha = self.write_git_object(objects, "commit", commit)
        self.write_head("ref: refs/heads/main", self.sha)
        self.write_index(self.worktree_entries)
        return self.sha

    def write_index(self, entries):
        rows = sorted(entries.items())
        chunks = [b"DIRC", struct.pack(">II", 2, len(rows))]
        for path, (mode, sha, size) in rows:
            entry = struct.pack(">10I", 0, 0, 0, 0, 0, 0, mode, 0, 0, size)
            entry += bytes.fromhex(sha)
            entry += struct.pack(">H", min(len(path), 0xFFF))
            entry += path.encode("utf-8") + b"\0"
            entry += b"\0" * ((8 - len(entry) % 8) % 8)
            chunks.append(entry)
        (self.git_dir / "index").write_bytes(b"".join(chunks))

    def write_index_from_worktree(self):
        entries = {}
        for path, (mode, recorded, _) in self.worktree_entries.items():
            if mode == 0o160000:
                entries[path] = (mode, recorded, 0)
                continue
            payload = (self.repo / path).read_bytes()
            sha = hashlib.sha1(b"blob %d\0" % len(payload) + payload).hexdigest()
            entries[path] = (mode, sha, len(payload))
        self.write_index(entries)

    def write(self, name, text):
        path = self.artifacts / name
        path.write_text(text, encoding="utf-8")
        return path

    def write_bytes(self, name, payload):
        path = self.artifacts / name
        path.write_bytes(payload)
        return path

    def write_json(self, name, value):
        return self.write(name, json.dumps(value, ensure_ascii=False, indent=2))

    def argv(self, output=None, author_evidence=None, risk="R2", review=None,
             human_review=None, report=None, review2=None, report2=None,
             with_review=True, **overrides):
        files = dict(self.files)
        files.update(overrides)
        if author_evidence is not None:
            files["author"] = author_evidence
        if report is not None:
            files["report"] = report
        if review is not None:
            files["review"] = review
        argv = [
            "--issue-body", str(files["issue"]), "--receipt", str(files["receipt"]),
            "--sha", self.sha, "--risk", risk, "--issue", "#50", "--work-graph", "#29",
        ]
        if with_review:
            if human_review is not None:
                argv += ["--human-review", str(human_review)]
            else:
                argv += ["--review", str(files["review"]),
                         "--review-report", str(files["report"])]
                if review2 is not None:
                    argv += ["--review", str(review2),
                             "--review-report", str(report2)]
        argv += [
            "--base-sha", REVIEW_BASE, "--merge-base-sha", REVIEW_BASE,
            "--changed-files", "a.py",
        ]
        if with_review and human_review is None:
            argv += ["--author-evidence", str(files["author"])]
        argv += [
            "--findings", str(files["findings"]), "--coverage", str(files["coverage"]),
            "--rollback", "git revert <merge commit>",
            "--checkout-root", str(self.repo), "--manifest", str(files["manifest"]),
            "--output", str(output or self.artifacts / "packet.md"), "--json",
        ]
        return argv

    def run_cli(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = PACKET.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def expect_rejected(self, fragment, **overrides):
        code, _, stderr = self.run_cli(self.argv(**overrides))
        self.assertEqual(code, 1, stderr)
        self.assertIn("acceptance packet rejected", stderr)
        self.assertIn(fragment, stderr)

    def expect_input_error(self, fragment, **overrides):
        code, _, stderr = self.run_cli(self.argv(**overrides))
        self.assertEqual(code, 2, stderr)
        self.assertIn("acceptance packet input error", stderr)
        self.assertIn(fragment, stderr)

    def refresh_artifacts(self, receipt=None):
        self.files["receipt"] = self.write_json(
            "receipt.json", receipt or verification_receipt(self.sha)
        )
        self.files["review"] = self.write_json(
            "review-receipt.json", review_receipt(self.sha)
        )
        self.files["author"] = self.write_json("author.json", author_evidence(self.sha))

    def test_builds_packet_and_summary(self):
        output = self.artifacts / "packet.md"
        code, stdout, stderr = self.run_cli(self.argv())
        self.assertEqual(code, 0, stderr)
        summary = json.loads(stdout)
        self.assertEqual(summary["status"], "built")
        self.assertTrue(summary["checkout_root_explicit"])
        self.assertEqual(summary["checkout_root"], str(self.repo.resolve()))
        self.assertEqual(summary["criteria"], {"total": 2, "met": 2})
        self.assertEqual(summary["review_tier"], "I2a")
        self.assertEqual(len(summary["packet_digest"]), 64)
        text = output.read_text(encoding="utf-8")
        for fragment in ("# Acceptance Packet", "Target SHA", "验收项一", "## Review",
                         "isolated same-family DSH composition under the "
                         "pinned sealed lock", "逐项核对",
                         "## 自报项", "## 回滚"):
            self.assertIn(fragment, text)

    def test_packet_is_deterministic(self):
        first = self.argv(output=self.artifacts / "one.md")
        second = self.argv(output=self.artifacts / "two.md")
        self.run_cli(first)
        self.run_cli(second)
        self.assertEqual((self.artifacts / "one.md").read_text(encoding="utf-8"),
                         (self.artifacts / "two.md").read_text(encoding="utf-8"))

    def test_packet_digest_covers_written_markdown(self):
        output = self.artifacts / "packet.md"
        code, stdout, stderr = self.run_cli(self.argv(output=output))
        self.assertEqual(code, 0, stderr)
        digest = json.loads(stdout)["packet_digest"]
        text = output.read_text(encoding="utf-8")
        self.assertIn(f"Packet digest: `{digest}`", text)
        self.assertEqual(PACKET.packet_digest_of(text), digest)
        argv = self.argv(output=self.artifacts / "other.md")
        argv += ["--deviation", "额外偏离"]
        code, stdout, stderr = self.run_cli(argv)
        self.assertEqual(code, 0, stderr)
        self.assertNotEqual(json.loads(stdout)["packet_digest"], digest)
        edited = text.replace("## 回滚", "## 回滚（人工改动）")
        self.assertNotEqual(PACKET.packet_digest_of(edited), digest)

    def test_packet_digest_covers_every_output_channel(self):
        output = self.artifacts / "packet.md"
        code, stdout, stderr = self.run_cli(self.argv(output=output))
        self.assertEqual(code, 0, stderr)
        summary = json.loads(stdout)
        payload = output.read_bytes()
        text = payload.decode("utf-8")
        match = re.search(r"Packet digest: `([0-9a-f]{64})`", text)
        self.assertIsNotNone(match)
        # The --json field, the --output bytes and the Markdown text all carry
        # the same digest, recomputed from each sink.
        self.assertEqual(match.group(1), summary["packet_digest"])
        self.assertEqual(PACKET.packet_digest_of(text), summary["packet_digest"])
        self.assertEqual(
            hashlib.sha256(payload).hexdigest(), summary["packet_sha256"]
        )
        # Markdown mode writes exactly the hashed bytes to stdout as well.
        argv = self.argv(output=self.artifacts / "stdout.md")
        argv.remove("--json")
        code, stdout, stderr = self.run_cli(argv)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(
            stdout, (self.artifacts / "stdout.md").read_text(encoding="utf-8")
        )
        self.assertEqual(PACKET.packet_digest_of(stdout), summary["packet_digest"])

    def test_default_checkout_root_is_the_current_directory(self):
        argv = self.argv()
        index = argv.index("--checkout-root")
        del argv[index:index + 2]
        with mock.patch.object(
            PACKET.pathlib.Path, "cwd", classmethod(lambda cls: self.repo)
        ):
            code, stdout, stderr = self.run_cli(argv)
        self.assertEqual(code, 0, stderr)
        summary = json.loads(stdout)
        self.assertFalse(summary["checkout_root_explicit"])
        self.assertEqual(summary["checkout_root"], str(self.repo.resolve()))

    def test_trusted_sources_come_from_the_target_checkout(self):
        runner = self.repo / VERIFY_REL
        source = runner.read_text(encoding="utf-8")
        self.assertIn('RUNNER_VERSION = "3"', source)
        runner.write_text(
            source.replace('RUNNER_VERSION = "3"', 'RUNNER_VERSION = "999"', 1),
            encoding="utf-8",
        )
        self.commit_checkout()
        target_digest = hashlib.sha256(runner.read_bytes()).hexdigest()
        self.assertNotEqual(target_digest, file_sha(VERIFY_REL))
        self.refresh_artifacts(
            receipt=verification_receipt(
                self.sha,
                runner={"path": VERIFY_REL, "version": "999", "sha256": target_digest},
            )
        )
        code, stdout, stderr = self.run_cli(self.argv())
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["status"], "built")
        # The checkout that holds this script is never a trusted source: a
        # receipt bound to the script checkout runner must be rejected.
        self.expect_rejected(
            "runner version",
            receipt=self.write_json(
                "script-checkout-receipt.json",
                verification_receipt(
                    self.sha,
                    runner={
                        "path": VERIFY_REL,
                        "version": "3",
                        "sha256": file_sha(VERIFY_REL),
                    },
                ),
            ),
        )

    def test_rejects_sha_mismatch(self):
        self.expect_rejected("target.commit does not match the requested SHA",
                             receipt=self.write_json("other.json",
                                                     verification_receipt(commit="c" * 40)))

    def test_receipt_inside_checkout_is_input_error(self):
        inside = self.repo / "receipt.json"
        inside.write_text(json.dumps(verification_receipt(self.sha)), encoding="utf-8")
        # Commit the receipt so the checkout stays clean; the path guard must
        # reject it before the receipt contents are read.
        self.commit_checkout()
        code, _, stderr = self.run_cli(self.argv(receipt=inside))
        self.assertEqual(code, 2, stderr)
        self.assertIn("outside the checkout", stderr)

    def test_rejects_failed_receipt(self):
        failed = verification_receipt(
            self.sha,
            checks=[verification_check("failed")],
            summary={"passed": 0, "failed": 1, "timed_out": 0, "unavailable": 0},
            overall_status="failed",
            final_gate_eligible=False,
        )
        self.expect_rejected("overall_status is not passed",
                             receipt=self.write_json("failed.json", failed))

    def test_rejects_summary_that_masks_a_failed_check(self):
        checks = verification_checks()
        checks[1] = verification_check(
            "r2-selection", "R2 selection probe", ["python3", "-B", "r2.py"],
            60, 4096, status="failed",
        )
        masked = verification_receipt(
            self.sha, checks=checks,
            summary={"passed": 2, "failed": 0, "timed_out": 0, "unavailable": 0},
        )
        self.expect_rejected("summary is inconsistent with checks",
                             receipt=self.write_json("masked.json", masked))

    def test_rejects_development_mode_receipt(self):
        development = verification_receipt(self.sha, development_mode=True, final_gate_eligible=False)
        self.expect_rejected("development-mode run",
                             receipt=self.write_json("dev.json", development))

    def test_rejects_dirty_or_unstable_target(self):
        dirty = verification_receipt(
            self.sha,
            target={"commit": self.sha, "head_commit": self.sha, "tree": "t" * 40,
                    "clean": False, "post_check": {"clean": False},
                    "stable_during_run": False},
            gate_error="target is dirty and unstable",
            overall_status="invalid_target",
            final_gate_eligible=False,
        )
        self.expect_rejected("dirty target", receipt=self.write_json("dirty.json", dirty))

    def test_rejects_self_reported_review(self):
        fake = {"tier": "I2a", "verdict": "pass", "author_independent": True,
                "read_only": True, "run_id": "VR-i2a-1", "report_digest": "b" * 64,
                "target_sha": self.sha}
        self.expect_rejected("not a complete sealed-reviewer receipt",
                             review=self.write_json("fake-review.json", fake))

    def test_rejects_unqualified_i2a_review(self):
        # The composition contract is a trusted source: it must be loaded from
        # the verified checkout, so tampering with the fixture checkout
        # contract must drop the tier even though the script's own is intact.
        contract = json.loads(
            (REPO / COMPOSITION_CONTRACT_REL).read_text(encoding="utf-8")
        )
        contract["canonical_composition_sha256"] = "0" * 64
        (self.repo / COMPOSITION_CONTRACT_REL).write_text(
            json.dumps(contract, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        self.commit_checkout()
        self.refresh_artifacts()
        self.expect_rejected("weaker than the required I2a")

    def test_accepts_same_family_author_under_i2a(self):
        # I2a is deliberately same-family: the author and the reviewer may run
        # the same model. Independence is the isolated session and the sealed
        # read-only composition, not a different vendor.
        output = self.artifacts / "same-family.md"
        code, stdout, stderr = self.run_cli(self.argv(output=output))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["review_tier"], "I2a")

    def test_requires_author_identity_evidence(self):
        argv = self.argv()
        index = argv.index("--author-evidence")
        del argv[index:index + 2]
        code, _, stderr = self.run_cli(argv)
        self.assertEqual(code, 1, stderr)
        self.assertIn("author identity evidence is required", stderr)

    def test_rejects_author_run_bound_to_another_sha(self):
        author = self.write_json(
            "other-author.json", author_evidence("c" * 40)
        )
        self.expect_rejected(
            "author run head_sha does not match the requested SHA",
            author_evidence=author,
        )

    def test_rejects_tampered_author_evidence_digest(self):
        evidence = author_evidence(self.sha)
        evidence["digest"] = "0" * 64
        author = self.write_json("tampered-author.json", evidence)
        self.expect_rejected(
            "author identity evidence digest does not match its run record",
            author_evidence=author,
        )

    def test_accepts_control_plane_author_run_record(self):
        database = self.artifacts / "control.sqlite3"
        run = author_run(self.sha)
        connection = sqlite3.connect(database)
        try:
            connection.execute(
                "CREATE TABLE runs (id TEXT PRIMARY KEY, head_sha TEXT, status TEXT, "
                "agent_role TEXT, engine_name TEXT, engine_version TEXT, "
                "model_identity TEXT, role_package_version TEXT, toolset_version TEXT, "
                "prompt_digest TEXT, base_sha TEXT)"
            )
            connection.execute(
                "INSERT INTO runs VALUES (:id, :head_sha, :status, :agent_role, "
                ":engine_name, :engine_version, :model_identity, "
                ":role_package_version, :toolset_version, :prompt_digest, :base_sha)",
                run,
            )
            connection.commit()
        finally:
            connection.close()
        argv = self.argv()
        index = argv.index("--author-evidence")
        del argv[index:index + 2]
        argv += ["--author-run-id", run["id"], "--author-control-db", str(database)]
        output = self.artifacts / "control.md"
        argv[argv.index("--output") + 1] = str(output)
        code, _, stderr = self.run_cli(argv)
        self.assertEqual(code, 0, stderr)
        self.assertIn("control-plane", output.read_text(encoding="utf-8"))

    def test_rejects_missing_control_plane_author_run(self):
        database = self.artifacts / "empty.sqlite3"
        connection = sqlite3.connect(database)
        try:
            connection.execute(
                "CREATE TABLE runs (id TEXT PRIMARY KEY, head_sha TEXT, status TEXT, "
                "agent_role TEXT, engine_name TEXT, engine_version TEXT, "
                "model_identity TEXT, role_package_version TEXT, toolset_version TEXT, "
                "prompt_digest TEXT, base_sha TEXT)"
            )
            connection.commit()
        finally:
            connection.close()
        argv = self.argv()
        index = argv.index("--author-evidence")
        del argv[index:index + 2]
        argv += ["--author-run-id", "missing", "--author-control-db", str(database)]
        code, _, stderr = self.run_cli(argv)
        self.assertEqual(code, 1, stderr)
        self.assertIn("does not exist in the control database", stderr)

    def test_rejects_receipt_risk_mismatch(self):
        receipt = verification_receipt(self.sha, risk="R1")
        self.expect_rejected(
            "receipt risk does not match the requested risk level",
            receipt=self.write_json("risk.json", receipt),
        )

    def test_rejects_receipt_checks_outside_the_risk_selection(self):
        receipt = verification_receipt(self.sha, checks=[verification_check()])
        self.expect_rejected(
            "checks do not match the trusted manifest selection for this risk level",
            receipt=self.write_json("selection.json", receipt),
        )

    def test_rejects_receipt_runner_digest_mismatch(self):
        receipt = verification_receipt(self.sha)
        receipt["runner"]["sha256"] = "0" * 64
        self.expect_rejected(
            "receipt runner digest does not match the checked-in verification runner",
            receipt=self.write_json("runner.json", reseal(receipt)),
        )

    def test_rejects_manifest_digest_mismatch(self):
        receipt = verification_receipt(self.sha)
        receipt["manifest"]["sha256"] = "f" * 64
        self.expect_rejected(
            "receipt manifest digest does not match the supplied manifest bytes",
            receipt=self.write_json("manifest.json", reseal(receipt)),
        )

    def test_rejects_manifest_supplied_from_the_worktree(self):
        worktree = dict(MANIFEST_DOCUMENT)
        worktree["checks"] = MANIFEST_DOCUMENT["checks"] + [
            {
                "id": "worktree-only",
                "description": "worktree only check",
                "command": ["python3", "-B", "worktree.py"],
                "timeout_seconds": 30,
                "max_output_bytes": 1024,
                "required_for": ["R2", "R3"],
            }
        ]
        payload = json.dumps(worktree, sort_keys=True).encode("utf-8")
        (self.repo / MANIFEST_REL).write_bytes(payload)
        # Commit the widened manifest so the checkout stays clean; the supplied
        # manifest bytes (and the receipt) still describe the original manifest.
        self.commit_checkout()
        self.files["receipt"] = self.write_json(
            "receipt.json", verification_receipt(self.sha)
        )
        self.files["review"] = self.write_json(
            "review-receipt.json", review_receipt(self.sha)
        )
        self.files["author"] = self.write_json("author.json", author_evidence(self.sha))
        self.expect_rejected(
            "the supplied manifest does not match the verified checkout manifest",
        )


    def test_rejects_review_base_sha_outside_the_supplied_comparison(self):
        receipt = review_receipt(self.sha)
        receipt["target"]["base_sha"] = "c" * 40
        self.expect_rejected(
            "review target.base_sha does not match the supplied comparison",
            review=self.write_json("other-base.json", receipt),
        )

    def test_rejects_review_changed_files_outside_the_supplied_set(self):
        receipt = review_receipt(self.sha)
        receipt["target"]["changed_files"] = ["a.py", "b.py"]
        self.expect_rejected(
            "review changed files do not match the supplied changed-files set",
            review=self.write_json("other-files.json", receipt),
        )

    def test_rejects_composition_lock_outside_the_pinned_digest(self):
        receipt = review_receipt(self.sha)
        receipt["adapter"]["composition_lock_sha256"] = "d" * 64
        self.expect_rejected(
            "the receipt composition lock is not the pinned canonical composition",
            review=self.write_json("other-lock.json", receipt),
        )

    def test_rejects_adapter_identity_outside_the_pinned_composition(self):
        receipt = review_receipt(self.sha)
        receipt["adapter"]["model"] = "deepseek-reasoner"
        with mock.patch.object(
            PACKET.TrustedCheckout, "reviewer", lambda self: REVIEWER
        ), mock.patch.object(REVIEWER, "validate_receipt", lambda value: None):
            self.expect_rejected(
                "the receipt adapter model does not match the pinned composition",
                review=self.write_json("other-model.json", receipt),
            )

    def test_rejects_a_receipt_from_an_unpinned_dsh_build(self):
        receipt = review_receipt(self.sha)
        receipt["adapter"]["executable_sha256"] = "0" * 64
        with mock.patch.object(
            PACKET.TrustedCheckout, "reviewer", lambda self: REVIEWER
        ), mock.patch.object(REVIEWER, "validate_receipt", lambda value: None):
            self.expect_rejected(
                "the receipt executable is not the pinned DSH build",
                review=self.write_json("unpinned-build.json", receipt),
            )

    def test_rejects_cross_vendor_review_for_r2(self):
        receipt = review_receipt(self.sha)
        receipt["adapter"] = {
            "name": "codex",
            "egress_mode": "chatgpt_backend",
            "provider": "openai",
            "base_url": None,
            "model": "gpt-5.6-sol",
            "reasoning_effort": "high",
            "tool_version": "codex-cli 0.163.0",
            "executable_sha256": "a" * 64,
        }
        with mock.patch.object(
            PACKET.TrustedCheckout, "reviewer", lambda self: REVIEWER
        ), mock.patch.object(REVIEWER, "validate_receipt", lambda value: None):
            self.expect_rejected(
                "a cross-vendor review is not R2 evidence",
                review=self.write_json("cross-vendor.json", receipt),
            )

    def test_rejects_report_digest_mismatch(self):
        compact = self.write_bytes(
            "compact-report.json",
            json.dumps(REPORT, ensure_ascii=False).encode("utf-8"),
        )
        self.expect_rejected("report digest does not match",
                             report=compact)

    def test_rejects_review_bound_to_another_sha(self):
        other = review_receipt(commit="c" * 40)
        self.expect_rejected("review target SHA does not match the requested SHA",
                             review=self.write_json("other-sha.json", other))

    def test_rejects_single_findings_attempt_and_requires_rerun(self):
        receipt = review_receipt(
            self.sha, report_bytes=REPORT_WITH_FINDINGS_BYTES, verdict="findings"
        )
        self.expect_rejected(
            "the same commit must be re-reviewed once (attempt 2)",
            review=self.write_json("findings-review.json", receipt),
            report=self.write_bytes("findings-report.json", REPORT_WITH_FINDINGS_BYTES),
        )

    def test_accepts_second_attempt_after_findings(self):
        first = review_receipt(
            self.sha, run_id="VR-i2a-1",
            report_bytes=REPORT_WITH_FINDINGS_BYTES, verdict="findings",
        )
        second = review_receipt(self.sha, run_id="VR-i2a-2")
        output = self.artifacts / "rerun.md"
        code, stdout, stderr = self.run_cli(
            self.argv(
                output=output,
                review=self.write_json("attempt-1.json", first),
                report=self.write_bytes("attempt-1-report.json", REPORT_WITH_FINDINGS_BYTES),
                review2=self.write_json("attempt-2.json", second),
                report2=self.write_bytes("attempt-2-report.json", REPORT_BYTES),
            )
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["review_tier"], "I2a")

    def test_rejects_carried_findings_in_the_second_attempt(self):
        first = review_receipt(
            self.sha, run_id="VR-i2a-1",
            report_bytes=REPORT_WITH_FINDINGS_BYTES, verdict="findings",
        )
        carried = review_receipt(
            self.sha, run_id="VR-i2a-2",
            report_bytes=REPORT_WITH_FINDINGS_BYTES, verdict="findings",
        )
        self.expect_rejected(
            "the second Review attempt repeated the first attempt's findings",
            review=self.write_json("attempt-1.json", first),
            report=self.write_bytes("attempt-1-report.json", REPORT_WITH_FINDINGS_BYTES),
            review2=self.write_json("attempt-2-carried.json", carried),
            report2=self.write_bytes("attempt-2-report.json", REPORT_WITH_FINDINGS_BYTES),
        )

    def test_escalates_after_two_findings_attempts(self):
        second_report = json.loads(json.dumps(REPORT_WITH_FINDINGS))
        second_report["findings"][0]["title"] = "Second finding"
        second_bytes = (
            json.dumps(second_report, ensure_ascii=False, indent=2, sort_keys=True)
            + "\n"
        ).encode("utf-8")
        first = review_receipt(
            self.sha, run_id="VR-i2a-1",
            report_bytes=REPORT_WITH_FINDINGS_BYTES, verdict="findings",
        )
        second = review_receipt(
            self.sha, run_id="VR-i2a-2",
            report_bytes=second_bytes, verdict="findings",
        )
        self.expect_rejected(
            "both Review attempts reported findings",
            review=self.write_json("attempt-1.json", first),
            report=self.write_bytes("attempt-1-report.json", REPORT_WITH_FINDINGS_BYTES),
            review2=self.write_json("attempt-2.json", second),
            report2=self.write_bytes("attempt-2-report.json", second_bytes),
        )

    def test_rejects_missing_review_for_r2(self):
        argv = self.argv()
        index = argv.index("--review")
        del argv[index:index + 2]
        code, _, stderr = self.run_cli(argv)
        self.assertEqual(code, 1, stderr)
        self.assertIn("a review artifact is required", stderr)

    def test_requires_review_report(self):
        argv = self.argv()
        index = argv.index("--review-report")
        del argv[index:index + 2]
        code, _, stderr = self.run_cli(argv)
        self.assertEqual(code, 1, stderr)
        self.assertIn("requires --review-report", stderr)

    def test_rejects_uncovered_criterion(self):
        coverage = {"1": {"status": "met", "evidence": "tests/test_a.py::test_one"}}
        self.expect_rejected("criterion 2 has no coverage record",
                             coverage=self.write_json("partial.json", coverage))

    def test_rejects_finding_without_disposition(self):
        findings = [{"id": "F1", "severity": "P2", "disposition": "ignored",
                     "evidence_ref": "commit 1234567"}]
        self.expect_rejected("no valid disposition",
                             findings=self.write_json("bad.json", findings))

    def test_rejects_unresolved_p1(self):
        findings = [{"id": "F1", "severity": "P1", "disposition": "deferred-issue",
                     "evidence_ref": "issue #99"}]
        self.expect_rejected("P1 finding F1 is unresolved",
                             findings=self.write_json("p1.json", findings))

    def test_accepts_p1_accepted_limitation_with_approval_evidence(self):
        findings = [{"id": "F1", "severity": "P1", "disposition": "accepted-limitation",
                     "evidence_ref": "comment 123", "accepted_by": "example-reviewer",
                     "approval_ref": "issue #50 comment 456", "accepted_sha": self.sha,
                     "note": "已知限制"}]
        output = self.artifacts / "p1.md"
        code, _, stderr = self.run_cli(self.argv(
            output=output, findings=self.write_json("p1-ok.json", findings)))
        self.assertEqual(code, 0, stderr)
        text = output.read_text(encoding="utf-8")
        self.assertIn("finding F1 (P1)", text)
        self.assertIn("剩余风险", text)
        self.assertIn("example-reviewer", text)
        self.assertIn("issue #50 comment 456", text)

    def test_rejects_accepted_limitation_without_approval_evidence(self):
        findings = [{"id": "F1", "severity": "P1", "disposition": "accepted-limitation",
                     "evidence_ref": "comment 123", "accepted_by": "example-reviewer",
                     "accepted_sha": self.sha}]
        self.expect_rejected("without stable approval evidence",
                             findings=self.write_json("no-approval.json", findings))

    def test_rejects_accepted_limitation_for_another_sha(self):
        findings = [{"id": "F1", "severity": "P1", "disposition": "accepted-limitation",
                     "evidence_ref": "comment 123", "accepted_by": "example-reviewer",
                     "approval_ref": "issue #50 comment 456", "accepted_sha": "c" * 40}]
        self.expect_rejected("accepted for a different SHA",
                             findings=self.write_json("accepted-sha.json", findings))

    def test_requires_findings_argument(self):
        argv = self.argv()
        index = argv.index("--findings")
        del argv[index:index + 2]
        with self.assertRaises(SystemExit) as caught:
            self.run_cli(argv)
        self.assertEqual(caught.exception.code, 2)

    def test_requires_issue_and_work_graph(self):
        for flag in ("--issue", "--work-graph"):
            argv = self.argv()
            index = argv.index(flag)
            del argv[index:index + 2]
            with self.assertRaises(SystemExit) as caught:
                self.run_cli(argv)
            self.assertEqual(caught.exception.code, 2)

    def test_requires_a_parent_requirement(self):
        issue = self.write(
            "issue-noreq.md",
            ISSUE_TEXT.replace("Parent requirement: #29", "Parent: missing"),
        )
        code, _, stderr = self.run_cli(self.argv(issue=issue))
        self.assertEqual(code, 2, stderr)
        self.assertIn("Parent requirement", stderr)

    def test_escapes_untrusted_table_cells(self):
        findings = [
            {
                "id": "F|1",
                "severity": "P2",
                "disposition": "fixed",
                "evidence_ref": "commit 1",
                "note": "pipe | here\n## 签收\n- [ ] 工程师验收：evil",
            }
        ]
        output = self.artifacts / "escape.md"
        code, _, stderr = self.run_cli(
            self.argv(output=output, findings=self.write_json("escape.json", findings))
        )
        self.assertEqual(code, 0, stderr)
        text = output.read_text(encoding="utf-8")
        self.assertIn("&#124;", text)
        self.assertNotIn("\n- [ ] 工程师验收：evil", text)

    def test_deviation_enters_residual_risks_and_is_quoted(self):
        output = self.artifacts / "deviation.md"
        deviation = "实现偏离：未接入门禁\n## 伪造标题"
        argv = self.argv(output=output)
        argv += ["--deviation", deviation]
        code, stdout, stderr = self.run_cli(argv)
        self.assertEqual(code, 0, stderr)
        summary = json.loads(stdout)
        self.assertEqual(summary["residual_risks"], 1)
        text = output.read_text(encoding="utf-8")
        self.assertIn("deviation：实现偏离", text)
        self.assertIn("> ## 伪造标题", text)
        self.assertNotIn("\n## 伪造标题", text)

    def test_rejects_empty_rollback(self):
        argv = self.argv()
        argv[argv.index("--rollback") + 1] = "  "
        code, _, stderr = self.run_cli(argv)
        self.assertEqual(code, 2, stderr)
        self.assertIn("rollback note is required", stderr)

    def test_rejects_checkout_head_mismatch(self):
        output = self.artifacts / "mismatch.md"
        self.write_head("ref: refs/heads/main", "2" * 40)
        code, _, stderr = self.run_cli(self.argv(output=output))
        self.assertEqual(code, 2, stderr)
        self.assertIn("does not match the target SHA", stderr)
        self.assertFalse(output.exists())

    def test_accepts_detached_head(self):
        (self.git_dir / "HEAD").write_text(self.sha + "\n", encoding="utf-8")
        code, stdout, stderr = self.run_cli(self.argv())
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["status"], "built")

    def test_resolves_worktree_gitdir_file_and_commondir(self):
        common = self.root / "common.git"
        self.git_dir.rename(common)
        worktree_git = common / "worktrees" / "wt"
        worktree_git.mkdir(parents=True)
        (worktree_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (worktree_git / "commondir").write_text("../../\n", encoding="utf-8")
        shutil.copyfile(common / "index", worktree_git / "index")
        (self.repo / ".git").write_text(
            "gitdir: ../common.git/worktrees/wt\n", encoding="utf-8"
        )
        code, stdout, stderr = self.run_cli(self.argv())
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["status"], "built")

    def test_resolves_packed_refs(self):
        (self.git_dir / "refs" / "heads" / "main").unlink()
        (self.git_dir / "packed-refs").write_text(
            "# pack-refs with: peeled fully-peeled sorted\n"
            f"{self.sha} refs/heads/main\n",
            encoding="utf-8",
        )
        code, stdout, stderr = self.run_cli(self.argv())
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["status"], "built")

    def test_rejects_dirty_tracked_file(self):
        runner = self.repo / VERIFY_REL
        runner.write_bytes(runner.read_bytes() + b"\n# dirty\n")
        code, _, stderr = self.run_cli(self.argv())
        self.assertEqual(code, 2, stderr)
        self.assertIn("worktree is not clean", stderr)
        self.assertIn("content", stderr)

    def test_rejects_untracked_file(self):
        (self.repo / "scratch.txt").write_text("local edit", encoding="utf-8")
        code, _, stderr = self.run_cli(self.argv())
        self.assertEqual(code, 2, stderr)
        self.assertIn("not clean", stderr)
        self.assertIn("untracked scratch.txt", stderr)

    def test_ignored_file_does_not_make_the_worktree_dirty(self):
        (self.repo / ".gitignore").write_text("scratch.log\n", encoding="utf-8")
        self.commit_checkout()
        self.refresh_artifacts()
        # Created after the commit: untracked but matched by .gitignore.
        (self.repo / "scratch.log").write_text("ignored noise", encoding="utf-8")
        code, stdout, stderr = self.run_cli(self.argv())
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["status"], "built")

    def test_rejects_untracked_file_next_to_an_ignored_one(self):
        (self.repo / ".gitignore").write_text("scratch.log\n", encoding="utf-8")
        self.commit_checkout()
        self.refresh_artifacts()
        (self.repo / "scratch.log").write_text("ignored noise", encoding="utf-8")
        (self.repo / "real.txt").write_text("not ignored", encoding="utf-8")
        code, _, stderr = self.run_cli(self.argv())
        self.assertEqual(code, 2, stderr)
        self.assertIn("untracked real.txt", stderr)
        self.assertNotIn("scratch.log", stderr)

    def test_rejects_staged_index_change(self):
        runner = self.repo / VERIFY_REL
        runner.write_bytes(runner.read_bytes() + b"\n# staged\n")
        self.write_index_from_worktree()
        code, _, stderr = self.run_cli(self.argv())
        self.assertEqual(code, 2, stderr)
        self.assertIn("index is not clean", stderr)
        self.assertIn("staged-mismatch", stderr)

    def test_gitlink_index_pointer_must_match_the_target_tree(self):
        submodule = self.repo / "vendor" / "sub"
        submodule.mkdir(parents=True)
        (submodule / "inner.txt").write_text("submodule content", encoding="utf-8")
        pointer = "c" * 40
        self.commit_checkout(gitlinks={"vendor/sub": pointer})
        self.refresh_artifacts()
        code, stdout, stderr = self.run_cli(self.argv())
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["status"], "built")
        text = (self.artifacts / "packet.md").read_text(encoding="utf-8")
        self.assertIn("gitlink", text)
        # Submodule worktree content is not part of the superproject tree and
        # must not make the checkout dirty.
        (submodule / "inner.txt").write_text("locally modified", encoding="utf-8")
        code, _, stderr = self.run_cli(self.argv())
        self.assertEqual(code, 0, stderr)
        # A staged gitlink pointer that differs from the target tree gitlink is
        # still a staged change and must be rejected.
        entries = dict(self.worktree_entries)
        entries["vendor/sub"] = (0o160000, "d" * 40, 0)
        self.write_index(entries)
        code, _, stderr = self.run_cli(self.argv())
        self.assertEqual(code, 2, stderr)
        self.assertIn("index is not clean", stderr)
        self.assertIn("vendor/sub", stderr)

    def test_rejects_head_tree_different_from_target_tree(self):
        with mock.patch.object(
            PACKET, "read_commit_tree", side_effect=["a" * 40, "b" * 40]
        ):
            with self.assertRaises(PACKET.PacketInputError) as caught:
                PACKET.verify_checkout_head(self.repo, self.sha)
        self.assertIn("declares tree", str(caught.exception))

    def test_accepts_r0_without_review(self):
        output = self.artifacts / "r0.md"
        receipt = verification_receipt(
            self.sha, risk="R0", checks=[verification_check()]
        )
        code, stdout, stderr = self.run_cli(
            self.argv(
                output=output,
                risk="R0",
                with_review=False,
                receipt=self.write_json("r0-receipt.json", receipt),
            )
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["review_tier"], "I0")
        text = output.read_text(encoding="utf-8")
        self.assertIn("I0", text)
        self.assertIn("未提供独立 Review", text)

    def test_accepts_r1_with_i1_review(self):
        output = self.artifacts / "r1.md"
        receipt = verification_receipt(
            self.sha, risk="R1", checks=[verification_check()]
        )
        # The I2a composition contract is only a trusted source for the I2a
        # path; an R1 packet must not depend on it.
        code, stdout, stderr = self.run_cli(
            self.argv(
                output=output,
                risk="R1",
                receipt=self.write_json("r1-receipt.json", receipt),
                review=self.write_json(
                    "r1-review.json", review_receipt(self.sha, risk="R1")
                ),
            )
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["review_tier"], "I1")
        text = output.read_text(encoding="utf-8")
        self.assertIn("I1", text)
        self.assertIn("no agent qualification is required for this risk level", text)

    def test_rejects_r1_without_review(self):
        receipt = verification_receipt(
            self.sha, risk="R1", checks=[verification_check()]
        )
        self.expect_rejected(
            "a review artifact is required for R1",
            risk="R1",
            with_review=False,
            receipt=self.write_json("r1-no-review.json", receipt),
        )

    def test_accepts_r3_with_human_i3_review(self):
        output = self.artifacts / "r3.md"
        receipt = verification_receipt(self.sha, risk="R3")
        human = {
            "schema_version": 1,
            "reviewer": {"name": "Engineer", "role": "reviewer"},
            "approval_ref": "issue #50 comment 1",
            "target": {
                "head_sha": self.sha,
                "base_sha": REVIEW_BASE,
                "merge_base_sha": REVIEW_BASE,
                "complete_comparison": True,
                "changed_files": ["a.py"],
            },
            "verdict": "no_findings",
        }
        code, stdout, stderr = self.run_cli(
            self.argv(
                output=output,
                risk="R3",
                receipt=self.write_json("r3-receipt.json", receipt),
                human_review=self.write_json("human-review.json", human),
            )
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["review_tier"], "I3")
        text = output.read_text(encoding="utf-8")
        self.assertIn("人工 Reviewer", text)
        self.assertIn("human:Engineer", text)
        self.assertIn("issue #50 comment 1", text)

    def test_rejects_r3_with_i2_review(self):
        receipt = verification_receipt(self.sha, risk="R3")
        self.expect_rejected(
            "weaker than the required I3",
            risk="R3",
            receipt=self.write_json("r3-i2-receipt.json", receipt),
            review=self.write_json(
                "r3-i2-review.json", review_receipt(self.sha, risk="R3")
            ),
        )


if __name__ == "__main__":
    unittest.main()
