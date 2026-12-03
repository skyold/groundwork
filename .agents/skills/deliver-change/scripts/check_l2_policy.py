#!/usr/bin/env python3
"""Deterministic L2 policy bundle and lock verification (ADR-011, D-100 phase 1).

The L2 policy bundle names the files that carry this project's non-negotiable
rules (capital boundaries, R0-R3, permission matrix, G0-G7 gates) together with
each file's SHA-256. The lock file holds the expected canonical digest of the
whole bundle. This script recomputes the bundle from the working tree and fails
closed when anything is missing, unreadable or different.

Three-stage L2 updates (Issue #36 item 2). An L2 content change needs a digest
the lock already accepts, but the content change itself must not touch the lock
(exit 72). The lock's optional "pending" block closes that deadlock:

  1. --register records a human-confirmed next digest in the lock (a lock-clean
     change: no L2 content may move in the same change);
  2. the content change edits the L2 files and the bundle, leaving the lock
     untouched; verification accepts the tree because its digest is the
     registered pending digest;
  3. --settle promotes a consumed pending digest into the lock (again a
     lock-clean change), after which the tree is sealed again.

The script is dependency-free: no network, no subprocesses, no environment
configuration other than the secret-free defaults. There is deliberately no
flag, environment variable or adapter hook that skips the check.

Exit codes:
  0   verified (or --print-digest / --print-candidate-digest /
      --changed-files / --register / --settle passed)
  70  caller or configuration error (unknown flag, forbidden environment
      override, invalid bundle path, unknown schema key, missing register
      metadata)
  71  integrity failure (missing or unreadable file, hash mismatch, malformed
      bundle/lock/pending block, unknown schema version, digest that is neither
      sealed nor registered)
  72  self-sign violation: the changed set contains an L2 content file and the
      lock file together
  73  pending conflict: registering a digest that is already sealed, or
      registering again while a pending digest is not settled
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import sys
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_CONFIG = 70
EXIT_INTEGRITY = 71
EXIT_SELF_SIGN = 72
EXIT_CONFLICT = 73

BUNDLE_REL = ".agents/policy/l2-policy.bundle.json"
LOCK_REL = ".agents/policy/l2-policy.lock.json"

# The v1 policy scope confirmed by the project user (Issue #33, ADR-011, D-100).
# It is a mechanical constant: a policy-file change cannot shrink the set.
L2_PATHS_V1 = (
    "AGENTS.md", "doc/00_project_charter.md", "doc/01_personal_operating_model.md",
    "doc/03_risk_execution_ledger_and_operations.md",
    "doc/05_delivery_roadmap_and_gates.md", "doc/06_decision_register.md",
)
DIGEST_DOMAIN = "l2-policy-bundle-v1"
ALGORITHM = "sha256"
BUNDLE_SCHEMA_VERSION = 1
# Schema 2 adds the optional "pending" block (Issue #36 item 2). Schema 1 locks:
# silently reading a v1 lock would hide that its update path was unsupported.
LOCK_SCHEMA_VERSION = 2

BUNDLE_KEYS = frozenset({"schema_version", "algorithm", "files"})
FILE_KEYS = frozenset({"path", "sha256"})
PENDING_KEYS = frozenset(
    {"bundle_digest", "registered_at", "confirmed_by", "reason", "decision_refs", "issue"}
)
LOCK_KEYS = frozenset(
    {
        "schema_version",
        "algorithm",
        "bundle_digest",
        "locked_at",
        "confirmed_by",
        "reason",
        "decision_refs",
        "issue",
        "pending",
    }
)

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Environment variables that would look like a bypass switch. Any L2_POLICY_*
# key is rejected as well, so a future "L2_POLICY_SKIP" cannot silently appear.
FORBIDDEN_ENV_KEYS = (
    "L2_POLICY_SKIP",
    "L2_POLICY_IGNORE",
    "L2_POLICY_OVERRIDE",
    "L2_POLICY_DISABLE",
    "L2_POLICY_BYPASS",
    "SKIP_L2_POLICY",
    "NO_L2_POLICY",
)


class PolicyError(Exception):
    """A fail-closed policy error carrying the process exit code."""

    def __init__(self, message: str, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def repo_root() -> Path:
    """Repository root, derived from this script's location."""
    return Path(__file__).resolve().parents[4]


