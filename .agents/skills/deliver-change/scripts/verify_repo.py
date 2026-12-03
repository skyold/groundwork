#!/usr/bin/env python3
"""Run the local-first verification manifest and emit a commit-bound receipt."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Sequence


ROOT = Path(__file__).resolve().parents[4]
DEFAULT_MANIFEST = ROOT / ".agents/verification/manifest.json"
RISK_LEVELS = ("R0", "R1", "R2", "R3")
CHECK_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
MANIFEST_SCHEMA_VERSION = 2
RUNNER_VERSION = "3"
RECEIPT_SCHEMA_VERSION = 3
MAX_CONFIGURED_OUTPUT_BYTES = 1024 * 1024
STREAM_READ_BYTES = 64 * 1024
CAPTURE_JOIN_SECONDS = 2.0
DESCENDANT_GRACE_SECONDS = 0.1
PROCESS_GROUP_STOP_SECONDS = 2.0
PROCESS_GROUP_POLL_SECONDS = 0.01
CHECK_STATUSES = ("passed", "failed", "timed_out", "unavailable")
GIT_ENVIRONMENT = {"GIT_NO_REPLACE_OBJECTS": "1"}
GIT_ARGUMENTS = ("git", "--no-replace-objects")
SAFE_ENV_KEYS = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
)


class VerificationError(ValueError):
    """Raised when verification configuration or target state is invalid."""


@dataclass(frozen=True)
class CheckSpec:
    check_id: str
    description: str
    command: tuple[str, ...]
    timeout_seconds: float
    max_output_bytes: int
    required_for: tuple[str, ...]


@dataclass(frozen=True)
class StreamCapture:
    total_bytes: int
    sha256: str
    tail: bytes
    error: str | None = None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def add_receipt_digest(receipt: dict[str, Any]) -> dict[str, Any]:
    if "receipt_digest" in receipt:
        raise VerificationError("receipt already contains receipt_digest")
    receipt["receipt_digest"] = {
        "algorithm": "sha256",
        "scope": "canonical receipt without receipt_digest",
        "value": sha256_bytes(canonical_json(receipt)),
    }
    return receipt


def verify_receipt_digest(receipt: dict[str, Any]) -> bool:
    candidate = dict(receipt)
    digest = candidate.pop("receipt_digest", None)
    return bool(
        isinstance(digest, dict)
        and digest.get("algorithm") == "sha256"
        and digest.get("value") == sha256_bytes(canonical_json(candidate))
    )


def validate_receipt_structure(receipt: dict[str, Any]) -> None:
    required = {
        "schema_version",
        "run_id",
        "runner",
        "started_at",
        "finished_at",
        "risk",
        "target",
        "development_mode",
        "final_gate_eligible",
        "manifest",
        "environment",
        "gate_error",
        "checks",
        "summary",
        "overall_status",
        "receipt_digest",
    }
    missing = sorted(required - receipt.keys())
    if missing:
        raise VerificationError(
            "receipt is missing required fields: " + ", ".join(missing)
        )
    if receipt["schema_version"] != RECEIPT_SCHEMA_VERSION:
        raise VerificationError("receipt schema_version is invalid")
    if receipt["risk"] not in RISK_LEVELS:
        raise VerificationError("receipt risk is invalid")
    if not isinstance(receipt["checks"], list):
        raise VerificationError("receipt checks must be a list")
    checks = receipt["checks"]
    seen_check_ids: set[str] = set()
    for index, check in enumerate(checks):
        if not isinstance(check, dict):
            raise VerificationError(f"receipt checks[{index}] must be an object")
        check_id = check.get("id")
        if not isinstance(check_id, str) or not CHECK_ID.fullmatch(check_id):
            raise VerificationError(f"receipt checks[{index}].id is invalid")
        if check_id in seen_check_ids:
            raise VerificationError(f"receipt check id is duplicated: {check_id}")
        seen_check_ids.add(check_id)
        status = check.get("status")
        if status not in CHECK_STATUSES:
            raise VerificationError(f"receipt checks[{index}].status is invalid")
        returncode = check.get("returncode")
        if status == "passed" and returncode != 0:
            raise VerificationError(
                f"receipt checks[{index}] passed without returncode 0"
            )
        if status in {"timed_out", "unavailable"} and returncode is not None:
            raise VerificationError(
                f"receipt checks[{index}] {status} with a returncode"
            )
    summary = receipt.get("summary")
    if not isinstance(summary, dict) or set(summary) != set(CHECK_STATUSES):
        raise VerificationError("receipt summary is invalid")
    if any(
        isinstance(count, bool) or not isinstance(count, int) or count < 0
        for count in summary.values()
    ):
        raise VerificationError("receipt summary counts are invalid")
    if summary != receipt_summary(checks):
        raise VerificationError("receipt summary is inconsistent with checks")
    if not isinstance(receipt["target"], dict) or not {
        "commit",
        "head_commit",
        "tree",
        "clean",
        "post_check",
        "stable_during_run",
    }.issubset(receipt["target"]):
        raise VerificationError("receipt target is incomplete")
    target = receipt["target"]
    if (
        not isinstance(target["clean"], bool)
        or not isinstance(target["post_check"], dict)
        or not isinstance(target["post_check"].get("clean"), bool)
        or not isinstance(target["stable_during_run"], bool)
    ):
        raise VerificationError("receipt target state is invalid")
    if not isinstance(receipt["development_mode"], bool):
        raise VerificationError("receipt development_mode is invalid")
    if receipt["overall_status"] not in {"passed", "failed", "invalid_target"}:
        raise VerificationError("receipt overall_status is invalid")
    gate_error = receipt["gate_error"]
    if gate_error is not None and (
        not isinstance(gate_error, str) or not gate_error.strip()
    ):
        raise VerificationError("receipt gate_error is invalid")
    target_invalid = bool(
        target["commit"] != target["head_commit"]
        or not target["stable_during_run"]
        or (
            not receipt["development_mode"]
            and (not target["clean"] or not target["post_check"]["clean"])
        )
    )
    if target_invalid != (gate_error is not None):
        raise VerificationError(
            "receipt gate_error is inconsistent with target state"
        )
    if target_invalid:
        expected_overall_status = "invalid_target"
    elif not checks:
        raise VerificationError("passed or failed receipts require checks")
    elif any(check["status"] != "passed" for check in checks):
        expected_overall_status = "failed"
    else:
        expected_overall_status = "passed"
    if receipt["overall_status"] != expected_overall_status:
        raise VerificationError(
            "receipt overall_status is inconsistent with checks and gate_error"
        )
    expected_final_gate = bool(
        receipt["overall_status"] == "passed"
        and not receipt["development_mode"]
        and target["clean"]
        and target["post_check"]["clean"]
        and target["stable_during_run"]
        and receipt["gate_error"] is None
    )
    if receipt["final_gate_eligible"] is not expected_final_gate:
        raise VerificationError(
            "receipt final_gate_eligible is inconsistent with its result"
        )
    if not verify_receipt_digest(receipt):
        raise VerificationError("receipt digest is invalid")


def parse_manifest(payload: bytes) -> tuple[list[CheckSpec], str]:
    manifest_hash = sha256_bytes(payload)
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise VerificationError(
            f"manifest JSON is invalid at line {exc.lineno}: {exc.msg}"
        ) from exc

    if (
        not isinstance(document, dict)
        or document.get("schema_version") != MANIFEST_SCHEMA_VERSION
    ):
        raise VerificationError(
            f"manifest schema_version must be {MANIFEST_SCHEMA_VERSION}"
        )
    raw_checks = document.get("checks")
    if not isinstance(raw_checks, list) or not raw_checks:
        raise VerificationError("manifest checks must be a non-empty list")

    checks: list[CheckSpec] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_checks):
        where = f"checks[{index}]"
        if not isinstance(raw, dict):
            raise VerificationError(f"{where} must be an object")

        check_id = raw.get("id")
        if not isinstance(check_id, str) or not CHECK_ID.fullmatch(check_id):
            raise VerificationError(f"{where}.id is invalid")
        if check_id in seen_ids:
            raise VerificationError(f"duplicate check id: {check_id}")
        seen_ids.add(check_id)

        description = raw.get("description")
        if not isinstance(description, str) or not description.strip():
            raise VerificationError(f"{where}.description must be non-empty")

        command = raw.get("command")
        if (
            not isinstance(command, list)
            or not command
            or any(not isinstance(item, str) or not item for item in command)
        ):
            raise VerificationError(
                f"{where}.command must be a non-empty argv string array"
            )
        if any("\x00" in item for item in command):
            raise VerificationError(f"{where}.command contains a NUL byte")

        timeout = raw.get("timeout_seconds")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, int)
            or not 1 <= timeout <= 3600
        ):
            raise VerificationError(
                f"{where}.timeout_seconds must be an integer from 1 to 3600"
            )

        max_output_bytes = raw.get("max_output_bytes")
        if (
            isinstance(max_output_bytes, bool)
            or not isinstance(max_output_bytes, int)
            or not 1 <= max_output_bytes <= MAX_CONFIGURED_OUTPUT_BYTES
        ):
            raise VerificationError(
                f"{where}.max_output_bytes must be an integer from 1 to "
                f"{MAX_CONFIGURED_OUTPUT_BYTES}"
            )

        required_for = raw.get("required_for")
        if (
            not isinstance(required_for, list)
            or not required_for
            or any(item not in RISK_LEVELS for item in required_for)
            or len(set(required_for)) != len(required_for)
        ):
            raise VerificationError(
                f"{where}.required_for must contain unique R0-R3 values"
            )
        first_required = RISK_LEVELS.index(required_for[0])
        if required_for != list(RISK_LEVELS[first_required:]):
            raise VerificationError(
                f"{where}.required_for must be an ordered cumulative suffix of R0-R3"
            )

        checks.append(
            CheckSpec(
                check_id=check_id,
                description=description.strip(),
                command=tuple(command),
                timeout_seconds=float(timeout),
                max_output_bytes=max_output_bytes,
                required_for=tuple(required_for),
            )
        )

    return checks, manifest_hash


def select_checks(checks: Sequence[CheckSpec], risk: str) -> list[CheckSpec]:
    if risk not in RISK_LEVELS:
        raise VerificationError(f"unsupported risk level: {risk}")
    selected = [check for check in checks if risk in check.required_for]
    if not selected:
        raise VerificationError(f"manifest selects no checks for {risk}")
    return selected


def safe_environment(source: dict[str, str] | None = None) -> dict[str, str]:
    source = os.environ if source is None else source
    environment = {
        key: source[key] for key in SAFE_ENV_KEYS if key in source and source[key]
    }
    environment["NO_COLOR"] = "1"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    return environment


def git_environment() -> dict[str, str]:
    """Return the process environment with replace refs forcibly disabled.

    A refs/replace/ entry rewrites what a SHA means, so rev-parse, ls-tree and
    cat-file would otherwise report a replacement commit's tree or manifest as
    the content of the target SHA. The fixed argv prefix is a second guard.
    """
    environment = dict(os.environ)
    environment.update(GIT_ENVIRONMENT)
    return environment


def run_git(args: Sequence[str], *, allow_failure: bool = False) -> str:
    completed = subprocess.run(
        [*GIT_ARGUMENTS, *args],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        env=git_environment(),
    )
    if completed.returncode != 0 and not allow_failure:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise VerificationError(f"git {' '.join(args)} failed: {detail}")
    return completed.stdout.strip()


def git_status_bytes() -> bytes:
    completed = subprocess.run(
        [
            *GIT_ARGUMENTS,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        env=git_environment(),
    )
    if completed.returncode != 0:
        raise VerificationError(
            "git status failed: "
            + completed.stderr.decode("utf-8", errors="replace").strip()
        )
    return completed.stdout


def target_gate(
    *, requested_commit: str, head_commit: str, clean: bool, allow_dirty: bool
) -> tuple[bool, str | None]:
    if requested_commit != head_commit:
        return False, "target commit is not checked out at HEAD"
    if not clean and not allow_dirty:
        return False, "working tree is dirty; final receipts require a clean checkout"
    return True, None


def target_state(target: str) -> dict[str, Any]:
    requested_commit = run_git(["rev-parse", "--verify", f"{target}^{{commit}}"])
    head_commit = run_git(["rev-parse", "--verify", "HEAD^{commit}"])
    tree = run_git(["rev-parse", f"{requested_commit}^{{tree}}"])
    branch = run_git(["symbolic-ref", "--short", "-q", "HEAD"], allow_failure=True)
    status = git_status_bytes()
    return {
        "requested": target,
        "commit": requested_commit,
        "head_commit": head_commit,
        "tree": tree,
        "branch": branch or None,
        "clean": not status,
        "dirty_entry_count": status.count(b"\x00"),
        "dirty_entries_sha256": sha256_bytes(status),
    }


def target_unchanged(before: dict[str, Any], after: dict[str, Any]) -> bool:
    comparable = (
        "commit",
        "head_commit",
        "tree",
        "branch",
        "clean",
        "dirty_entry_count",
        "dirty_entries_sha256",
    )
    return all(before.get(key) == after.get(key) for key in comparable)


def _empty_capture(error: str | None = None) -> StreamCapture:
    return StreamCapture(
        total_bytes=0,
        sha256=sha256_bytes(b""),
        tail=b"",
        error=error,
    )


def _capture_stream(
    stream: BinaryIO,
    *,
    max_output_bytes: int,
    result: dict[str, StreamCapture],
    result_key: str,
) -> None:
    digest = hashlib.sha256()
    total_bytes = 0
    tail = bytearray()
    error: str | None = None
    try:
        while True:
            chunk = stream.read(STREAM_READ_BYTES)
            if not chunk:
                break
            total_bytes += len(chunk)
            digest.update(chunk)
            if len(chunk) >= max_output_bytes:
                tail[:] = chunk[-max_output_bytes:]
            else:
                excess = len(tail) + len(chunk) - max_output_bytes
                if excess > 0:
                    del tail[:excess]
                tail.extend(chunk)
    except (OSError, ValueError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            stream.close()
        except OSError as exc:
            if error is None:
                error = f"{type(exc).__name__}: {exc}"
        result[result_key] = StreamCapture(
            total_bytes=total_bytes,
            sha256=digest.hexdigest(),
            tail=bytes(tail),
            error=error,
        )


def _process_group_exists(group_id: int) -> bool:
    if os.name != "posix":
        return False
    try:
        os.killpg(group_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_for_process_group_exit(group_id: int, timeout_seconds: float) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while _process_group_exists(group_id):
        if time.monotonic() >= deadline:
            return False
        time.sleep(PROCESS_GROUP_POLL_SECONDS)
    return True


def _stop_process(process: subprocess.Popen[bytes]) -> str | None:
    stop_error: str | None = None
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError as exc:
            stop_error = f"could not stop process group: {exc}"
            if process.poll() is None:
                try:
                    process.kill()
                except OSError as fallback_exc:
                    stop_error += f"; could not stop parent: {fallback_exc}"
    elif process.poll() is None:
        try:
            process.kill()
        except OSError as exc:
            return f"could not stop process: {exc}"

    if process.poll() is None:
        try:
            process.wait(timeout=PROCESS_GROUP_STOP_SECONDS)
        except subprocess.TimeoutExpired:
            return "check parent did not exit after termination"
    if os.name == "posix" and not _wait_for_process_group_exit(
        process.pid, PROCESS_GROUP_STOP_SECONDS
    ):
        group_error = "check process group did not exit after termination"
        return f"{stop_error}; {group_error}" if stop_error else group_error
    return stop_error


def _stream_receipt(capture: StreamCapture) -> dict[str, Any]:
    return {
        "bytes": capture.total_bytes,
        "sha256": capture.sha256,
        "captured_bytes": len(capture.tail),
        "truncated": capture.total_bytes > len(capture.tail),
        "complete": capture.error is None,
        "capture_error": capture.error,
    }


def _write_stream_tail(label: str, capture: StreamCapture) -> None:
    if capture.total_bytes > len(capture.tail):
        print(
            f"[{label} truncated: showing final {len(capture.tail)} of "
            f"{capture.total_bytes} bytes]",
            file=sys.stderr,
        )
    if capture.tail:
        sys.stderr.write(capture.tail.decode("utf-8", errors="replace"))
        if not capture.tail.endswith(b"\n"):
            print(file=sys.stderr)
    if capture.error:
        print(f"[{label} capture error: {capture.error}]", file=sys.stderr)


def _write_check_output(
    check_id: str,
    stdout: StreamCapture,
    stderr: StreamCapture,
) -> None:
    print(f"\n===== {check_id} =====", file=sys.stderr)
    _write_stream_tail("stdout", stdout)
    _write_stream_tail("stderr", stderr)


def run_check(
    check: CheckSpec,
    *,
    environment: dict[str, str] | None = None,
) -> dict[str, Any]:
    started_at = utc_now()
    start = time.perf_counter()
    stdout = _empty_capture()
    stderr = _empty_capture()
    returncode: int | None = None
    error: str | None = None

    try:
        # The manifest is the argv source; bind it to a visible name instead of
        # wrapping it, so the executor call stays auditable by the boundary scan.
        argv = check.command
        process = subprocess.Popen(
            argv,
            cwd=ROOT,
            env=safe_environment() if environment is None else environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name == "posix",
        )
        if process.stdout is None or process.stderr is None:
            raise RuntimeError("subprocess output pipes were not created")

        captures: dict[str, StreamCapture] = {}
        threads = [
            threading.Thread(
                target=_capture_stream,
                kwargs={
                    "stream": process.stdout,
                    "max_output_bytes": check.max_output_bytes,
                    "result": captures,
                    "result_key": "stdout",
                },
                daemon=True,
            ),
            threading.Thread(
                target=_capture_stream,
                kwargs={
                    "stream": process.stderr,
                    "max_output_bytes": check.max_output_bytes,
                    "result": captures,
                    "result_key": "stderr",
                },
                daemon=True,
            ),
        ]
        for thread in threads:
            thread.start()

        try:
            returncode = process.wait(timeout=check.timeout_seconds)
            status = "passed" if returncode == 0 else "failed"
            if os.name == "posix" and _process_group_exists(process.pid):
                if not _wait_for_process_group_exit(
                    process.pid, DESCENDANT_GRACE_SECONDS
                ):
                    cleanup_error = _stop_process(process)
                    status = "failed"
                    error = "check left descendant processes after parent exit"
                    if cleanup_error:
                        error += f"; {cleanup_error}"
        except subprocess.TimeoutExpired:
            cleanup_error = _stop_process(process)
            returncode = None
            status = "timed_out"
            error = f"check exceeded {check.timeout_seconds:g} seconds"
            if cleanup_error:
                error += f"; {cleanup_error}"

        for thread in threads:
            thread.join(CAPTURE_JOIN_SECONDS)
        stdout = captures.get(
            "stdout",
            _empty_capture("stdout capture did not finish after process exit"),
        )
        stderr = captures.get(
            "stderr",
            _empty_capture("stderr capture did not finish after process exit"),
        )
        capture_errors = [
            f"{label}: {capture.error}"
            for label, capture in (("stdout", stdout), ("stderr", stderr))
            if capture.error
        ]
        if capture_errors:
            detail = "output capture incomplete (" + "; ".join(capture_errors) + ")"
            error = f"{error}; {detail}" if error else detail
            if status == "passed":
                status = "failed"
    except FileNotFoundError as exc:
        status = "unavailable"
        error = f"executable not found: {exc.filename}"
    except OSError as exc:
        status = "unavailable"
        error = f"could not start check: {exc}"

    duration = round(time.perf_counter() - start, 6)
    _write_check_output(check.check_id, stdout, stderr)
    if error:
        print(error, file=sys.stderr)
    return {
        "id": check.check_id,
        "description": check.description,
        "command": list(check.command),
        "timeout_seconds": check.timeout_seconds,
        "max_output_bytes": check.max_output_bytes,
        "started_at": started_at,
        "finished_at": utc_now(),
        "duration_seconds": duration,
        "status": status,
        "returncode": returncode,
        "error": error,
        "stdout": _stream_receipt(stdout),
        "stderr": _stream_receipt(stderr),
    }


def is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def resolve_manifest(path: str) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = ROOT / candidate
    lexical_candidate = Path(os.path.abspath(candidate))
    candidate = candidate.resolve()
    if not is_within(candidate, ROOT):
        raise VerificationError("manifest must be inside the repository")
    if lexical_candidate != candidate:
        raise VerificationError("manifest path must not traverse symlinks")
    if not candidate.is_file():
        raise VerificationError(f"manifest does not exist: {candidate}")
    return candidate


def target_blob(target_commit: str, relative_path: str) -> bytes:
    tree = subprocess.run(
        [
            *GIT_ARGUMENTS,
            "--literal-pathspecs",
            "ls-tree",
            "-z",
            "--full-tree",
            target_commit,
            "--",
            relative_path,
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        env=git_environment(),
    )
    if tree.returncode != 0:
        detail = tree.stderr.decode("utf-8", errors="replace").strip()
        raise VerificationError(f"could not inspect target manifest: {detail}")
    entries = [entry for entry in tree.stdout.split(b"\x00") if entry]
    if len(entries) != 1:
        raise VerificationError("manifest must be tracked at the target commit")
    try:
        metadata, encoded_path = entries[0].split(b"\t", 1)
        mode, kind, object_id = metadata.split(b" ", 2)
        tracked_path = encoded_path.decode("utf-8")
    except (UnicodeDecodeError, ValueError) as exc:
        raise VerificationError("target manifest tree entry is invalid") from exc
    if tracked_path != relative_path or kind != b"blob" or mode == b"120000":
        raise VerificationError("manifest must be a tracked regular file")
    blob = subprocess.run(
        [*GIT_ARGUMENTS, "cat-file", "blob", object_id.decode("ascii")],
        cwd=ROOT,
        check=False,
        capture_output=True,
        env=git_environment(),
    )
    if blob.returncode != 0:
        detail = blob.stderr.decode("utf-8", errors="replace").strip()
        raise VerificationError(f"could not read target manifest: {detail}")
    return blob.stdout


def manifest_payload_for_target(manifest_path: Path, target_commit: str) -> bytes:
    relative_path = manifest_path.relative_to(ROOT).as_posix()
    committed_payload = target_blob(target_commit, relative_path)
    working_payload = manifest_path.read_bytes()
    if working_payload != committed_payload:
        raise VerificationError(
            "manifest bytes do not match the target commit"
        )
    return committed_payload


def resolve_output(path: str | None) -> Path | None:
    if path is None:
        return None
    candidate = Path(path).expanduser().resolve()
    if is_within(candidate, ROOT):
        raise VerificationError(
            "receipt output must be outside the repository checkout"
        )
    return candidate


def write_receipt_exclusive(path: Path, serialized: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with path.open("x", encoding="utf-8") as handle:
            created = True
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise VerificationError(f"receipt output already exists: {path}") from exc
    except OSError:
        if created:
            try:
                path.unlink()
            except OSError:
                pass
        raise


def receipt_summary(checks: Sequence[dict[str, Any]]) -> dict[str, int]:
    summary = {status: 0 for status in ("passed", "failed", "timed_out", "unavailable")}
    for check in checks:
        summary[check["status"]] += 1
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run local-first repository verification and emit JSON evidence."
    )
    parser.add_argument("--risk", choices=RISK_LEVELS, required=True)
    parser.add_argument("--target", default="HEAD")
    parser.add_argument(
        "--manifest",
        default=str(DEFAULT_MANIFEST.relative_to(ROOT)),
    )
    parser.add_argument(
        "--output",
        help="Optional JSON receipt path outside the repository checkout.",
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow a development-only working-tree receipt; never use it as a final gate.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    started_at = utc_now()

    try:
        output_path = resolve_output(arguments.output)
        target = target_state(arguments.target)
        manifest_path = resolve_manifest(arguments.manifest)
        payload = manifest_payload_for_target(manifest_path, target["commit"])
        checks, manifest_hash = parse_manifest(payload)
        selected = select_checks(checks, arguments.risk)
        gate_ok, gate_error = target_gate(
            requested_commit=target["commit"],
            head_commit=target["head_commit"],
            clean=target["clean"],
            allow_dirty=arguments.allow_dirty,
        )
    except (OSError, VerificationError) as exc:
        print(f"Verification preflight failed: {exc}", file=sys.stderr)
        return 2

    results: list[dict[str, Any]] = []
    if gate_ok:
        environment = safe_environment()
        for check in selected:
            results.append(run_check(check, environment=environment))

    try:
        post_check_target = target_state(arguments.target)
    except (OSError, VerificationError) as exc:
        print(f"Verification postflight failed: {exc}", file=sys.stderr)
        return 2
    stable_during_run = target_unchanged(target, post_check_target)
    target["post_check"] = {
        key: value for key, value in post_check_target.items() if key != "requested"
    }
    target["stable_during_run"] = stable_during_run
    if gate_ok and not stable_during_run:
        gate_ok = False
        gate_error = "target state changed during verification"

    summary = receipt_summary(results)
    if not gate_ok:
        overall_status = "invalid_target"
    elif summary["failed"] or summary["timed_out"] or summary["unavailable"]:
        overall_status = "failed"
    else:
        overall_status = "passed"

    receipt: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "run_id": str(uuid.uuid4()),
        "runner": {
            "version": RUNNER_VERSION,
            "path": str(Path(__file__).resolve().relative_to(ROOT)),
            "sha256": sha256_bytes(Path(__file__).read_bytes()),
        },
        "started_at": started_at,
        "finished_at": utc_now(),
        "risk": arguments.risk,
        "target": target,
        "development_mode": arguments.allow_dirty,
        "final_gate_eligible": bool(
            not arguments.allow_dirty
            and target["clean"]
            and target["post_check"]["clean"]
            and target["stable_during_run"]
            and gate_ok
            and overall_status == "passed"
        ),
        "manifest": {
            "path": str(manifest_path.relative_to(ROOT)),
            "sha256": manifest_hash,
        },
        "environment": {
            "python": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "operating_system": platform.system(),
            "machine": platform.machine(),
            "git": run_git(["--version"]),
            "forwarded_environment_keys": sorted(safe_environment()),
        },
        "gate_error": gate_error,
        "checks": results,
        "summary": summary,
        "overall_status": overall_status,
    }
    add_receipt_digest(receipt)
    validate_receipt_structure(receipt)
    serialized = json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"

    if output_path is not None:
        try:
            write_receipt_exclusive(output_path, serialized)
        except (OSError, VerificationError) as exc:
            print(f"Receipt write failed: {exc}", file=sys.stderr)
            return 2
        print(f"Receipt written to {output_path}", file=sys.stderr)
    sys.stdout.write(serialized)

    if overall_status == "passed":
        return 0
    if overall_status == "invalid_target":
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
