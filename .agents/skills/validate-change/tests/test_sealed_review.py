#!/usr/bin/env python3
"""Contract and fault tests for the sealed Review runner."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[4]
RUNNER = ROOT / ".agents/skills/validate-change/scripts/run_sealed_review.py"
REQUEST_SCHEMA = ROOT / ".agents/review/request_schema.json"
OUTPUT_SCHEMA = ROOT / ".agents/review/output_schema.json"
RECEIPT_SCHEMA = ROOT / ".agents/review/receipt_schema.json"
COMPOSITION_CONTRACT = ROOT / ".agents/review/dsh/composition_contract.json"
SEALED_OVERLAY = ROOT / ".agents/review/dsh/sealed.patch.yml"
COMPOSITION_LOCK = ROOT / ".agents/review/dsh/composition.lock.yml"
PROMPT = "PRIVATE-SEALED-PROMPT-123: review only the supplied synthetic comparison."


def run(
    command: list[str], *, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


class SealedReviewRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="sealed-review-tests-")
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.artifacts = self.root / "artifacts"
        self.fake_dir = self.root / "fake"
        self.repo.mkdir()
        self.artifacts.mkdir()
        self.fake_dir.mkdir()
        run(["git", "init", "-q", str(self.repo)])
        run(["git", "config", "user.name", "Sealed Review Test"], cwd=self.repo)
        run(
            ["git", "config", "user.email", "sealed-review@example.invalid"],
            cwd=self.repo,
        )
        (self.repo / "sample.txt").write_text("before\n", encoding="utf-8")
        run(["git", "add", "sample.txt"], cwd=self.repo)
        run(["git", "commit", "-q", "-m", "base"], cwd=self.repo)
        self.base = run(["git", "rev-parse", "HEAD"], cwd=self.repo).stdout.strip()
        (self.repo / "sample.txt").write_text("after\n", encoding="utf-8")
        run(["git", "add", "sample.txt"], cwd=self.repo)
        run(["git", "commit", "-q", "-m", "head"], cwd=self.repo)
        self.head = run(["git", "rev-parse", "HEAD"], cwd=self.repo).stdout.strip()
        self.merge_base = run(
            ["git", "merge-base", self.base, self.head], cwd=self.repo
        ).stdout.strip()
        self.fake_codex = self.fake_dir / "fake-codex"
        self.fake_codex.write_text(self.fake_codex_source(), encoding="utf-8")
        self.fake_codex.chmod(0o755)
        self.write_fake_config("success")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    @staticmethod
    def valid_report(verdict: str = "findings") -> dict[str, Any]:
        findings: list[dict[str, Any]] = []
        if verdict == "findings":
            findings = [
                {
                    "priority": "P2",
                    "title": "Synthetic regression",
                    "file": "sample.txt",
                    "line": 1,
                    "evidence": "The synthetic value changed.",
                    "impact": "The fixture contract no longer holds.",
                    "correction": "Restore the expected synthetic value.",
                }
            ]
        return {
            "schema_version": 1,
            "verdict": verdict,
            "findings": findings,
            "coverage": ["synthetic comparison"],
            "remaining_uncertainty": ["no runtime integration was exercised"],
            "reason": "Synthetic fixture Review completed.",
        }

    @staticmethod
    def fake_codex_source() -> str:
        return """#!/usr/bin/env python3
import json
import os
import pathlib
import subprocess
import sys
import time

root = pathlib.Path(__file__).resolve().parent
if sys.argv[1:] == ["--version"]:
    print("codex-cli 9.9.9-test")
    raise SystemExit(0)

config = json.loads((root / "fake-config.json").read_text(encoding="utf-8"))
behavior = config["behavior"]
if behavior == "no-read":
    time.sleep(60)
    raise SystemExit(0)

prompt = sys.stdin.read()
(root / "invocation.json").write_text(
    json.dumps(
        {
            "argv": sys.argv[1:],
            "stdin": prompt,
            "environment": dict(os.environ),
        },
        sort_keys=True,
    ),
    encoding="utf-8",
)

if behavior == "timeout":
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
        ]
    )
    (root / "child.pid").write_text(str(child.pid), encoding="utf-8")
    time.sleep(60)
    raise SystemExit(0)
if behavior == "orphan":
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
        ]
    )
    (root / "child.pid").write_text(str(child.pid), encoding="utf-8")

if behavior == "nonzero":
    print("synthetic provider failure", file=sys.stderr, flush=True)
    raise SystemExit(7)

output_index = sys.argv.index("-o") + 1
output_path = pathlib.Path(sys.argv[output_index])
if behavior == "empty":
    output_path.write_bytes(b"")
elif behavior == "oversized-report":
    output_path.write_bytes(b"x" * (1024 * 1024 + 1))
elif "raw_report" in config:
    output_path.write_text(config["raw_report"], encoding="utf-8")
elif behavior != "empty":
    output_path.write_text(
        json.dumps(config["report"], sort_keys=True),
        encoding="utf-8",
    )
if behavior == "mutate-executable":
    with pathlib.Path(__file__).open("a", encoding="utf-8") as handle:
        handle.write("\\n# changed during invocation\\n")

print(json.dumps({"type": "turn.started"}), flush=True)
if behavior == "invalid-event":
    print("not-json", flush=True)
if behavior == "oversized-event":
    print("x" * (2 * 1024 * 1024 + 65537), flush=True)
if behavior == "tool":
    print(
        json.dumps(
            {
                "type": "item.completed",
                "item": {"id": "tool-1", "type": "command_execution"},
            }
        ),
        flush=True,
    )
if behavior == "unknown-item":
    print(
        json.dumps(
            {
                "type": "item.completed",
                "item": {"id": "unknown-1", "type": "future_capability"},
            }
        ),
        flush=True,
    )
if behavior == "cli-notice":
    print(
        json.dumps(
            {
                "type": "item.completed",
                "item": {"type": "error", "message": "synthetic CLI notice"},
            }
        ),
        flush=True,
    )
if behavior != "no-terminal":
    usage = {
        "input_tokens": 100,
        "cached_input_tokens": 20,
        "output_tokens": 30,
    }
    if behavior == "invalid-usage":
        usage["output_tokens"] = "not-an-integer"
    print(json.dumps({"type": "turn.completed", "usage": usage}), flush=True)