def fail(message: str, exit_code: int) -> None:
    raise PolicyError(message, exit_code)


def load_json(root: Path, relative: str, kind: str) -> Any:
    path = root / relative
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        fail(f"{kind} unreadable: {relative}: {exc}", EXIT_INTEGRITY)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        fail(f"{kind} is not valid JSON: {relative}: {exc}", EXIT_INTEGRITY)


def reject_unknown_keys(document: dict[str, Any], allowed: frozenset[str], kind: str) -> None:
    unknown = sorted(set(document) - set(allowed))
    if unknown:
        fail(
            f"{kind} has unknown keys: {', '.join(unknown)} (fail-closed; "
            "extend schema_version instead of adding fields silently)",
            EXIT_CONFIG,
        )


def require_keys(document: dict[str, Any], allowed: frozenset[str], required: frozenset[str], kind: str) -> None:
    missing = sorted(set(required) - set(document))
    if missing:
        fail(f"{kind} is missing required keys: {', '.join(missing)}", EXIT_INTEGRITY)


def checked_relative_path(root: Path, relative: Any) -> str:
    if not isinstance(relative, str) or not relative:
        fail("bundle file path must be a non-empty string", EXIT_INTEGRITY)
    if relative.startswith("/") or "\\" in relative:
        fail(f"bundle file path must be a relative POSIX path: {relative!r}", EXIT_CONFIG)
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in relative):
        fail(f"bundle file path must not contain control characters: {relative!r}", EXIT_CONFIG)
    normalized = posixpath.normpath(relative)
    if normalized != relative or normalized == ".." or normalized.startswith("../"):
        fail(f"bundle file path escapes the repository: {relative!r}", EXIT_CONFIG)
    if relative in (BUNDLE_REL, LOCK_REL):
        fail(f"bundle must not lock the policy files themselves: {relative}", EXIT_CONFIG)
    resolved = Path(os.path.realpath(root / relative))
    try:
        resolved.relative_to(Path(os.path.realpath(root)))
    except ValueError:
        fail(f"bundle file path resolves outside the repository: {relative}", EXIT_CONFIG)
    current = Path(os.path.realpath(root))
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            fail(f"bundle file must not be a symlink: {relative}", EXIT_CONFIG)
    return relative


def parse_bundle(root: Path) -> list[tuple[str, str]]:
    """Return the validated (path, sha256) entries sorted by path."""
    document = load_json(root, BUNDLE_REL, "L2 policy bundle")
    if not isinstance(document, dict):
        fail("L2 policy bundle must be a JSON object", EXIT_INTEGRITY)
    reject_unknown_keys(document, BUNDLE_KEYS, "L2 policy bundle")
    require_keys(document, BUNDLE_KEYS, BUNDLE_KEYS, "L2 policy bundle")
    version = document.get("schema_version")
    if isinstance(version, bool) or version != BUNDLE_SCHEMA_VERSION:
        fail(f"L2 policy bundle schema_version must be {BUNDLE_SCHEMA_VERSION}", EXIT_INTEGRITY)
    if document.get("algorithm") != ALGORITHM:
        fail(f"L2 policy bundle algorithm must be {ALGORITHM}", EXIT_INTEGRITY)
    files = document.get("files")
    if not isinstance(files, list) or not files:
        fail("L2 policy bundle files must be a non-empty array", EXIT_INTEGRITY)

    entries: dict[str, str] = {}
    for index, entry in enumerate(files):
        if not isinstance(entry, dict):
            fail(f"L2 policy bundle files[{index}] must be an object", EXIT_INTEGRITY)
        reject_unknown_keys(entry, FILE_KEYS, f"L2 policy bundle files[{index}]")
        require_keys(entry, FILE_KEYS, FILE_KEYS, f"L2 policy bundle files[{index}]")
        path = checked_relative_path(root, entry.get("path"))
        digest = entry.get("sha256")
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            fail(f"L2 policy bundle files[{index}].sha256 must be 64 lowercase hex characters", EXIT_INTEGRITY)
        if path in entries:
            fail(f"L2 policy bundle lists {path} more than once", EXIT_INTEGRITY)
        entries[path] = digest
    drift = sorted(set(entries) ^ set(L2_PATHS_V1))
    if drift:
        fail("L2 policy bundle must list exactly the user-confirmed v1 policy files; "
             f"scope drift={drift} needs a schema/governance update", EXIT_CONFIG)
    return sorted(entries.items())


