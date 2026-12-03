#!/usr/bin/env python3
"""Validate that a verification receipt is final-gate evidence for one fixed SHA.

The check is offline: it reads an on-disk receipt produced by verify_repo.py, recomputes
the receipt digest, and requires a PR or Issue body text to record exactly that SHA and
that digest. --expect-sha may pin a fixed candidate commit. When it is omitted the receipt
must bind to the current candidate checkout: --repo/--checkout-root (default: this
checkout) must have a git HEAD commit and tree equal to the receipt target, and the
receipt manifest digest must equal the committed .agents/verification/manifest.json blob.
--repo may point anywhere inside the checkout: its real work-tree top level is resolved
first, and only a scrubbed environment (PATH/HOME, never GIT_DIR/GIT_WORK_TREE or the
other GIT_* redirect variables) reaches the git subprocesses, so neither a nested --repo
nor an inherited environment can move the candidate binding or the receipt containment
check to another tree. Replace refs are disabled in both argv and the environment: a
refs/replace/ entry would otherwise make rev-parse and cat-file report a replacement
commit's tree or manifest as the content of the target SHA, letting a receipt bind to
content that SHA never had. A checkout that cannot be discovered fails closed and asks
for an explicit --expect-sha, so a historical receipt cannot be replayed by copying it
into a PR body. It never writes to the repository, never calls the network, and never
reads credentials.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence


ROOT = Path(__file__).resolve().parents[4]
RECEIPT_SCHEMA_VERSION = 3
SHA_PATTERN = re.compile(r'^[0-9a-f]{40}$')
DIGEST_PATTERN = re.compile(r'^[0-9a-f]{64}$')
REQUIRED_TARGET_KEYS = ('commit', 'clean', 'post_check', 'stable_during_run')
VERIFIER_PATH = Path(__file__).resolve().parent / 'verify_repo.py'
MANIFEST_PATH = ROOT / '.agents/verification/manifest.json'
MANIFEST_RELATIVE_PATH = MANIFEST_PATH.relative_to(ROOT).as_posix()
GIT_ENVIRONMENT_ALLOWLIST = ('PATH', 'HOME')
GIT_ENVIRONMENT = {'GIT_NO_REPLACE_OBJECTS': '1'}
GIT_COMMAND = ('git', '--no-replace-objects')
REQUIRED_ENVIRONMENT_KEYS = (
    'python',
    'python_implementation',
    'operating_system',
    'machine',
    'git',
    'forwarded_environment_keys',
)
_VERIFIER: Any = None


class ReceiptInputError(ValueError):
    """Raised when the receipt or arguments cannot be interpreted at all."""


class ReceiptMismatchError(ValueError):
    """Raised when the receipt or body contradicts the expected binding."""


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    ).encode('utf-8')


def is_within(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return False
    return True


def load_receipt(path: Path, *, repo_root: Path = ROOT) -> dict[str, Any]:
    if not path.exists():
        raise ReceiptInputError(f'receipt does not exist: {path}')
    resolved = path.resolve()
    if is_within(resolved, repo_root):
        raise ReceiptMismatchError(
            'receipt must live outside the repository checkout: ' + str(resolved)
        )
    try:
        payload = json.loads(resolved.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReceiptInputError(f'receipt is not readable JSON: {exc}') from exc
    if not isinstance(payload, dict):
        raise ReceiptInputError('receipt must be a JSON object')
    return payload


def verifier_module() -> Any:
    """Load the producer module so structure validation is not duplicated."""
    global _VERIFIER
    if _VERIFIER is None:
        name = 'verify_repo_for_receipts'
        existing = sys.modules.get(name)
        if existing is not None:
            _VERIFIER = existing
            return _VERIFIER
        spec = importlib.util.spec_from_file_location(name, VERIFIER_PATH)
        if spec is None or spec.loader is None:
            raise ReceiptInputError('cannot load verify_repo.py next to this checker')
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(name, None)
            raise
        _VERIFIER = module
    return _VERIFIER


def validate_production_receipt(receipt: dict[str, Any]) -> None:
    """Require the full receipt structure the producer actually emits."""
    verifier = verifier_module()
    try:
        verifier.validate_receipt_structure(receipt)
    except (verifier.VerificationError, TypeError) as exc:
        raise ReceiptInputError(
            'receipt is not a valid verification receipt: ' + str(exc)
        ) from exc


def file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise ReceiptInputError('cannot read ' + str(path) + ': ' + str(exc)) from exc


def producer_fingerprints() -> dict[str, str]:
    """Digests of the local producer and manifest this receipt must come from."""
    return {
        'runner': file_sha256(VERIFIER_PATH),
        'manifest': file_sha256(MANIFEST_PATH),
    }


def validate_producer_metadata(receipt: dict[str, Any]) -> None:
    """Reject producer metadata that the real verifier never emits."""
    run_id = receipt.get('run_id')
    if not isinstance(run_id, str) or not run_id:
        raise ReceiptInputError('receipt run_id is missing or not a string')
    try:
        uuid.UUID(run_id)
    except ValueError as exc:
        raise ReceiptInputError('receipt run_id is not a UUID: ' + str(exc)) from exc
    stamps: dict[str, datetime] = {}
    for key in ('started_at', 'finished_at'):
        value = receipt.get(key)
        if not isinstance(value, str):
            raise ReceiptInputError('receipt ' + key + ' is missing or not a string')
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ReceiptInputError('receipt ' + key + ' is not an ISO timestamp') from exc
        if parsed.tzinfo is None:
            raise ReceiptInputError('receipt ' + key + ' has no timezone')
        stamps[key] = parsed
    if stamps['finished_at'] < stamps['started_at']:
        raise ReceiptInputError('receipt finished_at precedes started_at')
    fingerprints = producer_fingerprints()
    runner = receipt.get('runner')
    if not isinstance(runner, dict):
        raise ReceiptInputError('receipt runner is missing or malformed')
    for key in ('version', 'path', 'sha256'):
        if not isinstance(runner.get(key), str) or not runner[key]:
            raise ReceiptInputError('receipt runner ' + key + ' is missing')
    if runner['path'] != str(VERIFIER_PATH.relative_to(ROOT)):
        raise ReceiptInputError('receipt runner path is not the local producer')
    if runner['sha256'] != fingerprints['runner']:
        raise ReceiptMismatchError(
            'receipt was produced by a different verify_repo.py'
        )
    manifest = receipt.get('manifest')
    if not isinstance(manifest, dict):
        raise ReceiptInputError('receipt manifest is missing or malformed')
    for key in ('path', 'sha256'):
        if not isinstance(manifest.get(key), str) or not manifest[key]:
            raise ReceiptInputError('receipt manifest ' + key + ' is missing')
    if manifest['path'] != str(MANIFEST_PATH.relative_to(ROOT)):
        raise ReceiptInputError('receipt manifest path is not the versioned manifest')
    if manifest['sha256'] != fingerprints['manifest']:
        raise ReceiptMismatchError('receipt was produced from a different manifest')
    environment = receipt.get('environment')
    if not isinstance(environment, dict):
        raise ReceiptInputError('receipt environment is missing or malformed')
    for key in REQUIRED_ENVIRONMENT_KEYS:
        if key not in environment:
            raise ReceiptInputError('receipt environment is missing ' + key)
    for key in REQUIRED_ENVIRONMENT_KEYS:
        value = environment[key]
        if key == 'forwarded_environment_keys':
            if not isinstance(value, list) or any(
                not isinstance(item, str) for item in value
            ):
                raise ReceiptInputError('receipt environment ' + key + ' is malformed')
        elif not isinstance(value, str) or not value:
            raise ReceiptInputError('receipt environment ' + key + ' is missing')
    if not isinstance(receipt.get('development_mode'), bool):
        raise ReceiptInputError('receipt development_mode is missing or not a boolean')
    gate_error = receipt.get('gate_error')
    if gate_error is not None and (
        not isinstance(gate_error, str) or not gate_error.strip()
    ):
        raise ReceiptInputError('receipt gate_error is malformed')


def git_environment() -> dict[str, str]:
    """Return the minimal environment for git subprocesses.

    Git honours redirect variables such as GIT_DIR, GIT_WORK_TREE, GIT_COMMON_DIR,
    GIT_OBJECT_DIRECTORY, GIT_INDEX_FILE, GIT_ALTERNATE_OBJECT_DIRECTORIES,
    GIT_NAMESPACE and GIT_CONFIG* ahead of -C, so forwarding the caller environment
    would let them inspect a different repository. Only what is needed to locate
    git and read its user configuration crosses the process boundary. Git replace
    refs also rewrite object content, so GIT_NO_REPLACE_OBJECTS is forced on; the
    argv flag in run_git is the second, independent guard.
    """
    environment = {
        key: os.environ[key]
        for key in GIT_ENVIRONMENT_ALLOWLIST
        if key in os.environ and os.environ[key]
    }
    environment.update(GIT_ENVIRONMENT)
    return environment


def run_git(
    checkout_root: Path, arguments: Sequence[str]
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            [*GIT_COMMAND, '-C', str(checkout_root), *arguments],
            check=False,
            capture_output=True,
            env=git_environment(),
        )
    except OSError as exc:
        raise ReceiptInputError(
            'cannot run git to inspect the candidate checkout: ' + str(exc)
        ) from exc


def checkout_top_level(checkout_root: Path) -> Path:
    """Resolve the real work-tree top level of the candidate checkout.

    --repo may point at any directory inside the checkout. Containment (the receipt
    must live outside the checkout) and every later git query must use the checkout
    top level, otherwise a nested --repo would hide a receipt that lives elsewhere
    in the same repository.
    """
    if not checkout_root.is_dir():
        raise ReceiptInputError(
            '--repo/--checkout-root is not a directory: ' + str(checkout_root)
            + '; pass the candidate checkout or an explicit --expect-sha'
        )
    toplevel_run = run_git(checkout_root, ['rev-parse', '--show-toplevel'])
    if toplevel_run.returncode != 0:
        detail = toplevel_run.stderr.decode('utf-8', errors='replace').strip()
        raise ReceiptInputError(
            'cannot bind the receipt to a current candidate: ' + str(checkout_root)
            + ' is not a git work tree'
            + (' (' + detail + ')' if detail else '')
            + '; pass --repo/--checkout-root or an explicit --expect-sha'
        )
    toplevel = toplevel_run.stdout.decode('utf-8', errors='replace').strip()
    if not toplevel:
        raise ReceiptInputError(
            'cannot resolve the candidate checkout top level: ' + str(checkout_root)
            + '; pass --repo/--checkout-root or an explicit --expect-sha'
        )
    resolved = Path(toplevel)
    if not resolved.is_absolute():
        raise ReceiptInputError(
            'candidate checkout top level is not absolute: ' + toplevel
        )
    return resolved.resolve()


def candidate_git_state(checkout_root: Path) -> tuple[str, str]:
    """Return the candidate checkout HEAD commit and tree, or fail closed.

    checkout_root must already be the canonical work-tree top level; evaluate()
    obtains it through checkout_top_level so GIT_* redirects cannot intervene.
    """
    if not checkout_root.is_dir():
        raise ReceiptInputError(
            '--repo/--checkout-root is not a directory: ' + str(checkout_root)
            + '; pass the candidate checkout or an explicit --expect-sha'
        )
    commit_run = run_git(checkout_root, ['rev-parse', '--verify', 'HEAD^{commit}'])
    if commit_run.returncode != 0:
        detail = commit_run.stderr.decode('utf-8', errors='replace').strip()
        raise ReceiptInputError(
            'cannot resolve the candidate git HEAD'
            + (' (' + detail + ')' if detail else '')
            + '; pass an explicit --expect-sha'
        )
    commit = commit_run.stdout.decode('utf-8', errors='replace').strip()
    tree_run = run_git(
        checkout_root, ['rev-parse', '--verify', commit + '^{tree}']
    )
    if tree_run.returncode != 0:
        detail = tree_run.stderr.decode('utf-8', errors='replace').strip()
        raise ReceiptInputError(
            'cannot resolve the candidate git tree'
            + (' (' + detail + ')' if detail else '')
            + '; pass an explicit --expect-sha'
        )
    tree = tree_run.stdout.decode('utf-8', errors='replace').strip()
    if not SHA_PATTERN.match(commit) or not SHA_PATTERN.match(tree):
        raise ReceiptInputError(
            'candidate git HEAD did not resolve to a 40 hex commit and tree'
        )
    return commit, tree


def candidate_manifest_bytes(checkout_root: Path, commit: str) -> bytes:
    blob = run_git(
        checkout_root, ['cat-file', 'blob', commit + ':' + MANIFEST_RELATIVE_PATH]
    )
    if blob.returncode != 0:
        detail = blob.stderr.decode('utf-8', errors='replace').strip()
        raise ReceiptMismatchError(
            'candidate commit ' + commit + ' does not track ' + MANIFEST_RELATIVE_PATH
            + (' (' + detail + ')' if detail else '')
        )
    return blob.stdout


def validate_candidate_binding(
    receipt: dict[str, Any], checkout_root: Path, *, require_head_match: bool
) -> None:
    """Bind the receipt to the candidate checkout instead of its own claims."""
    target = receipt.get('target')
    if not isinstance(target, dict):
        raise ReceiptInputError('receipt target is missing or malformed')
    commit = target.get('commit')
    tree = target.get('tree')
    if not isinstance(commit, str) or not SHA_PATTERN.match(commit):
        raise ReceiptInputError('receipt target commit must be 40 lowercase hex')
    if not isinstance(tree, str) or not SHA_PATTERN.match(tree):
        raise ReceiptInputError('receipt target tree must be 40 lowercase hex')
    head_commit, head_tree = candidate_git_state(checkout_root)
    if require_head_match:
        if head_commit != commit:
            raise ReceiptMismatchError(
                'receipt commit ' + commit + ' is not the current candidate HEAD '
                + head_commit + '; a historical receipt cannot be replayed, pass '
                '--expect-sha only to pin a candidate explicitly'
            )
        if head_tree != tree:
            raise ReceiptMismatchError(
                'receipt tree ' + tree + ' is not the current candidate HEAD tree '
                + head_tree
            )
    manifest = receipt.get('manifest')
    if not isinstance(manifest, dict):
        raise ReceiptInputError('receipt manifest is missing or malformed')
    recorded = manifest.get('sha256')
    if not isinstance(recorded, str) or not DIGEST_PATTERN.match(recorded):
        raise ReceiptInputError('receipt manifest sha256 is not lowercase hex')
    committed = hashlib.sha256(
        candidate_manifest_bytes(checkout_root, commit)
    ).hexdigest()
    if committed != recorded:
        raise ReceiptMismatchError(
            'receipt manifest sha256 does not match the ' + MANIFEST_RELATIVE_PATH
            + ' blob at ' + commit
        )


CHECK_FIELDS = (
    'id',
    'description',
    'command',
    'timeout_seconds',
    'max_output_bytes',
    'started_at',
    'finished_at',
    'duration_seconds',
    'status',
    'returncode',
    'error',
    'stdout',
    'stderr',
)
CAPTURE_FIELDS = (
    'bytes',
    'sha256',
    'captured_bytes',
    'truncated',
    'complete',
    'capture_error',
)
CHECK_STATUSES = ('passed', 'failed', 'timed_out', 'unavailable')
EMPTY_SHA256 = 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'


def selected_check_specs(risk: str) -> list[dict[str, Any]]:
    """Return the manifest checks a final receipt for this risk must contain."""
    verifier = verifier_module()
    try:
        payload = MANIFEST_PATH.read_bytes()
    except OSError as exc:
        raise ReceiptInputError('cannot read the manifest: ' + str(exc)) from exc
    try:
        specs, _digest = verifier.parse_manifest(payload)
        selected = verifier.select_checks(specs, risk)
    except verifier.VerificationError as exc:
        raise ReceiptInputError('manifest is invalid: ' + str(exc)) from exc
    return [
        {
            'id': spec.check_id,
            'description': spec.description,
            'command': list(spec.command),
            'timeout_seconds': spec.timeout_seconds,
            'max_output_bytes': spec.max_output_bytes,
        }
        for spec in selected
    ]


def parse_check_stamp(value: Any, where: str) -> datetime:
    if not isinstance(value, str):
        raise ReceiptInputError(where + ' is missing or not a string')
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ReceiptInputError(where + ' is not an ISO timestamp') from exc
    if parsed.tzinfo is None:
        raise ReceiptInputError(where + ' has no timezone')
    return parsed


def require_count(value: Any, where: str, *, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ReceiptInputError(where + ' must be a non-negative integer')
    if maximum is not None and value > maximum:
        raise ReceiptInputError(where + ' exceeds ' + str(maximum))
    return value


def validate_capture(
    check: dict[str, Any], stream: str, where: str, max_output_bytes: int
) -> None:
    capture = check.get(stream)
    if not isinstance(capture, dict):
        raise ReceiptInputError(where + ' ' + stream + ' is malformed')
    for key in CAPTURE_FIELDS:
        if key not in capture:
            raise ReceiptInputError(where + ' ' + stream + ' is missing ' + key)
    total = require_count(capture['bytes'], where + ' ' + stream + ' bytes')
    captured = require_count(
        capture['captured_bytes'], where + ' ' + stream + ' captured_bytes'
    )
    require_count(
        captured,
        where + ' ' + stream + ' captured_bytes',
        maximum=max_output_bytes,
    )
    if captured > total:
        raise ReceiptInputError(
            where + ' ' + stream + ' captured more bytes than it received'
        )
    checksum = capture['sha256']
    if not isinstance(checksum, str) or not DIGEST_PATTERN.match(checksum):
        raise ReceiptInputError(where + ' ' + stream + ' sha256 is not lowercase hex')
    if total == 0 and checksum != EMPTY_SHA256:
        raise ReceiptInputError(
            where + ' ' + stream + ' has the wrong digest for an empty stream'
        )
    truncated = capture['truncated']
    complete = capture['complete']
    if not isinstance(truncated, bool) or not isinstance(complete, bool):
        raise ReceiptInputError(where + ' ' + stream + ' flags are not booleans')
    if truncated != (total > captured):
        raise ReceiptInputError(
            where + ' ' + stream + ' truncated flag contradicts the byte counts'
        )
    capture_error = capture['capture_error']
    if capture_error is not None and (
        not isinstance(capture_error, str) or not capture_error.strip()
    ):
        raise ReceiptInputError(where + ' ' + stream + ' capture_error is malformed')
    if complete != (capture_error is None):
        raise ReceiptInputError(
            where + ' ' + stream + ' complete flag contradicts capture_error'
        )


def validate_check_producer_fields(check: dict[str, Any], where: str) -> None:
    """Reject check values the real verifier cannot emit."""
    description = check.get('description')
    if not isinstance(description, str) or not description:
        raise ReceiptInputError(where + ' description is missing')
    timeout = check.get('timeout_seconds')
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ReceiptInputError(where + ' timeout_seconds is invalid')
    max_output = check.get('max_output_bytes')
    if (
        isinstance(max_output, bool)
        or not isinstance(max_output, int)
        or max_output <= 0
    ):
        raise ReceiptInputError(where + ' max_output_bytes is invalid')
    started = parse_check_stamp(check.get('started_at'), where + ' started_at')
    finished = parse_check_stamp(check.get('finished_at'), where + ' finished_at')
    if finished < started:
        raise ReceiptInputError(where + ' finished_at precedes started_at')
    duration = check.get('duration_seconds')
    if (
        isinstance(duration, bool)
        or not isinstance(duration, (int, float))
        or (isinstance(duration, float) and not math.isfinite(duration))
        or duration < 0
    ):
        raise ReceiptInputError(where + ' duration_seconds is invalid')
    status = check.get('status')
    if status not in CHECK_STATUSES:
        raise ReceiptInputError(where + ' has an unknown status')
    returncode = check.get('returncode')
    if returncode is not None and (
        isinstance(returncode, bool) or not isinstance(returncode, int)
    ):
        raise ReceiptInputError(where + ' returncode is invalid')
    if status == 'passed' and returncode != 0:
        raise ReceiptInputError(where + ' passed without returncode 0')
    if status in ('timed_out', 'unavailable') and returncode is not None:
        raise ReceiptInputError(where + ' ' + status + ' with a returncode')
    error = check.get('error')
    if error is not None and (not isinstance(error, str) or not error.strip()):
        raise ReceiptInputError(where + ' error is malformed')
    for stream in ('stdout', 'stderr'):
        validate_capture(check, stream, where, max_output)
    if status == 'passed':
        for stream in ('stdout', 'stderr'):
            if not check[stream]['complete']:
                raise ReceiptInputError(
                    where + ' passed with an incomplete ' + stream + ' capture'
                )


def validate_manifest_selection(receipt: dict[str, Any], risk: str) -> None:
    """Require exactly the checks this manifest selects for the risk."""
    verifier = verifier_module()
    version = receipt.get('runner', {}).get('version')
    if version != verifier.RUNNER_VERSION:
        raise ReceiptMismatchError(
            'receipt runner version ' + str(version) + ' is not the local runner version '
            + str(verifier.RUNNER_VERSION)
        )
    expected = selected_check_specs(risk)
    checks = receipt.get('checks')
    if not isinstance(checks, list):
        raise ReceiptInputError('receipt checks are missing or malformed')
    if len(checks) != len(expected):
        raise ReceiptMismatchError(
            'receipt records ' + str(len(checks)) + ' checks but the manifest selects '
            + str(len(expected)) + ' for ' + risk
        )
    for index, (check, spec) in enumerate(zip(checks, expected)):
        where = 'receipt checks[' + str(index) + ']'
        if not isinstance(check, dict):
            raise ReceiptInputError(where + ' is malformed')
        for key in CHECK_FIELDS:
            if key not in check:
                raise ReceiptInputError(where + ' is missing ' + key)
        validate_check_producer_fields(check, where)
        if check.get('id') != spec['id']:
            raise ReceiptMismatchError(
                where + ' is ' + str(check.get('id')) + ', not the manifest check '
                + str(spec['id'])
            )
        if check.get('description') != spec['description']:
            raise ReceiptMismatchError(where + ' has a different description')
        if check.get('command') != spec['command']:
            raise ReceiptMismatchError(where + ' does not run the manifest command')
        if check.get('timeout_seconds') != spec['timeout_seconds']:
            raise ReceiptMismatchError(where + ' has a different timeout')
        if check.get('max_output_bytes') != spec['max_output_bytes']:
            raise ReceiptMismatchError(where + ' has a different output cap')


def recompute_digest(receipt: dict[str, Any]) -> str:
    candidate = dict(receipt)
    digest = candidate.pop('receipt_digest', None)
    if not isinstance(digest, dict):
        raise ReceiptInputError('receipt_digest is missing or malformed')
    if digest.get('algorithm') != 'sha256':
        raise ReceiptInputError('receipt_digest algorithm must be sha256')
    if digest.get('scope') != 'canonical receipt without receipt_digest':
        raise ReceiptInputError(
            'receipt_digest scope must be the canonical receipt without receipt_digest'
        )
    recorded = digest.get('value')
    if not isinstance(recorded, str) or not DIGEST_PATTERN.match(recorded):
        raise ReceiptInputError('receipt_digest value must be 64 lowercase hex')
    expected = hashlib.sha256(canonical_json(candidate)).hexdigest()
    if recorded != expected:
        raise ReceiptMismatchError('receipt digest does not match its content')
    return recorded


def receipt_facts(
    receipt: dict[str, Any],
    *,
    expected_sha: str | None,
    expected_risk: str | None,
) -> dict[str, Any]:
    if receipt.get('schema_version') != RECEIPT_SCHEMA_VERSION:
        raise ReceiptInputError(
            'receipt schema_version must be ' + str(RECEIPT_SCHEMA_VERSION)
        )
    digest = recompute_digest(receipt)
    validate_production_receipt(receipt)
    validate_producer_metadata(receipt)
    if expected_risk is None:
        raise ReceiptInputError(
            '--expect-risk is required: a receipt must satisfy the risk level it claims'
        )
    risk_levels = tuple(verifier_module().RISK_LEVELS)
    if expected_risk not in risk_levels:
        raise ReceiptInputError('--expect-risk must be one of ' + ', '.join(risk_levels))
    recorded_risk = receipt.get('risk')
    if recorded_risk != expected_risk:
        raise ReceiptMismatchError(
            'receipt risk ' + str(recorded_risk) + ' does not satisfy the expected '
            + expected_risk
        )
    validate_manifest_selection(receipt, expected_risk)
    target = receipt.get('target')
    if not isinstance(target, dict):
        raise ReceiptInputError('receipt target is missing or malformed')
    for key in REQUIRED_TARGET_KEYS:
        if key not in target:
            raise ReceiptInputError('receipt target is missing ' + key)
    commit = target.get('commit')
    if not isinstance(commit, str) or not SHA_PATTERN.match(commit):
        raise ReceiptInputError('receipt target commit must be 40 lowercase hex')
    if expected_sha is not None:
        if not SHA_PATTERN.match(expected_sha):
            raise ReceiptInputError('--expect-sha must be 40 lowercase hex')
        if expected_sha != commit:
            raise ReceiptMismatchError(
                'expected SHA ' + expected_sha + ' differs from receipt commit ' + commit
            )
    if not isinstance(receipt.get('overall_status'), str):
        raise ReceiptInputError('receipt overall_status is missing or not a string')
    if not isinstance(receipt.get('final_gate_eligible'), bool):
        raise ReceiptInputError('receipt final_gate_eligible is missing or not a boolean')
    summary = receipt.get('summary')
    if not isinstance(summary, dict):
        raise ReceiptInputError('receipt summary is missing or malformed')
    for key in ('passed', 'failed', 'timed_out', 'unavailable'):
        value = summary.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ReceiptInputError(
                'receipt summary ' + key + ' is missing or not an integer'
            )
    for key in ('clean', 'stable_during_run'):
        if not isinstance(target.get(key), bool):
            raise ReceiptInputError(
                'receipt target ' + key + ' is missing or not a boolean'
            )
    post_check = target.get('post_check')
    if not isinstance(post_check, dict) or not isinstance(post_check.get('clean'), bool):
        raise ReceiptInputError('receipt target post_check is missing or malformed')
    problems: list[str] = []
    if receipt.get('overall_status') != 'passed':
        problems.append('receipt overall_status is not passed')
    if receipt.get('final_gate_eligible') is not True:
        problems.append('receipt is not eligible as a final gate')
    if target.get('clean') is not True:
        problems.append('target was not a clean checkout')
    if not isinstance(post_check, dict) or post_check.get('clean') is not True:
        problems.append('target was not clean after the run')
    if target.get('stable_during_run') is not True:
        problems.append('target changed during the run')
    for key in ('failed', 'timed_out', 'unavailable'):
        if summary[key] != 0:
            problems.append('summary reports ' + key)
    if summary['passed'] <= 0:
        problems.append('summary reports no passed checks')
    if problems:
        raise ReceiptMismatchError('; '.join(problems))
    return {
        'sha': commit,
        'digest': digest,
        'passed': summary['passed'],
        'risk': recorded_risk,
    }


def records_hex_value(body: str, value: str) -> bool:
    """Match the value as a whole hex token, not a substring of a longer one."""
    return re.search(r'(?<![0-9a-fA-F])' + re.escape(value) + r'(?![0-9a-fA-F])', body) is not None


def check_body(body: str, *, sha: str, digest: str) -> list[str]:
    missing: list[str] = []
    if not records_hex_value(body, sha):
        missing.append('body does not record the receipt SHA ' + sha)
    if not records_hex_value(body, digest):
        missing.append('body does not record the receipt digest ' + digest)
    return missing


def evaluate(
    receipt_path: Path,
    body_path: Path,
    *,
    expected_sha: str | None = None,
    expected_risk: str | None = None,
    repo_root: Path = ROOT,
    checkout_root: Path | None = None,
) -> dict[str, Any]:
    default_binding = expected_sha is None
    binding_root = checkout_root
    if binding_root is None and default_binding:
        binding_root = repo_root
    if binding_root is not None:
        binding_root = checkout_top_level(binding_root)
        repo_root = binding_root
    receipt = load_receipt(receipt_path, repo_root=repo_root)
    facts = receipt_facts(
        receipt, expected_sha=expected_sha, expected_risk=expected_risk
    )
    if binding_root is not None:
        validate_candidate_binding(
            receipt, binding_root, require_head_match=default_binding
        )
    try:
        body = body_path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise ReceiptInputError(f'body file is not readable: {exc}') from exc
    missing = check_body(body, sha=facts['sha'], digest=facts['digest'])
    if missing:
        raise ReceiptMismatchError('; '.join(missing))
    return {
        'ok': True,
        'sha': facts['sha'],
        'digest': facts['digest'],
        'passed': facts['passed'],
        'risk': facts['risk'],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            'Bind a verification receipt to one fixed SHA or to the current '
            'candidate checkout, and to a PR body.'
        ),
    )
    parser.add_argument('--receipt', required=True, help='receipt JSON outside the checkout')
    parser.add_argument('--pr-body', required=True, help='PR or Issue body text file')
    parser.add_argument(
        '--expect-sha',
        help=(
            'fixed 40 hex commit the receipt must bind to; without it the receipt '
            'must match the current candidate checkout HEAD'
        ),
    )
    parser.add_argument(
        '--repo',
        '--checkout-root',
        dest='repo',
        help=(
            'candidate checkout whose git HEAD commit/tree and committed manifest '
            'must match the receipt (defaults to this checkout; if it cannot be '
            'discovered, pass an explicit --expect-sha)'
        ),
    )
    parser.add_argument(
        '--expect-risk',
        required=True,
        help='risk level the receipt must have been produced for (for example R2)',
    )
    parser.add_argument('--json', action='store_true', help='emit a JSON result')
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    checkout_root = Path(arguments.repo) if arguments.repo else None
    try:
        result = evaluate(
            Path(arguments.receipt),
            Path(arguments.pr_body),
            expected_sha=arguments.expect_sha,
            expected_risk=arguments.expect_risk,
            repo_root=checkout_root if checkout_root is not None else ROOT,
            checkout_root=checkout_root,
        )
    except ReceiptInputError as exc:
        if arguments.json:
            print(json.dumps({'ok': False, 'error': str(exc), 'kind': 'input'}))
        else:
            print('Receipt binding input error: ' + str(exc), file=sys.stderr)
        return 2
    except ReceiptMismatchError as exc:
        if arguments.json:
            print(json.dumps({'ok': False, 'error': str(exc), 'kind': 'mismatch'}))
        else:
            print('Receipt binding mismatch: ' + str(exc), file=sys.stderr)
        return 1
    if arguments.json:
        print(json.dumps(result))
    else:
        print(
            'Receipt binding verified: ' + result['sha']
            + ' with digest ' + result['digest']
            + ' at risk ' + str(result['risk'])
            + ' (' + str(result['passed']) + ' checks passed)'
        )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