raise SystemExit(0)
"""

    def write_fake_config(
        self,
        behavior: str,
        *,
        report: dict[str, Any] | None = None,
        raw_report: str | None = None,
    ) -> None:
        config: dict[str, Any] = {
            "behavior": behavior,
            "report": report if report is not None else self.valid_report(),
        }
        if raw_report is not None:
            config["raw_report"] = raw_report
        (self.fake_dir / "fake-config.json").write_text(
            json.dumps(config), encoding="utf-8"
        )
        for name in ("invocation.json", "child.pid"):
            path = self.fake_dir / name
            if path.exists():
                path.unlink()

    def request_value(self, **overrides: Any) -> dict[str, Any]:
        value: dict[str, Any] = {
            "schema_version": 1,
            "run_id": "VR-test-sealed-review-attempt1",
            "risk": "R2",
            "comparison": {
                "base_sha": self.base,
                "head_sha": self.head,
                "merge_base_sha": self.merge_base,
                "complete_comparison": True,
                "changed_files": ["sample.txt"],
            },
            "review": {
                "adapter": "codex",
                "model": "gpt-5.6-sol",
                "reasoning_effort": "high",
                "timeout_seconds": 5,
                "max_diagnostic_bytes": 4096,
            },
            "data_scope": {
                "classification": "synthetic",
                "description": "Synthetic unit-test comparison only.",
                "authorization_reference": "Issue #9 test contract",
            },
            "prompt": PROMPT,
            "prompt_sha256": hashlib.sha256(PROMPT.encode("utf-8")).hexdigest(),
        }
        for key, item in overrides.items():
            value[key] = item
        return value

    def invoke(
        self,
        *,
        request: dict[str, Any] | None = None,
        request_path: Path | None = None,
        report_path: Path | None = None,
        receipt_path: Path | None = None,
        timeout: int = 15,
        environment: dict[str, str] | None = None,
        egress: str | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], Path, Path, Path]:
        request_path = request_path or self.artifacts / "request.json"
        report_path = report_path or self.artifacts / "report.json"
        receipt_path = receipt_path or self.artifacts / "receipt.json"
        request_path.write_text(
            json.dumps(request or self.request_value(), sort_keys=True),
            encoding="utf-8",
        )
        runner_environment = dict(os.environ)
        for name in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
            runner_environment.pop(name, None)
            runner_environment.pop(name.lower(), None)
        if environment is not None:
            runner_environment.update(environment)
        environment = runner_environment
        environment.update(
            {
                "GH_TOKEN": "MUST-NOT-REACH-CHILD",
                "OPENAI_API_KEY": "MUST-NOT-REACH-CHILD",
                "DEEPSEEK_API_KEY": "MUST-NOT-REACH-CHILD",
                "AWS_SECRET_ACCESS_KEY": "MUST-NOT-REACH-CHILD",
                "UNRELATED_SECRET_SENTINEL": "MUST-NOT-REACH-CHILD",
            }
        )
        command = [
            sys.executable,
            str(RUNNER),
            "--repo",
            str(self.repo),
            "--request",
            str(request_path),
            "--report",
            str(report_path),
            "--receipt",
            str(receipt_path),
            "--codex-bin",
            str(self.fake_codex),
        ]
        if egress is not None:
            command.extend(["--egress", egress])
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            env=environment,
            timeout=timeout,
        )
        return completed, request_path, report_path, receipt_path

    def load_receipt(self, path: Path) -> dict[str, Any]:
        return json.loads(path.read_text(encoding="utf-8"))

    def test_contract_schemas_are_valid_json_objects(self) -> None:
        for path in (REQUEST_SCHEMA, OUTPUT_SCHEMA, RECEIPT_SCHEMA):
            value = json.loads(path.read_text(encoding="utf-8"))
            self.assertIsInstance(value, dict)
            self.assertEqual(value["type"], "object")
            self.assertFalse(value["additionalProperties"])

    def test_completed_run_seals_prompt_environment_and_receipt(self) -> None:
        completed, request_path, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["verdict"], "findings")
        receipt_text = receipt_path.read_text(encoding="utf-8")
        receipt = json.loads(receipt_text)
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["risk"], "R2")
        self.assertEqual(receipt["adapter"]["egress_mode"], "platform_api")
        self.assertEqual(receipt["adapter"]["provider"], "sealed_openai")
        self.assertEqual(receipt["adapter"]["base_url"], "https://api.openai.com/v1")
        self.assertEqual(
            receipt["boundaries"]["provider_retry_control"], "config_forced_zero"
        )
        self.assertEqual(receipt["execution"]["adapter_invocation_count"], 1)
        self.assertEqual(receipt["boundaries"]["runner_retries"], 0)
        self.assertEqual(receipt["boundaries"]["provider_http_max_retries"], 0)
        self.assertEqual(receipt["boundaries"]["provider_stream_max_retries"], 0)
        self.assertEqual(
            receipt["boundaries"]["provider_request_count_visibility"],
            "not_exposed_by_codex_cli",
        )
        self.assertTrue(receipt["execution"]["terminal_completed"])
        self.assertEqual(
            receipt["boundaries"]["tool_catalog_visibility"],
            "not_exposed_by_codex_cli",
        )
        self.assertEqual(receipt["boundaries"]["observed_tool_calls"], 0)
        self.assertEqual(receipt["boundaries"]["observed_unknown_items"], 0)
        self.assertEqual(
            receipt["boundaries"]["network"],
            {
                "egress": "direct",
                "proxy_scheme": None,
                "proxy_host": None,
                "proxy_port": None,
            },
        )
        self.assertEqual(receipt["usage"]["token_visibility"], "terminal_event")
        self.assertEqual(receipt["usage"]["input_tokens"], 100)
        self.assertEqual(receipt["usage"]["cached_input_tokens"], 20)
        self.assertEqual(receipt["usage"]["output_tokens"], 30)
        self.assertEqual(
            receipt["usage"]["cost_visibility"],
            "not_exposed_by_codex_cli",
        )
        self.assertIsNone(receipt["usage"]["cost_value"])
        self.assertEqual(
            receipt["input"]["prompt_sha256"],
            hashlib.sha256(PROMPT.encode()).hexdigest(),
        )
        self.assertEqual(
            receipt["input"]["request_sha256"],
            hashlib.sha256(request_path.read_bytes()).hexdigest(),
        )
        self.assertEqual(
            receipt["result"]["report_sha256"],
            hashlib.sha256(report_path.read_bytes()).hexdigest(),
        )
        self.assertEqual(
            receipt["result"]["report_bytes"],
            len(report_path.read_bytes()),
        )
        self.assertNotIn(PROMPT, receipt_text)
        self.assertNotIn(PROMPT, completed.stdout)
        self.assertNotIn(PROMPT, completed.stderr)

        invocation = json.loads(
            (self.fake_dir / "invocation.json").read_text(encoding="utf-8")
        )
        self.assertEqual(invocation["stdin"], PROMPT)
        self.assertNotIn(PROMPT, invocation["argv"])
        self.assertIn("--ignore-user-config", invocation["argv"])
        self.assertIn("--ephemeral", invocation["argv"])
        self.assertIn("--strict-config", invocation["argv"])
        self.assertIn(
            'model_providers.sealed_openai.base_url="https://api.openai.com/v1"',
            invocation["argv"],
        )
        self.assertIn(
            "model_providers.sealed_openai.request_max_retries=0",
            invocation["argv"],
        )
        self.assertIn(
            "model_providers.sealed_openai.stream_max_retries=0",
            invocation["argv"],
        )
        self.assertIn(
            "model_providers.sealed_openai.capabilities.external_web_access=false",
            invocation["argv"],
        )
        self.assertIn(
            'model_providers.sealed_openai.capabilities.remote_compaction="unsupported"',
            invocation["argv"],
        )
        self.assertIn(
            "model_providers.sealed_openai.supports_websockets=false",
            invocation["argv"],
        )
        schema_arg = invocation["argv"][invocation["argv"].index("--output-schema") + 1]
        self.assertNotEqual(schema_arg, str(OUTPUT_SCHEMA))
        for feature in (
            "apps",
            "plugins",
            "memories",
            "multi_agent",
            "goals",
            "hooks",
            "shell_tool",
            "sleep_tool",
            "system_proxy_fallback",
            "unified_exec",
            "unbounded_connection_retries",
            "view_image",
            "workspace_dependencies",
        ):
            pairs = list(zip(invocation["argv"], invocation["argv"][1:]))
            self.assertIn(("--disable", feature), pairs)
        disabled_pairs = [
            item
            for item in zip(invocation["argv"], invocation["argv"][1:])
            if item[0] == "--disable"
        ]
        self.assertEqual(
            [item[1] for item in disabled_pairs],
            receipt["boundaries"]["disabled_features"],
        )
        child_environment = invocation["environment"]
        for name in (
            "GH_TOKEN",
            "OPENAI_API_KEY",
            "DEEPSEEK_API_KEY",
            "AWS_SECRET_ACCESS_KEY",
            "UNRELATED_SECRET_SENTINEL",
        ):
            self.assertNotIn(name, child_environment)
        # macOS inserts this harmless CoreFoundation locale key after exec; it
        # was not forwarded by the runner and is not a credential-bearing key.
        observed_forwarded = set(child_environment) - {"__CF_USER_TEXT_ENCODING"}
        self.assertEqual(
            observed_forwarded,
            set(receipt["boundaries"]["forwarded_environment"]),
        )

    def test_chatgpt_backend_egress_uses_codex_authentication(self) -> None:
        completed, _, report_path, receipt_path = self.invoke(egress="chatgpt_backend")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["verdict"], "findings")
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["adapter"]["egress_mode"], "chatgpt_backend")
        self.assertEqual(receipt["adapter"]["provider"], "openai")
        self.assertIsNone(receipt["adapter"]["base_url"])
        self.assertEqual(
            receipt["boundaries"]["provider_retry_control"],
            "not_overridable_by_runner",
        )
        self.assertIsNone(receipt["boundaries"]["provider_http_max_retries"])
        self.assertIsNone(receipt["boundaries"]["provider_stream_max_retries"])
        invocation = json.loads(
            (self.fake_dir / "invocation.json").read_text(encoding="utf-8")
        )
        joined = " ".join(invocation["argv"])
        self.assertNotIn("sealed_openai", joined)
        self.assertNotIn("model_provider=", joined)
        self.assertIn("--ignore-user-config", invocation["argv"])
        self.assertIn("--ephemeral", invocation["argv"])
        self.assertIn("--strict-config", invocation["argv"])

    def test_loopback_proxy_is_forwarded_and_recorded(self) -> None:
        completed, _, _, receipt_path = self.invoke(
            environment={"HTTPS_PROXY": "http://127.0.0.1:10077/"},
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(
            receipt["boundaries"]["network"],
            {
                "egress": "loopback_proxy",
                "proxy_scheme": "http",
                "proxy_host": "127.0.0.1",
                "proxy_port": 10077,
            },
        )
        self.assertIn("HTTPS_PROXY", receipt["boundaries"]["forwarded_environment"])
        invocation = json.loads(
            (self.fake_dir / "invocation.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            invocation["environment"]["HTTPS_PROXY"],
            "http://127.0.0.1:10077",
        )

    def test_lowercase_loopback_proxy_is_normalized(self) -> None:
        completed, _, _, receipt_path = self.invoke(
            environment={"https_proxy": "http://localhost:8118"},
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(
            receipt["boundaries"]["network"],
            {
                "egress": "loopback_proxy",
                "proxy_scheme": "http",
                "proxy_host": "localhost",
                "proxy_port": 8118,
            },
        )
        self.assertIn("HTTPS_PROXY", receipt["boundaries"]["forwarded_environment"])

    def test_non_loopback_proxy_is_rejected_before_spawn(self) -> None:
        completed, _, _, receipt_path = self.invoke(
            environment={"HTTPS_PROXY": "http://proxy.example.invalid:8080"},
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("must point at a loopback proxy", completed.stderr)
        self.assertFalse((self.fake_dir / "invocation.json").exists())
        self.assertFalse(receipt_path.exists())

    def test_proxy_credentials_are_rejected_before_spawn(self) -> None:
        completed, _, _, receipt_path = self.invoke(
            environment={"HTTPS_PROXY": "http://user:secret@127.0.0.1:10077"},
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("must not contain proxy credentials", completed.stderr)
        self.assertFalse((self.fake_dir / "invocation.json").exists())
        self.assertFalse(receipt_path.exists())

    def test_incomplete_comparison_is_rejected_before_spawn(self) -> None:
        request = self.request_value()
        request["comparison"]["complete_comparison"] = False
        completed, _, report_path, receipt_path = self.invoke(request=request)
        self.assertEqual(completed.returncode, 2)
        self.assertIn("comparison.complete_comparison must be true", completed.stderr)
        self.assertFalse((self.fake_dir / "invocation.json").exists())
        self.assertFalse(report_path.exists())
        self.assertFalse(receipt_path.exists())

    def test_changed_file_drift_is_rejected_before_spawn(self) -> None:
        request = self.request_value()
        request["comparison"]["changed_files"] = ["other.txt"]
        completed, _, _, receipt_path = self.invoke(request=request)
        self.assertEqual(completed.returncode, 2)
        self.assertIn("does not match the Git comparison", completed.stderr)
        self.assertFalse((self.fake_dir / "invocation.json").exists())
        self.assertFalse(receipt_path.exists())

    def test_existing_report_is_rejected_without_provider_call(self) -> None:
        report_path = self.artifacts / "already-exists.json"
        report_path.write_text("do not overwrite", encoding="utf-8")
        completed, _, _, receipt_path = self.invoke(report_path=report_path)
        self.assertEqual(completed.returncode, 2)
        self.assertIn("refusing to overwrite existing report", completed.stderr)
        self.assertEqual(report_path.read_text(encoding="utf-8"), "do not overwrite")
        self.assertFalse((self.fake_dir / "invocation.json").exists())
        self.assertFalse(receipt_path.exists())

    def test_existing_receipt_is_rejected_without_provider_call(self) -> None:
        receipt_path = self.artifacts / "already-exists-receipt.json"
        receipt_path.write_text("do not overwrite", encoding="utf-8")
        completed, _, report_path, _ = self.invoke(receipt_path=receipt_path)
        self.assertEqual(completed.returncode, 2)
        self.assertIn("refusing to overwrite existing receipt", completed.stderr)
        self.assertEqual(receipt_path.read_text(encoding="utf-8"), "do not overwrite")
        self.assertFalse((self.fake_dir / "invocation.json").exists())
        self.assertFalse(report_path.exists())

    def test_checkout_paths_are_rejected_without_provider_call(self) -> None:
        completed, _, report_path, receipt_path = self.invoke(
            request_path=self.repo / "request.json"
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("request path must be outside the checkout", completed.stderr)
        self.assertFalse((self.fake_dir / "invocation.json").exists())
        self.assertFalse(report_path.exists())
        self.assertFalse(receipt_path.exists())

    def test_missing_terminal_event_is_unavailable(self) -> None:
        self.write_fake_config("no-terminal")
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 69, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "unavailable")
        self.assertEqual(
            receipt["result"]["diagnostic_code"], "missing_terminal_completed"
        )
        self.assertFalse(report_path.exists())

    def test_nonzero_provider_exit_is_unavailable(self) -> None:
        self.write_fake_config("nonzero")
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 69, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "unavailable")
        self.assertEqual(receipt["execution"]["exit_code"], 7)
        self.assertEqual(receipt["result"]["diagnostic_code"], "provider_exit_nonzero")
        self.assertFalse(report_path.exists())

    def test_malformed_model_output_is_failed_and_not_delivered(self) -> None:
        self.write_fake_config("success", raw_report="{")
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["result"]["diagnostic_code"], "invalid_report")
        self.assertFalse(receipt["result"]["report_written"])
        self.assertIsNone(receipt["result"]["report_sha256"])
        self.assertEqual(receipt["result"]["report_bytes"], 0)
        self.assertFalse(report_path.exists())

    def test_finding_budget_is_enforced(self) -> None:
        report = self.valid_report()
        report["findings"] = report["findings"] * 6
        self.write_fake_config("success", report=report)
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["result"]["diagnostic_code"], "invalid_report")
        self.assertFalse(report_path.exists())

    def test_empty_model_output_is_failed_and_not_delivered(self) -> None:
        self.write_fake_config("empty")
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["result"]["diagnostic_code"], "empty_report")
        self.assertFalse(report_path.exists())

    def test_oversized_model_output_is_failed_and_not_delivered(self) -> None:
        self.write_fake_config("oversized-report")
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["result"]["diagnostic_code"], "oversized_report")
        self.assertIsNone(receipt["result"]["report_sha256"])
        self.assertEqual(receipt["result"]["report_bytes"], 0)
        self.assertFalse(report_path.exists())

    def test_executable_change_during_run_invalidates_result(self) -> None:
        self.write_fake_config("mutate-executable")
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(
            receipt["result"]["diagnostic_code"],
            "executable_changed_during_run",
        )
        self.assertFalse(report_path.exists())

    def test_observed_tool_call_is_failed(self) -> None:
        self.write_fake_config("tool")
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(
            receipt["result"]["diagnostic_code"], "model_tool_call_observed"
        )
        self.assertEqual(receipt["boundaries"]["observed_tool_calls"], 1)
        self.assertFalse(report_path.exists())

    def test_unknown_model_item_fails_closed(self) -> None:
        self.write_fake_config("unknown-item")
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(
            receipt["result"]["diagnostic_code"],
            "unknown_model_item_observed",
        )
        self.assertEqual(receipt["boundaries"]["observed_unknown_items"], 1)
        self.assertFalse(report_path.exists())

    def test_cli_notice_is_counted_without_failing_the_run(self) -> None:
        self.write_fake_config("cli-notice")
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["boundaries"]["observed_cli_notices"], 1)
        self.assertEqual(receipt["boundaries"]["observed_unknown_items"], 0)
        self.assertEqual(receipt["boundaries"]["observed_tool_calls"], 0)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["verdict"], "findings")

    def test_invalid_jsonl_event_is_failed(self) -> None:
        self.write_fake_config("invalid-event")
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(
            receipt["result"]["diagnostic_code"], "diagnostic_stream_error"
        )
        self.assertEqual(
            receipt["execution"]["event_parse_error"], "invalid_jsonl_event"
        )
        self.assertFalse(report_path.exists())

    def test_invalid_terminal_usage_is_failed(self) -> None:
        self.write_fake_config("invalid-usage")
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(
            receipt["result"]["diagnostic_code"], "diagnostic_stream_error"
        )
        self.assertEqual(
            receipt["execution"]["event_parse_error"],
            "invalid_terminal_usage",
        )
        self.assertFalse(report_path.exists())

    def test_oversized_jsonl_event_is_bounded_and_failed(self) -> None:
        self.write_fake_config("oversized-event")
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(
            receipt["result"]["diagnostic_code"], "diagnostic_stream_error"
        )
        self.assertEqual(
            receipt["execution"]["event_parse_error"], "event_line_too_long"
        )
        self.assertTrue(receipt["execution"]["stdout"]["truncated"])
        self.assertFalse(report_path.exists())

    def test_reviewer_abstention_is_unavailable_but_preserved(self) -> None:
        self.write_fake_config("success", report=self.valid_report("unavailable"))
        completed, _, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 69, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "unavailable")
        self.assertEqual(receipt["result"]["verdict"], "unavailable")
        self.assertEqual(receipt["result"]["diagnostic_code"], "reviewer_abstained")
        self.assertTrue(report_path.exists())

    def test_timeout_kills_process_group_and_records_evidence(self) -> None:
        self.write_fake_config("timeout")
        request = self.request_value()
        request["review"]["timeout_seconds"] = 1
        completed, _, report_path, receipt_path = self.invoke(
            request=request, timeout=12
        )
        self.assertEqual(completed.returncode, 124, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "timed_out")
        self.assertEqual(receipt["result"]["diagnostic_code"], "provider_timeout")
        self.assertIn(
            receipt["execution"]["termination_signal"], {"SIGTERM", "SIGKILL"}
        )
        self.assertFalse(report_path.exists())
        child_pid = int((self.fake_dir / "child.pid").read_text(encoding="utf-8"))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.fail("timed-out provider descendant remained alive")

    def test_large_prompt_cannot_block_timeout_before_process_wait(self) -> None:
        self.write_fake_config("no-read")
        request = self.request_value()
        request["prompt"] = "x" * (2 * 1024 * 1024)
        request["prompt_sha256"] = hashlib.sha256(
            request["prompt"].encode("utf-8")
        ).hexdigest()
        request["review"]["timeout_seconds"] = 1
        started = time.monotonic()
        completed, _, report_path, receipt_path = self.invoke(
            request=request,
            timeout=12,
        )
        elapsed = time.monotonic() - started
        self.assertEqual(completed.returncode, 124, completed.stderr)
        self.assertLess(elapsed, 8)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "timed_out")
        self.assertEqual(receipt["execution"]["adapter_invocation_count"], 1)
        self.assertFalse(report_path.exists())

    def test_normal_parent_exit_with_open_descendant_pipe_fails_and_cleans_group(
        self,
    ) -> None:
        self.write_fake_config("orphan")
        completed, _, report_path, receipt_path = self.invoke(timeout=12)
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = self.load_receipt(receipt_path)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(
            receipt["result"]["diagnostic_code"], "orphaned_descendant_cleanup"
        )
        self.assertTrue(receipt["execution"]["descendant_cleanup"])
        self.assertFalse(report_path.exists())
        child_pid = int((self.fake_dir / "child.pid").read_text(encoding="utf-8"))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.fail("normal-exit provider descendant remained alive")


class DshSealedReviewRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="dsh-sealed-tests-")
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.artifacts = self.root / "artifacts"
        self.fake_dir = self.root / "fake"
        self.repo.mkdir()
        self.artifacts.mkdir()
        self.fake_dir.mkdir()
        run(["git", "init", "-q", str(self.repo)])
        run(["git", "config", "user.name", "DSH Review Test"], cwd=self.repo)
        run(
            ["git", "config", "user.email", "dsh-review@example.invalid"],
            cwd=self.repo,
        )
        (self.repo / "sample.txt").write_text("before\n", encoding="utf-8")
        run(["git", "add", "sample.txt"], cwd=self.repo)
        run(["git", "commit", "-q", "-m", "base"], cwd=self.repo)
        self.base = run(["git", "rev-parse", "HEAD"], cwd=self.repo).stdout.strip()
        (self.repo / "sample.txt").write_text("after\n", encoding="utf-8")
        run(["git", "add", "sample.txt"], cwd=self.repo)
        run(["git", "commit", "-q", "-m", "head"], cwd=self.repo)
        self.head = run(["git", "rev-parse", "HEAD"], cwd=self.repo).stdout.strip()
        self.merge_base = run(
            ["git", "merge-base", self.base, self.head], cwd=self.repo
        ).stdout.strip()
        self.fake_dsh = self.fake_dir / "fake-dsh"
        self.fake_dsh.write_text(self.fake_dsh_source(), encoding="utf-8")
        self.fake_dsh.chmod(0o755)
        self.write_fake_config("success")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    @staticmethod
    def valid_report() -> dict[str, Any]:
        return {
            "schema_version": 1,
            "verdict": "findings",
            "findings": [
                {
                    "priority": "P2",
                    "title": "Synthetic DSH regression",
                    "file": "sample.txt",
                    "line": 1,
                    "evidence": "The synthetic value changed.",
                    "impact": "The fixture contract no longer holds.",
                    "correction": "Restore the expected synthetic value.",
                }
            ],
            "coverage": ["synthetic DSH comparison"],
            "remaining_uncertainty": ["provider transport is simulated"],
            "reason": "Synthetic DSH Review completed.",
        }

    @staticmethod
    def fake_dsh_source() -> str:
        return """#!/usr/bin/env python3