def validate_pending_block(pending: Any) -> dict[str, Any]:
    if not isinstance(pending, dict):
        fail("L2 policy lock pending must be an object", EXIT_INTEGRITY)
    reject_unknown_keys(pending, PENDING_KEYS, "L2 policy lock pending")
    require_keys(pending, PENDING_KEYS, PENDING_KEYS, "L2 policy lock pending")
    digest = pending.get("bundle_digest")
    if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
        fail("L2 policy lock pending bundle_digest must be 64 lowercase hex characters", EXIT_INTEGRITY)
    registered_at = pending.get("registered_at")
    if not isinstance(registered_at, str) or not DATE_RE.fullmatch(registered_at):
        fail("L2 policy lock pending registered_at must be YYYY-MM-DD", EXIT_INTEGRITY)
    for key in ("confirmed_by", "reason", "issue"):
        value = pending.get(key)
        if not isinstance(value, str) or not value.strip():
            fail(f"L2 policy lock pending {key} must be a non-empty string", EXIT_INTEGRITY)
    refs = pending.get("decision_refs")
    if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) and ref for ref in refs):
        fail("L2 policy lock pending decision_refs must be a non-empty array of strings", EXIT_INTEGRITY)
    return pending


def parse_lock(root: Path) -> dict[str, Any]:
    document = load_json(root, LOCK_REL, "L2 policy lock")
    if not isinstance(document, dict):
        fail("L2 policy lock must be a JSON object", EXIT_INTEGRITY)
    reject_unknown_keys(document, LOCK_KEYS, "L2 policy lock")
    require_keys(document, LOCK_KEYS, LOCK_KEYS - {"pending"}, "L2 policy lock")
    version = document.get("schema_version")
    if isinstance(version, bool) or version != LOCK_SCHEMA_VERSION:
        fail(f"L2 policy lock schema_version must be {LOCK_SCHEMA_VERSION}", EXIT_INTEGRITY)
    if document.get("algorithm") != ALGORITHM:
        fail(f"L2 policy lock algorithm must be {ALGORITHM}", EXIT_INTEGRITY)
    digest = document.get("bundle_digest")
    if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
        fail("L2 policy lock bundle_digest must be 64 lowercase hex characters", EXIT_INTEGRITY)
    locked_at = document.get("locked_at")
    if not isinstance(locked_at, str) or not DATE_RE.fullmatch(locked_at):
        fail("L2 policy lock locked_at must be YYYY-MM-DD", EXIT_INTEGRITY)
    if not isinstance(document.get("confirmed_by"), str) or not document["confirmed_by"].strip():
        fail("L2 policy lock confirmed_by must name the human who confirmed it", EXIT_INTEGRITY)
    if not isinstance(document.get("reason"), str) or not document["reason"].strip():
        fail("L2 policy lock reason must be non-empty", EXIT_INTEGRITY)
    refs = document.get("decision_refs")
    if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) and ref for ref in refs):
        fail("L2 policy lock decision_refs must be a non-empty array of strings", EXIT_INTEGRITY)
    if not isinstance(document.get("issue"), str) or not document["issue"].strip():
        fail("L2 policy lock issue must reference the approving Issue", EXIT_INTEGRITY)
    if "pending" in document:
        validate_pending_block(document["pending"])
    return document


def sha256_file(path: Path) -> str:
    try:
        payload = path.read_bytes()
    except OSError as exc:
        fail(f"L2 file unreadable: {path}: {exc}", EXIT_INTEGRITY)
    return hashlib.sha256(payload).hexdigest()


def bundle_digest(entries: list[tuple[str, str]]) -> str:
    """Canonical digest over the sorted (path, sha256) pairs."""
    digest = hashlib.sha256()
    digest.update((DIGEST_DOMAIN + "\n").encode("utf-8"))
    for path, file_digest in sorted(entries):
        digest.update(f"{path}\n{file_digest}\n".encode("utf-8"))
    return digest.hexdigest()


def compute_current(root: Path) -> tuple[list[tuple[str, str]], str]:
    """Verify every listed file and recompute the bundle digest."""
    declared = parse_bundle(root)
    actual: list[tuple[str, str]] = []
    for path, expected in declared:
        real = sha256_file(root / path)
        if real != expected:
            fail(
                f"L2 file digest mismatch: {path}: bundle={expected} actual={real}",
                EXIT_INTEGRITY,
            )
        actual.append((path, real))
    return actual, bundle_digest(actual)


def candidate_digest(root: Path) -> tuple[list[tuple[str, str]], str]:
    """Digest of the working-tree L2 files, ignoring stale bundle entries.

    Registration needs the digest of an intended change, so the bundle cannot be
    trusted for that computation. The result is explicitly *not* a pass: it only
    names what the next change would produce.
    """
    entries = [(path, sha256_file(root / path)) for path in L2_PATHS_V1]
    return entries, bundle_digest(entries)


def normalize_changed(path: str) -> str:
    cleaned = path.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def read_changed_files(root: Path, source: str) -> list[str]:
    if source == "-":
        text = sys.stdin.read()
    else:
        try:
            text = (root / source).read_text(encoding="utf-8") if not os.path.isabs(source) else Path(source).read_text(encoding="utf-8")
        except OSError as exc:
            fail(f"changed-files input unreadable: {source}: {exc}", EXIT_CONFIG)
    return [normalize_changed(line) for line in text.splitlines() if line.strip()]


def check_self_sign(root: Path, changed: list[str]) -> None:
    parse_bundle(root)
    changed_set = set(changed)
    both = sorted(set(L2_PATHS_V1) & changed_set)
    if both and LOCK_REL in changed_set:
        fail(
            "self-sign violation: this change updates L2 content ("
            + ", ".join(both)
            + ") together with the lock digest; register the next digest and settle "
            "it in separate, human-confirmed changes",
            EXIT_SELF_SIGN,
        )


def write_json_atomic(root: Path, relative: str, document: Any) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def register_next_digest(root: Path, args: argparse.Namespace) -> int:
    for flag, value in (
        ("--next-digest", args.next_digest),
        ("--confirmed-by", args.confirmed_by),
        ("--approval-ref", args.approval_ref),
        ("--issue", args.issue),
        ("--reason", args.reason),
        ("--registered-at", args.registered_at),
    ):
        if not isinstance(value, str) or not value.strip():
            fail(f"--register requires {flag}", EXIT_CONFIG)
    next_digest = args.next_digest.strip()
    if not SHA256_RE.fullmatch(next_digest):
        fail("--next-digest must be 64 lowercase hex characters", EXIT_CONFIG)
    if not DATE_RE.fullmatch(args.registered_at.strip()):
        fail("--registered-at must be YYYY-MM-DD", EXIT_CONFIG)

    _, current_digest = compute_current(root)
    lock = parse_lock(root)
    if current_digest != lock["bundle_digest"]:
        fail(
            "register only on a tree whose L2 content matches the lock: computed "
            f"{current_digest} != locked {lock['bundle_digest']}; settle the previous "
            "change or revert this content first",
            EXIT_INTEGRITY,
        )
    if next_digest == lock["bundle_digest"]:
        fail("--next-digest is already sealed by the lock; nothing to pre-register", EXIT_CONFLICT)
    if "pending" in lock:
        fail(
            "a pending digest is not settled yet: "
            f"{lock['pending']['bundle_digest']}; settle it before registering another",
            EXIT_CONFLICT,
        )
    registered = {
        "schema_version": LOCK_SCHEMA_VERSION,
        "algorithm": ALGORITHM,
        "bundle_digest": lock["bundle_digest"],
        "locked_at": lock["locked_at"],
        "confirmed_by": lock["confirmed_by"],
        "reason": lock["reason"],
        "decision_refs": list(lock["decision_refs"]),
        "issue": lock["issue"],
        "pending": {
            "bundle_digest": next_digest,
            "registered_at": args.registered_at.strip(),
            "confirmed_by": args.confirmed_by.strip(),
            "reason": args.reason.strip(),
            "decision_refs": [args.approval_ref.strip()],
            "issue": args.issue.strip(),
        },
    }
    write_json_atomic(root, LOCK_REL, registered)
    emit(
        {
            "overall": "passed",
            "mode": "register",
            "registered_digest": next_digest,
            "pending_registered": True,
            "confirmed_by": args.confirmed_by.strip(),
        },
        args.json,
        "L2 next digest registered: " + next_digest + "\n"
        f"  confirmed_by: {args.confirmed_by.strip()} (approval_ref {args.approval_ref.strip()})\n"
        "  the lock still seals " + lock["bundle_digest"] + "; change the content next",
    )
    return EXIT_OK