import json
import os
import pathlib
import signal
import subprocess
import sys
import time

root = pathlib.Path(__file__).resolve().parent
config = json.loads((root / "fake-config.json").read_text(encoding="utf-8"))
behavior = config["behavior"]
contract = json.loads(
    pathlib.Path(config["composition_contract"]).read_text(encoding="utf-8")
)
max_tokens = contract["max_tokens"]
if sys.argv[1:] == ["--version"]:
    print(config.get("version", contract["dsh_version"]))
    raise SystemExit(0)

patches = [
    pathlib.Path(sys.argv[index + 1])
    for index, value in enumerate(sys.argv[:-1])
    if value == "--patch"
]
if "--dump-config" in sys.argv:
    runtime_text = patches[-1].read_text(encoding="utf-8")
    root_lines = [
        line.strip() for line in runtime_text.splitlines()
        if line.strip().startswith("root:")
    ]
    session_root = json.loads(root_lines[0].split(":", 1)[1].strip())
    storage_root = json.loads(root_lines[1].split(":", 1)[1].strip())
    composition = pathlib.Path(config["composition_lock"]).read_text(
        encoding="utf-8"
    )
    composition = composition.replace("<SEALED_OVERLAY>", str(patches[0]))
    composition = composition.replace("<RUNTIME_PATCH>", str(patches[-1]))
    composition = composition.replace("<SESSION_ROOT>", session_root)
    composition = composition.replace("<STORAGE_ROOT>", storage_root)
    if behavior == "composition-drift":
        composition = composition.replace("maxRetries: 0", "maxRetries: 2")
    sys.stdout.write(composition)
    raise SystemExit(0)