def settle_pending_digest(root: Path, args: argparse.Namespace) -> int:
    settled_at = (args.settled_at or "").strip()
    if not DATE_RE.fullmatch(settled_at):
        fail("--settle requires --settled-at YYYY-MM-DD", EXIT_CONFIG)
    lock = parse_lock(root)
    pending = lock.get("pending")
    if not isinstance(pending, dict):
        fail("the lock has no pending digest to settle", EXIT_CONFLICT)
    _, digest = compute_current(root)
    if digest != pending["bundle_digest"]:
        fail(
            f"the working tree computes {digest}, not the pending digest "
            f"{pending['bundle_digest']}; settle only a consumed pending change",
            EXIT_INTEGRITY,
        )
    settled = {
        "schema_version": LOCK_SCHEMA_VERSION,
        "algorithm": ALGORITHM,
        "bundle_digest": digest,
        "locked_at": settled_at,
        "confirmed_by": pending["confirmed_by"],
        "reason": pending["reason"],
        "decision_refs": list(dict.fromkeys(list(lock["decision_refs"]) + list(pending["decision_refs"]))),
        "issue": pending["issue"],
    }
    write_json_atomic(root, LOCK_REL, settled)
    emit(
        {
            "overall": "passed",
            "mode": "settle",
            "l2_policy_digest": digest,
            "pending_registered": False,
        },
        args.json,
        "L2 pending digest settled: " + digest + "\n"
        f"  confirmed_by: {pending['confirmed_by']} (registered_at {pending['registered_at']})",
    )
    return EXIT_OK


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        fail(f"invalid invocation: {message}", EXIT_CONFIG)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = _Parser(description=__doc__, add_help=True)
    parser.add_argument("--json", action="store_true", help="emit a machine-readable result")
    parser.add_argument("--print-digest", action="store_true", help="print the sealed digest of the current L2 files")
    parser.add_argument("--print-candidate-digest", action="store_true", dest="print_candidate_digest", help="print the digest the working tree would produce (registration input, not a pass)")
    parser.add_argument("--changed-files", default=None, metavar="PATH_OR_-", help="file list used for the self-sign check")
    parser.add_argument("--register", action="store_true", help="record a human-confirmed next digest in the lock")
    parser.add_argument("--settle", action="store_true", help="promote a consumed pending digest into the lock")
    parser.add_argument("--next-digest", default=None, help="digest of the intended L2 change (register only)")
    parser.add_argument("--confirmed-by", default=None, help="human who confirmed the next digest")
    parser.add_argument("--approval-ref", default=None, help="stable reference to the human confirmation")
    parser.add_argument("--issue", default=None, help="Issue that tracks the registered change")
    parser.add_argument("--reason", default=None, help="why the next digest is approved")
    parser.add_argument("--registered-at", default=None, help="registration date YYYY-MM-DD")
    parser.add_argument("--settled-at", default=None, help="settlement date YYYY-MM-DD")
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        fail(f"unknown arguments rejected: {' '.join(unknown)}", EXIT_CONFIG)
    selected = [
        flag
        for flag, active in (
            ("--print-digest", args.print_digest),
            ("--print-candidate-digest", args.print_candidate_digest),
            ("--changed-files", args.changed_files is not None),
            ("--register", args.register),
            ("--settle", args.settle),
        )
        if active
    ]
    if len(selected) > 1:
        fail(f"modes are mutually exclusive: {' '.join(selected)}", EXIT_CONFIG)
    if not selected:
        stray = [
            flag
            for flag, value in (
                ("--next-digest", args.next_digest),
                ("--confirmed-by", args.confirmed_by),
                ("--approval-ref", args.approval_ref),
                ("--issue", args.issue),
                ("--reason", args.reason),
                ("--registered-at", args.registered_at),
            )
            if value is not None
        ]
        if stray:
            fail(f"{', '.join(stray)} require --register", EXIT_CONFIG)
    if args.settled_at is not None and not args.settle:
        fail("--settled-at requires --settle", EXIT_CONFIG)
    return args


def reject_environment_overrides() -> None:
    for key in os.environ:
        if key in FORBIDDEN_ENV_KEYS or key.startswith("L2_POLICY_") or key.startswith("SKIP_L2"):
            fail(f"forbidden environment override: {key} (the L2 check cannot be disabled)", EXIT_CONFIG)


def emit(document: dict[str, Any], as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(document, ensure_ascii=False, sort_keys=True))
    else:
        print(text)


def run(argv: list[str]) -> int:
    args = parse_args(argv)
    reject_environment_overrides()
    root = repo_root()

    if args.print_digest:
        entries, digest = compute_current(root)
        emit(
            {"overall": "passed", "mode": "print-digest", "files": len(entries), "l2_policy_digest": digest},
            args.json,
            digest,
        )
        return EXIT_OK

    if args.print_candidate_digest:
        entries, digest = candidate_digest(root)
        emit(
            {
                "overall": "passed",
                "mode": "print-candidate-digest",
                "files": len(entries),
                "candidate_digest": digest,
                "note": "candidate only: this digest is not sealed and does not mean the tree passes",
            },
            args.json,
            digest,
        )
        return EXIT_OK

    if args.register:
        return register_next_digest(root, args)

    if args.settle:
        return settle_pending_digest(root, args)

    if args.changed_files is not None:
        changed = read_changed_files(root, args.changed_files)
        check_self_sign(root, changed)
        emit(
            {"overall": "passed", "mode": "changed-files", "changed": len(changed)},
            args.json,
            f"L2 self-sign check: OK ({len(changed)} changed files; no L2 content + lock co-change)",
        )
        return EXIT_OK

    entries, digest = compute_current(root)
    lock = parse_lock(root)
    pending = lock.get("pending")
    if lock["bundle_digest"] == digest:
        emit(
            {
                "overall": "passed",
                "mode": "verify",
                "files": len(entries),
                "l2_policy_digest": digest,
                "lock_digest": lock["bundle_digest"],
                "locked_at": lock["locked_at"],
                "confirmed_by": lock["confirmed_by"],
                "pending_registered": isinstance(pending, dict),
            },
            args.json,
            "L2 policy bundle: OK\n"
            f"  files: {len(entries)}\n"
            f"  l2_policy_digest: {digest}\n"
            f"  lock: {LOCK_REL} (locked_at {lock['locked_at']}, confirmed_by {lock['confirmed_by']})",
        )
        return EXIT_OK
    if isinstance(pending, dict) and pending["bundle_digest"] == digest:
        emit(
            {
                "overall": "passed",
                "mode": "pending-consumed",
                "files": len(entries),
                "l2_policy_digest": digest,
                "lock_digest": lock["bundle_digest"],
                "pending_digest": pending["bundle_digest"],
                "pending_confirmed_by": pending["confirmed_by"],
                "pending_registered_at": pending["registered_at"],
                "consumed_pending": True,
            },
            args.json,
            "L2 policy bundle: OK (registered pending digest consumed)\n"
            f"  files: {len(entries)}\n"
            f"  l2_policy_digest: {digest}\n"
            f"  pending: confirmed_by {pending['confirmed_by']} (registered_at {pending['registered_at']})\n"
            f"  lock still seals {lock['bundle_digest']}; settle after merge (--settle)",
        )
        return EXIT_OK
    fail(
        "L2 policy lock mismatch: computed bundle digest "
        f"{digest} is neither sealed ({lock['bundle_digest']}) nor the registered pending digest; "
        "register the human-confirmed next digest in a separate change (--register), then change the content",
        EXIT_INTEGRITY,
    )
    return EXIT_INTEGRITY


def main(argv: list[str]) -> int:
    json_requested = "--json" in argv
    try:
        return run(argv)
    except PolicyError as exc:
        if json_requested:
            print(json.dumps({"overall": "failed", "exit_code": exc.exit_code, "error": str(exc)}, ensure_ascii=False, sort_keys=True))
        else:
            print(f"L2 policy check: FAILED ({exc.exit_code}): {exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