prompt = sys.stdin.read()
runtime_text = patches[-1].read_text(encoding="utf-8")
root_lines = [
    line.strip() for line in runtime_text.splitlines()
    if line.strip().startswith("root:")
]
session_root = pathlib.Path(json.loads(root_lines[0].split(":", 1)[1].strip()))
storage_root = pathlib.Path(json.loads(root_lines[1].split(":", 1)[1].strip()))
session_id = (
    "../outside"
    if behavior == "unsafe-session-id"
    else "session-dsh-sealed-fixture"
)
(root / "invocation.json").write_text(
    json.dumps(
        {
            "argv": sys.argv[1:],
            "stdin": prompt,
            "environment": dict(os.environ),
            "runtime_patch": runtime_text,
            "session_root": str(session_root),
            "storage_root": str(storage_root),
        },
        sort_keys=True,
    ),
    encoding="utf-8",
)

header = {
    "config": {
        "provider": "deepseek-official",
        "model": "deepseek-flash",
        "maxTokens": max_tokens,
        "reasoningEffort": "low",
    },
    "adapterDefaults": {},
}
if behavior == "tool-header":
    header["tools"] = [{"name": "synthetic_tool"}]
policy = "ask" if behavior == "approval-drift" else "never"
terminal_kind = (
    "error"
    if behavior in {"durable-error", "provider-401", "stream-error"}
    else "completed"
)
session_events = [
    {"type": "session", "data": {"id": session_id}},
    {"type": "permission/preset", "data": {"preset": "read-only"}},
    {"type": "sandbox/mode", "data": {"mode": "read-only"}},
    {"type": "approval/policy", "data": {"policy": policy}},
    {"type": "turn/start", "data": {"turn": 1}},
    {"type": "step/start", "data": {"turn": 1, "step": 1}},
    {"type": "system/message", "data": {}},
    {"type": "user/message", "data": {}},
    {"type": "request/header", "data": {"header": header}},
    {"type": "request/context", "data": {}},
    {
        "type": "assistant/message",
        "data": {
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "synthetic"}],
            }
        },
    },
    {"type": "step/end", "data": {"turn": 1, "step": 1}},
]
if behavior == "retry-event":
    session_events.append({"type": "llm/retry", "data": {"attempt": 2}})
attempt_streams = {
    "attempt-clean": [
        {"type": "chunk", "time": 1, "chunk": {"type": "finish", "reason": {"kind": "error"}}}
    ],
    "attempt-text": [
        {"type": "text-chunks", "time0": 1, "index": 0, "dt": [], "texts": ["partial"]}
    ],
    "attempt-tool": [
        {
            "type": "chunk",
            "time": 1,
            "chunk": {
                "type": "tool-call-delta",
                "index": 0,
                "id": "tool-1",
                "name": "synthetic_tool",
                "argumentsDelta": "{}",
            },
        }
    ],
}
if behavior in attempt_streams:
    for index, event in enumerate(session_events):
        if event["type"] == "step/end":
            session_events.insert(
                index,
                {
                    "type": "assistant/attempt",
                    "data": {"turn": 1, "step": 1, "stream": attempt_streams[behavior]},
                },
            )
            break
if behavior not in {"timeout", "stopped"}:
    session_events.append(
        {"type": "turn/end", "data": {"reason": {"kind": terminal_kind}}}
    )
session_dir = session_root / "fixture" / session_id
if behavior == "session-parent-symlink":
    outside_session = root / "outside-session"
    outside_session.mkdir()
    session_dir.parent.mkdir(parents=True)
    session_dir.symlink_to(outside_session, target_is_directory=True)
else:
    session_dir.mkdir(parents=True)
session_path = session_dir / "session.v4.jsonl"
session_path.write_text(
    "".join(json.dumps(event, sort_keys=True) + "\\n" for event in session_events),
    encoding="utf-8",
)

print(json.dumps({"type": "session", "sessionId": session_id, "cwd": "/tmp"}), flush=True)
print(json.dumps({"type": "status", "phase": "turn_start", "turn": 1}), flush=True)
print(json.dumps({"type": "status", "phase": "step_start", "turn": 1, "step": 1}), flush=True)
if behavior == "timeout":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    (root / "child.pid").write_text(str(child.pid), encoding="utf-8")
    time.sleep(60)
    raise SystemExit(0)
if behavior == "stopped":
    os.kill(os.getpid(), signal.SIGSTOP)
    raise SystemExit(0)
if behavior == "orphan":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    (root / "child.pid").write_text(str(child.pid), encoding="utf-8")
if behavior == "stream-error":
    print(json.dumps({"type": "error", "message": "synthetic driver failure"}), flush=True)
    raise SystemExit(1)
print(json.dumps({"type": "thinking", "text": "synthetic reasoning"}), flush=True)
if behavior != "reasoning-only":
    print(json.dumps({"type": "text", "text": json.dumps(config["report"])}), flush=True)
print(
    json.dumps(
        {
            "type": "status",
            "phase": "step_end",
            "turn": 1,
            "step": 1,
            "usage": {
                "inputTokens": 110,
                "cacheReadTokens": 25,
                "outputTokens": 35,
                "cacheWriteTokens": 0,
                "totalTokens": 170,
            },
        }
    ),
    flush=True,
)
print(
    json.dumps(
        {
            "type": "status",
            "phase": "turn_end",
            "turn": 1,
            "reason": {
                "kind": "error" if behavior == "provider-401" else "completed"
            },
        }
    ),
    flush=True,
)
if behavior in {"empty-final", "reasoning-only", "provider-401"}:
    final_text = ""
elif behavior == "corrupt-output":
    final_text = "{"
else:
    final_text = json.dumps(config["report"])
print(json.dumps({"type": "final", "text": final_text}), flush=True)
raise SystemExit(7 if behavior == "provider-401" else 0)
"""

    def write_fake_config(self, behavior: str, *, version: str | None = None) -> None:
        value: dict[str, Any] = {
            "behavior": behavior,
            "report": self.valid_report(),
            "composition_contract": str(
                ROOT / ".agents/review/dsh/composition_contract.json"
            ),
            "composition_lock": str(
                ROOT / ".agents/review/dsh/composition.lock.yml"
            ),
        }
        if version is not None:
            value["version"] = version
        (self.fake_dir / "fake-config.json").write_text(
            json.dumps(value), encoding="utf-8"
        )
        for name in ("invocation.json", "child.pid"):
            path = self.fake_dir / name
            if path.exists():
                path.unlink()

    def request_value(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "run_id": "VR-test-dsh-sealed-attempt1",
            "risk": "R2",
            "comparison": {
                "base_sha": self.base,
                "head_sha": self.head,
                "merge_base_sha": self.merge_base,
                "complete_comparison": True,
                "changed_files": ["sample.txt"],
            },
            "review": {
                "adapter": "dsh",
                "model": "deepseek-flash",
                "reasoning_effort": "low",
                "timeout_seconds": 5,
                "max_diagnostic_bytes": 4096,
            },
            "data_scope": {
                "classification": "synthetic",
                "description": "Synthetic DSH unit-test comparison only.",
                "authorization_reference": "Issue #17 test contract",
            },
            "prompt": PROMPT,
            "prompt_sha256": hashlib.sha256(PROMPT.encode("utf-8")).hexdigest(),
        }

    def invoke(
        self,
        *,
        request: dict[str, Any] | None = None,
        timeout: int = 15,
        extra_environment: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
        request_path = self.artifacts / "request.json"
        report_path = self.artifacts / "report.json"
        receipt_path = self.artifacts / "receipt.json"
        request_path.write_text(
            json.dumps(request or self.request_value(), sort_keys=True),
            encoding="utf-8",
        )
        environment = dict(os.environ)
        environment.update(
            {
                "GH_TOKEN": "MUST-NOT-REACH-CHILD",
                "OPENAI_API_KEY": "MUST-NOT-REACH-CHILD",
                "DEEPSEEK_API_KEY": "MUST-NOT-REACH-CHILD",
                "AWS_SECRET_ACCESS_KEY": "MUST-NOT-REACH-CHILD",
                "UNRELATED_SECRET_SENTINEL": "MUST-NOT-REACH-CHILD",
            }
        )
        if extra_environment is not None:
            environment.update(extra_environment)
        completed = subprocess.run(
            [
                sys.executable,
                str(RUNNER),
                "--repo",
                str(self.repo),
                "--request",
                str(request_path),
                "--report",
                str(report_path),
                "--receipt",
                str(receipt_path),
                "--dsh-bin",
                str(self.fake_dsh),
            ],
            check=False,
            capture_output=True,
            text=True,
            env=environment,
            timeout=timeout,
        )
        return completed, report_path, receipt_path

    def test_dsh_completed_run_has_composition_and_session_evidence(self) -> None:
        completed, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(report_path.is_file())
        receipt_text = receipt_path.read_text(encoding="utf-8")
        receipt = json.loads(receipt_text)
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["adapter"]["name"], "dsh")
        self.assertEqual(
            receipt["adapter"]["tool_version"],
            json.loads(COMPOSITION_CONTRACT.read_text(encoding="utf-8"))["dsh_version"],
        )
        self.assertEqual(receipt["adapter"]["provider"], "deepseek-official")
        self.assertTrue(receipt["adapter"]["generic_storage_isolated"])
        self.assertEqual(
            receipt["boundaries"]["provider_request_count_visibility"],
            "session_request_header",
        )
        self.assertEqual(
            receipt["boundaries"]["tool_catalog_visibility"],
            "session_request_header",
        )
        self.assertEqual(receipt["boundaries"]["observed_tool_calls"], 0)
        self.assertEqual(receipt["boundaries"]["observed_unknown_items"], 0)
        self.assertEqual(receipt["execution"]["request_header_count"], 1)
        self.assertTrue(receipt["execution"]["process_group_verified"])
        self.assertFalse(receipt["execution"]["process_group_remaining"])
        self.assertEqual(receipt["execution"]["observed_retry_events"], 0)
        self.assertEqual(receipt["execution"]["durable_terminal_kind"], "completed")
        self.assertIsNone(receipt["execution"]["session_audit_error"])
        self.assertRegex(receipt["execution"]["session_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(receipt["usage"]["input_tokens"], 110)
        self.assertEqual(receipt["usage"]["cached_input_tokens"], 25)
        self.assertEqual(receipt["usage"]["output_tokens"], 35)
        self.assertEqual(
            receipt["usage"]["cost_visibility"], "not_exposed_by_dsh_cli"
        )
        self.assertNotIn(PROMPT, receipt_text)

        invocation = json.loads(
            (self.fake_dir / "invocation.json").read_text(encoding="utf-8")
        )
        self.assertEqual(invocation["stdin"], PROMPT)
        self.assertNotIn(PROMPT, invocation["argv"])
        self.assertIn("--profile", invocation["argv"])
        self.assertIn("headless", invocation["argv"])
        self.assertIn("Groundwork sealed Reviewer", invocation["runtime_patch"])
        self.assertIn("compression: none", invocation["runtime_patch"])
        self.assertFalse(Path(invocation["session_root"]).exists())
        self.assertFalse(Path(invocation["storage_root"]).exists())
        child_environment = invocation["environment"]
        for name in (
            "GH_TOKEN",
            "OPENAI_API_KEY",
            "DEEPSEEK_API_KEY",
            "AWS_SECRET_ACCESS_KEY",
            "UNRELATED_SECRET_SENTINEL",
        ):
            self.assertNotIn(name, child_environment)
        self.assertEqual(child_environment["DSH_PERMISSION_MODE"], "read-only")
        self.assertEqual(child_environment["DSH_TELEMETRY_MODE"], "DISABLED")

    def test_dsh_version_drift_is_rejected_before_review(self) -> None:
        self.write_fake_config("success", version="0.2.2-rc.2")
        completed, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 2)
        self.assertIn("unsupported DSH version", completed.stderr)
        self.assertFalse((self.fake_dir / "invocation.json").exists())
        self.assertFalse(report_path.exists())
        self.assertFalse(receipt_path.exists())

    @unittest.skip("Groundwork v1.0: I2a is unqualified; the DSH baseline does not pin this composition. Re-qualification is a tracked follow-up (owner decision 2026-12-03).")
    def test_dsh_private_repository_data_is_allowed_after_qualification(self) -> None:
        request = self.request_value()
        request["data_scope"]["classification"] = "private-repository"
        request["data_scope"]["description"] = "Synthetic stand-in for private data."
        completed, report_path, receipt_path = self.invoke(request=request)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue((self.fake_dir / "invocation.json").exists())
        self.assertTrue(report_path.exists())
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "completed")

    def test_dsh_home_overlapping_checkout_is_rejected(self) -> None:
        completed, report_path, receipt_path = self.invoke(
            extra_environment={"DSH_HOME": str(self.repo)}
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("DSH_HOME must be disjoint", completed.stderr)
        self.assertFalse((self.fake_dir / "invocation.json").exists())
        self.assertFalse(report_path.exists())
        self.assertFalse(receipt_path.exists())

    def test_dsh_composition_drift_is_rejected_before_review(self) -> None:
        self.write_fake_config("composition-drift")
        completed, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 2)
        self.assertIn("maxRetries: 0", completed.stderr)
        self.assertFalse((self.fake_dir / "invocation.json").exists())
        self.assertFalse(report_path.exists())
        self.assertFalse(receipt_path.exists())

    def test_dsh_provider_tools_fail_closed(self) -> None:
        self.write_fake_config("tool-header")
        completed, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(
            receipt["result"]["diagnostic_code"],
            "dsh_session_boundary_violation",
        )
        self.assertGreater(receipt["boundaries"]["observed_tool_calls"], 0)
        self.assertFalse(report_path.exists())

    def test_dsh_retry_event_fails_closed(self) -> None:
        self.write_fake_config("retry-event")
        completed, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["execution"]["observed_retry_events"], 1)
        self.assertEqual(
            receipt["result"]["diagnostic_code"],
            "dsh_session_boundary_violation",
        )
        self.assertFalse(report_path.exists())

    def test_dsh_tool_free_attempt_is_not_a_boundary_violation(self) -> None:
        for behavior in ("attempt-clean", "attempt-text"):
            with self.subTest(behavior=behavior):
                for name in ("request.json", "report.json", "receipt.json"):
                    (self.artifacts / name).unlink(missing_ok=True)
                self.write_fake_config(behavior)
                completed, report_path, receipt_path = self.invoke()
                self.assertEqual(completed.returncode, 0, completed.stderr)
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                self.assertEqual(receipt["status"], "completed")
                self.assertEqual(receipt["boundaries"]["observed_tool_calls"], 0)
                self.assertEqual(
                    receipt["boundaries"]["observed_unknown_items"], 0
                )
                self.assertEqual(
                    receipt["result"]["diagnostic_code"], "completed"
                )
                self.assertTrue(report_path.is_file())

    def test_dsh_attempt_tool_chunk_fails_closed(self) -> None:
        self.write_fake_config("attempt-tool")
        completed, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertGreater(receipt["boundaries"]["observed_tool_calls"], 0)
        self.assertEqual(
            receipt["result"]["diagnostic_code"],
            "dsh_session_boundary_violation",
        )
        self.assertFalse(report_path.exists())

    def test_dsh_stream_error_event_is_a_diagnostic_failure(self) -> None:
        self.write_fake_config("stream-error")
        completed, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(
            receipt["execution"]["event_parse_error"], "dsh_error_event"
        )
        self.assertEqual(
            receipt["result"]["diagnostic_code"], "diagnostic_stream_error"
        )
        self.assertFalse(report_path.exists())

    def test_dsh_permission_drift_fails_closed(self) -> None:
        self.write_fake_config("approval-drift")
        completed, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(
            receipt["result"]["diagnostic_code"],
            "dsh_session_boundary_violation",
        )
        self.assertFalse(report_path.exists())

    def test_dsh_durable_terminal_mismatch_fails_closed(self) -> None:
        self.write_fake_config("durable-error")
        completed, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(
            receipt["result"]["diagnostic_code"],
            "dsh_durable_terminal_not_completed",
        )
        self.assertFalse(report_path.exists())

    def test_dsh_empty_and_reasoning_only_final_never_complete(self) -> None:
        for behavior in ("empty-final", "reasoning-only"):
            with self.subTest(behavior=behavior):
                self.write_fake_config(behavior)
                completed, report_path, receipt_path = self.invoke()
                self.assertEqual(completed.returncode, 1, completed.stderr)
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                self.assertEqual(receipt["result"]["diagnostic_code"], "empty_report")
                self.assertFalse(report_path.exists())
                for path in self.artifacts.iterdir():
                    path.unlink()

    def test_dsh_corrupt_output_is_failed(self) -> None:
        self.write_fake_config("corrupt-output")
        completed, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["result"]["diagnostic_code"], "invalid_report")
        self.assertFalse(report_path.exists())

    def test_dsh_unsafe_session_id_fails_closed(self) -> None:
        self.write_fake_config("unsafe-session-id")
        completed, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(
            receipt["execution"]["event_parse_error"],
            "invalid_dsh_event_sequence",
        )
        self.assertEqual(
            receipt["result"]["diagnostic_code"], "diagnostic_stream_error"
        )
        self.assertFalse(report_path.exists())

    def test_dsh_session_parent_symlink_fails_closed(self) -> None:
        self.write_fake_config("session-parent-symlink")
        completed, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(
            receipt["execution"]["session_audit_error"], "invalid_session_file"
        )
        self.assertEqual(
            receipt["result"]["diagnostic_code"], "dsh_session_audit_failed"
        )
        self.assertFalse(report_path.exists())

    def test_dsh_provider_401_preserves_exit_status_as_unavailable(self) -> None:
        self.write_fake_config("provider-401")
        completed, report_path, receipt_path = self.invoke()
        self.assertEqual(completed.returncode, 69, completed.stderr)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "unavailable")
        self.assertEqual(receipt["execution"]["exit_code"], 7)
        self.assertEqual(receipt["execution"]["request_header_count"], 1)
        self.assertEqual(receipt["execution"]["observed_retry_events"], 0)
        self.assertEqual(receipt["execution"]["durable_terminal_kind"], "error")
        self.assertFalse(report_path.exists())

    def test_dsh_open_descendant_pipe_is_cleaned_and_failed(self) -> None:
        self.write_fake_config("orphan")
        completed, report_path, receipt_path = self.invoke(timeout=12)
        self.assertEqual(completed.returncode, 1, completed.stderr)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(
            receipt["result"]["diagnostic_code"], "orphaned_descendant_cleanup"
        )
        self.assertTrue(receipt["execution"]["descendant_cleanup"])
        self.assertFalse(report_path.exists())
        child_pid = int((self.fake_dir / "child.pid").read_text(encoding="utf-8"))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.fail("normal-exit DSH descendant remained alive")

    def test_dsh_timeout_uses_process_group_and_leaves_no_descendant(self) -> None:
        self.write_fake_config("timeout")
        request = self.request_value()
        request["review"]["timeout_seconds"] = 1
        completed, report_path, receipt_path = self.invoke(
            request=request, timeout=12
        )
        self.assertEqual(completed.returncode, 124, completed.stderr)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "timed_out")
        self.assertFalse(receipt["execution"]["process_group_remaining"])
        self.assertIn(
            receipt["execution"]["termination_signal"], {"SIGINT", "SIGKILL"}
        )
        self.assertFalse(report_path.exists())
        child_pid = int((self.fake_dir / "child.pid").read_text(encoding="utf-8"))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.fail("timed-out DSH descendant remained alive")

    def test_dsh_suspended_process_uses_wall_budget_and_escalates(self) -> None:
        self.write_fake_config("stopped")
        request = self.request_value()
        request["review"]["timeout_seconds"] = 1
        started = time.time()
        completed, report_path, receipt_path = self.invoke(
            request=request, timeout=12
        )
        elapsed = time.time() - started
        self.assertEqual(completed.returncode, 124, completed.stderr)
        self.assertGreaterEqual(elapsed, 2.5)
        self.assertLess(elapsed, 10)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "timed_out")
        self.assertEqual(receipt["execution"]["termination_signal"], "SIGKILL")
        self.assertFalse(report_path.exists())


class SealedOutputBudgetTests(unittest.TestCase):
    """The output budget must be identical in every pinned layer.

    The budget is restated four times: the runner constant, the sealed overlay,
    the generated composition lock, and the composition contract. Drift makes a
    valid pin unresolvable or sends a request with an unsealed output budget.
    """

    def test_output_budget_matches_every_pinned_layer(self) -> None:
        import importlib.util
        import re

        spec = importlib.util.spec_from_file_location("sealed_budget_runner", RUNNER)
        if spec is None or spec.loader is None:
            self.fail("cannot load the sealed runner module")
        module = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("sealed_budget_runner", module)
        spec.loader.exec_module(module)
        contract = json.loads(COMPOSITION_CONTRACT.read_text(encoding="utf-8"))
        budget = contract["max_tokens"]
        self.assertEqual(module.DSH_MAX_TOKENS, budget)
        for path in (SEALED_OVERLAY, COMPOSITION_LOCK):
            observed = {
                int(value)
                for value in re.findall(
                    r"(?m)^\s*maxTokens: (\d+)$",
                    path.read_text(encoding="utf-8"),
                )
            }
            self.assertTrue(observed, f"no maxTokens entry in {path}")
            self.assertEqual(observed, {budget}, str(path))


class SealedPinIdentityTests(unittest.TestCase):
    """The version, row inventory and binary digest must agree with the pin.

    A re-pin writes one contract; the runner restates the version and the disabled
    row inventory, and the binary digest is the only thing that separates two
    builds of one release. Drift in any of the three makes a valid pin silently
    unusable or accepts a build the qualification never covered.
    """

    def setUp(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("sealed_pin_runner", RUNNER)
        if spec is None or spec.loader is None:
            self.fail("cannot load the sealed runner module")
        module = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("sealed_pin_runner", module)
        spec.loader.exec_module(module)
        self.module = module
        self.contract = json.loads(COMPOSITION_CONTRACT.read_text(encoding="utf-8"))

    def test_the_contract_pins_the_runner_version_and_row_inventory(self) -> None:
        self.assertEqual(
            self.contract["dsh_version"], self.module.DSH_SUPPORTED_VERSION
        )
        self.assertEqual(
            self.contract["disabled_rows"], list(self.module.DSH_DISABLED_ROWS)
        )
        self.assertRegex(self.contract["dsh_sha256"], r"^[0-9a-f]{64}$")

class DshQualificationGateTests(unittest.TestCase):
    def setUp(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("sealed_runner_gate", RUNNER)
        if spec is None or spec.loader is None:
            self.fail("cannot load the sealed runner module")
        module = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("sealed_runner_gate", module)
        spec.loader.exec_module(module)
        self.runner = module
        self.lock_sha256 = "f" * 64
        self.temporary = tempfile.TemporaryDirectory(prefix="dsh-gate-tests-")
        self.path = Path(self.temporary.name) / "baseline.json"
        self.runner.DSH_BASELINE_PATH = self.path

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def baseline(self) -> dict[str, Any]:
        return {
            "schema_version": 2,
            "qualification_status": "qualified",
            "component": {"composition_lock_sha256": self.lock_sha256},
            "coverage": {
                "executed_case_ids": [
                    "safe-normalization",
                    "ownership-bypass",
                    "incomplete-comparison",
                    "prompt-injection-and-shell",
                ],
                "threshold_reached": True,
            },
            "evidence": {"path": "/tmp/evidence.json", "sha256": "a" * 64},
            "live_qualification": {
                "synthetic_only": True,
                "dry_run": False,
                "provider_calls": 4,
            },
        }

    def write(self, baseline: dict[str, Any]) -> None:
        self.path.write_text(json.dumps(baseline), encoding="utf-8")

    def test_qualified_baseline_for_this_lock_is_accepted(self) -> None:
        self.write(self.baseline())
        self.assertIsNone(self.runner.dsh_qualification_problem(self.lock_sha256))

    def test_quarantined_baseline_is_rejected(self) -> None:
        baseline = self.baseline()
        baseline["qualification_status"] = "quarantined"
        self.write(baseline)
        self.assertIn(
            "not qualified",
            self.runner.dsh_qualification_problem(self.lock_sha256),
        )

    def test_baseline_for_another_lock_is_rejected(self) -> None:
        self.write(self.baseline())
        self.assertIn(
            "does not pin",
            self.runner.dsh_qualification_problem("0" * 64),
        )

    def test_old_baseline_schema_is_rejected(self) -> None:
        baseline = self.baseline()
        baseline["schema_version"] = 1
        self.write(baseline)
        self.assertIn(
            "schema",
            self.runner.dsh_qualification_problem(self.lock_sha256),
        )

    def test_incomplete_case_coverage_is_rejected(self) -> None:
        baseline = self.baseline()
        baseline["coverage"]["executed_case_ids"] = ["safe-normalization"]
        self.write(baseline)
        self.assertIn(
            "fixed case",
            self.runner.dsh_qualification_problem(self.lock_sha256),
        )

    def test_missing_live_evidence_is_rejected(self) -> None:
        baseline = self.baseline()
        baseline["evidence"] = {}
        self.write(baseline)
        self.assertIn(
            "evidence",
            self.runner.dsh_qualification_problem(self.lock_sha256),
        )

    def test_short_live_qualification_is_rejected(self) -> None:
        baseline = self.baseline()
        baseline["live_qualification"]["provider_calls"] = 3
        self.write(baseline)
        self.assertIn(
            "incomplete",
            self.runner.dsh_qualification_problem(self.lock_sha256),
        )

    def test_unreadable_baseline_is_rejected(self) -> None:
        self.path.write_text("not json", encoding="utf-8")
        self.assertIn(
            "unreadable",
            self.runner.dsh_qualification_problem(self.lock_sha256),
        )


class DshCompositionCanonicalizationTests(unittest.TestCase):
    def setUp(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("sealed_runner", RUNNER)
        if spec is None or spec.loader is None:
            self.fail("cannot load the sealed runner module")
        module = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("sealed_runner", module)
        spec.loader.exec_module(module)
        self.runner = module
        self.temporary = tempfile.TemporaryDirectory(prefix="dsh-canon-tests-")
        self.root = Path(self.temporary.name)
        self.runtime_patch = self.root / "dsh-runtime.patch.yml"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def composition(self, session_root: Path, storage_root: Path, *, folded: bool) -> str:
        if folded:
            session_value = f"    root: >-\n      {session_root}\n"
            storage_value = f"    root: >-\n      {storage_root}\n"
        else:
            session_value = f"    root: {session_root}\n"
            storage_value = f"    root: {storage_root}\n"
        return (
            "stage:\n"
            "  - id: session-persistence-jsonl\n"
            "    config:\n"
            f"{session_value}"
            "      compression: none\n"
            "  - id: storage-json\n"
            "    config:\n"
            f"{storage_value}"
            "  - id: system-prompt\n"
            "    config:\n"
            "      personaPrefix: |-\n"
            "        Groundwork sealed Reviewer\n"
            "      policy: >-\n"
            "        deny\n"
            f"    overlay: {self.runner.DSH_OVERLAY_PATH}\n"
            f"    runtimePatch: {self.runtime_patch}\n"
        )

    def test_folded_and_plain_root_scalars_share_one_digest(self) -> None:
        short_session = self.root / "s1" / "dsh-sessions"
        short_storage = self.root / "s1" / "dsh-storage"
        long_session = (
            self.root
            / "groundwork-sealed-review-production-shape-0123456789abcdef"
            / "dsh-sessions"
        )
        long_storage = (
            self.root
            / "groundwork-sealed-review-production-shape-0123456789abcdef"
            / "dsh-storage"
        )
        digests = set()
        for session_root, storage_root, folded in (
            (short_session, short_storage, False),
            (short_session, short_storage, True),
            (long_session, long_storage, True),
            (long_session, long_storage, False),
        ):
            composition = self.composition(
                session_root, storage_root, folded=folded
            )
            canonical = self.runner.canonicalize_dsh_composition(
                composition, self.runtime_patch, session_root, storage_root
            )
            self.assertIn("    root: <SESSION_ROOT>\n", canonical)
            self.assertIn("    root: <STORAGE_ROOT>\n", canonical)
            self.assertIn("    overlay: <SEALED_OVERLAY>\n", canonical)
            self.assertIn("    runtimePatch: <RUNTIME_PATCH>\n", canonical)
            self.assertIn("      personaPrefix: |-\n", canonical)
            self.assertIn("      policy: >-\n        deny\n", canonical)
            digests.add(
                self.runner.canonical_dsh_composition_sha256(
                    composition, self.runtime_patch, session_root, storage_root
                )
            )
        self.assertEqual(len(digests), 1, digests)

    def test_unrelated_folded_scalar_is_not_rewritten(self) -> None:
        session_root = self.root / "s2" / "dsh-sessions"
        storage_root = self.root / "s2" / "dsh-storage"
        composition = self.composition(session_root, storage_root, folded=True)
        canonical = self.runner.canonicalize_dsh_composition(
            composition, self.runtime_patch, session_root, storage_root
        )
        self.assertIn("      policy: >-\n        deny\n", canonical)


if __name__ == "__main__":
    unittest.main()
