"""Deterministic L2 policy gate for control-plane run admission (D-100, #77).

`check_l2_policy.py` proves the working tree matches the sealed L2 lock, but
nothing inside the control plane ever read that proof: a store could start a run
against a checkout whose L2 files had been edited without any verification. This
module closes that gap for the one moment that matters, immediately before a run
row is written.

The gate re-derives the bundle digest in-process (no subprocess, no network, no
environment override) from the checkout it is given, and refuses the write when
the recomputed digest is neither the lock's sealed digest nor its registered
pending digest. It also refuses a bundle whose file set differs from the
confirmed L2 v1 scope, so a rewritten bundle cannot narrow the policy it claims
to seal.

The digest domain, canonical ordering and schema versions mirror
`check_l2_policy.py`; `tests/control_plane/test_policy_gate.py` cross-checks
both implementations against the same tree so they cannot drift silently.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import PolicyGateRejected

POLICY_GATE_VERSION = "l2-policy-gate-v1"

BUNDLE_REL = ".agents/policy/l2-policy.bundle.json"
LOCK_REL = ".agents/policy/l2-policy.lock.json"

# Copied from check_l2_policy.py on purpose: a bundle that lists a different
# file set is refused here even when its own lock would accept it. Widening the
# scope is an L2 governance change that must touch both constants.
L2_PATHS_V1 = (
    "AGENTS.md",
    "doc/00_project_charter.md",
    "doc/01_personal_operating_model.md",
    "doc/03_risk_execution_ledger_and_operations.md",
    "doc/05_delivery_roadmap_and_gates.md",
    "doc/06_decision_register.md",
)
DIGEST_DOMAIN = "l2-policy-bundle-v1"
ALGORITHM = "sha256"
BUNDLE_SCHEMA_VERSION = 1
LOCK_SCHEMA_VERSION = 2

BUNDLE_KEYS = frozenset({"schema_version", "algorithm", "files"})
FILE_KEYS = frozenset({"path", "sha256"})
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
PENDING_KEYS = frozenset(
    {"bundle_digest", "registered_at", "confirmed_by", "reason", "decision_refs", "issue"}
)

ACCEPTED_BY_SEALED = "sealed"
ACCEPTED_BY_PENDING = "pending"


@dataclass(frozen=True)
class PolicySnapshot:
    """The verified policy state a run row is bound to."""

    version: str
    files: tuple[tuple[str, str], ...]
    digest: str
    accepted_digest: str
    accepted_by: str
    sealed_digest: str
    pending_digest: str | None
    locked_at: str
    confirmed_by: str


def _reject(message: str) -> PolicyGateRejected:
    return PolicyGateRejected(message)


def _is_sha256(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    return all(character in "0123456789abcdef" for character in value)


def _require_sha256(value: Any, label: str) -> str:
    if not _is_sha256(value):
        raise _reject(f"{label} must be 64 lowercase hex characters")
    return value


def _require_relative_path(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise _reject("the L2 bundle lists an empty path")
    if value.startswith("/") or "\\" in value:
        raise _reject(f"the L2 bundle path must be a relative POSIX path: {value!r}")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise _reject(f"the L2 bundle path has control characters: {value!r}")
    normalized = posixpath.normpath(value)
    if normalized != value or normalized == ".." or normalized.startswith("../"):
        raise _reject(f"the L2 bundle path escapes the checkout: {value!r}")
    return value


def _load_object(root: Path, relative: str, label: str) -> dict[str, Any]:
    path = root / relative
    try:
        payload = path.read_bytes()
    except OSError as exc:
        raise _reject(f"{label} is unreadable: {relative}: {exc.strerror or exc}") from exc
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _reject(f"{label} is not valid UTF-8 JSON: {relative}: {exc}") from exc
    if not isinstance(document, dict):
        raise _reject(f"{label} must be a JSON object")
    return document


def _reject_unknown_keys(document: dict[str, Any], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(document) - set(allowed))
    if unknown:
        raise _reject(f"{label} has unknown keys: {', '.join(unknown)}")


def _require_keys(document: dict[str, Any], required: frozenset[str], label: str) -> None:
    missing = sorted(required - set(document))
    if missing:
        raise _reject(f"{label} is missing required keys: {', '.join(missing)}")


def _read_bundle(root: Path) -> tuple[tuple[tuple[str, str], ...], str]:
    document = _load_object(root, BUNDLE_REL, "the L2 policy bundle")
    _reject_unknown_keys(document, BUNDLE_KEYS, "the L2 policy bundle")
    _require_keys(document, BUNDLE_KEYS, "the L2 policy bundle")
    version = document.get("schema_version")
    if type(version) is not int or version != BUNDLE_SCHEMA_VERSION:
        raise _reject(f"the L2 policy bundle schema_version must be {BUNDLE_SCHEMA_VERSION}")
    if document.get("algorithm") != ALGORITHM:
        raise _reject(f"the L2 policy bundle algorithm must be {ALGORITHM}")
    files = document.get("files")
    if not isinstance(files, list) or not files:
        raise _reject("the L2 policy bundle files must be a non-empty array")

    entries: dict[str, str] = {}
    for entry in files:
        if not isinstance(entry, dict):
            raise _reject("the L2 policy bundle file entries must be objects")
        _reject_unknown_keys(entry, FILE_KEYS, "an L2 policy bundle entry")
        _require_keys(entry, FILE_KEYS, "an L2 policy bundle entry")
        path = _require_relative_path(entry.get("path"))
        if path == BUNDLE_REL or path == LOCK_REL:
            raise _reject(f"the L2 policy bundle must not lock its own files: {path}")
        if path in entries:
            raise _reject(f"the L2 policy bundle lists {path} twice")
        label = f"the L2 policy bundle digest for {path}"
        entries[path] = _require_sha256(entry.get("sha256"), label)

    drift = sorted(set(entries) ^ set(L2_PATHS_V1))
    if drift:
        raise _reject(
            "the L2 policy bundle does not list the confirmed v1 scope; "
            f"unexpected: {', '.join(drift)}"
        )

    actual: list[tuple[str, str]] = []
    for path in L2_PATHS_V1:
        try:
            payload = (root / path).read_bytes()
        except OSError as exc:
            raise _reject(f"an L2 file is unreadable: {path}: {exc.strerror or exc}") from exc
        digest = hashlib.sha256(payload).hexdigest()
        if digest != entries[path]:
            raise _reject(
                f"an L2 file does not match the bundle: {path} "
                f"bundle={entries[path]} actual={digest}"
            )
        actual.append((path, digest))
    return tuple(actual), bundle_digest(actual)


def bundle_digest(entries: list[tuple[str, str]]) -> str:
    """Canonical digest over the sorted (path, sha256) pairs."""
    digest = hashlib.sha256()
    digest.update((DIGEST_DOMAIN + "\n").encode("utf-8"))
    for path, file_digest in sorted(entries):
        digest.update(f"{path}\n{file_digest}\n".encode("utf-8"))
    return digest.hexdigest()


def _require_decision_refs(document: dict[str, Any], label: str) -> None:
    refs = document.get("decision_refs")
    if not isinstance(refs, list) or not refs:
        raise _reject(f"{label} decision_refs must be a non-empty array of strings")
    for reference in refs:
        if not isinstance(reference, str) or not reference.strip():
            raise _reject(f"{label} decision_refs must be non-empty strings")


def _read_lock(root: Path) -> dict[str, Any]:
    document = _load_object(root, LOCK_REL, "the L2 policy lock")
    _reject_unknown_keys(document, LOCK_KEYS, "the L2 policy lock")
    _require_keys(document, LOCK_KEYS - frozenset({"pending"}), "the L2 policy lock")
    version = document.get("schema_version")
    if type(version) is not int or version != LOCK_SCHEMA_VERSION:
        raise _reject(f"the L2 policy lock schema_version must be {LOCK_SCHEMA_VERSION}")
    if document.get("algorithm") != ALGORITHM:
        raise _reject(f"the L2 policy lock algorithm must be {ALGORITHM}")
    _require_sha256(document.get("bundle_digest"), "the L2 policy lock bundle_digest")
    for key in ("locked_at", "confirmed_by", "reason", "issue"):
        value = document.get(key)
        if not isinstance(value, str) or not value.strip():
            raise _reject(f"the L2 policy lock {key} must be a non-empty string")
    _require_decision_refs(document, "the L2 policy lock")
    if "pending" in document:
        pending = document["pending"]
        if not isinstance(pending, dict):
            raise _reject("the L2 policy lock pending must be an object")
        _reject_unknown_keys(pending, PENDING_KEYS, "the L2 policy lock pending block")
        _require_keys(pending, PENDING_KEYS, "the L2 policy lock pending block")
        _require_sha256(pending.get("bundle_digest"), "the pending bundle_digest")
        _require_decision_refs(pending, "the L2 policy lock pending")
        for key in ("registered_at", "confirmed_by", "reason", "issue"):
            value = pending.get(key)
            if not isinstance(value, str) or not value.strip():
                raise _reject(f"the L2 policy lock pending {key} must be a non-empty string")
    return document


def read_policy_snapshot(checkout_root: str | Path) -> PolicySnapshot:
    """Verify the checkout's L2 policy and return the digest a run is bound to.

    Raises PolicyGateRejected when the tree is unreadable, malformed, or does not
    match the lock's sealed or registered pending digest.
    """
    root = Path(checkout_root)
    if not root.is_dir():
        raise _reject(f"the policy checkout root is not a directory: {root}")
    entries, digest = _read_bundle(root)
    lock = _read_lock(root)
    sealed = _require_sha256(lock.get("bundle_digest"), "the L2 policy lock bundle_digest")
    pending_block = lock.get("pending")
    pending: str | None = None
    if isinstance(pending_block, dict):
        pending = _require_sha256(pending_block.get("bundle_digest"), "the pending bundle_digest")
    if digest == sealed:
        accepted, accepted_by = sealed, ACCEPTED_BY_SEALED
    elif pending is not None and digest == pending:
        accepted, accepted_by = pending, ACCEPTED_BY_PENDING
    else:
        raise _reject(
            "the checkout's L2 policy digest is neither sealed nor registered: "
            f"computed={digest} sealed={sealed} pending={pending}"
        )
    return PolicySnapshot(
        version=POLICY_GATE_VERSION,
        files=entries,
        digest=digest,
        accepted_digest=accepted,
        accepted_by=accepted_by,
        sealed_digest=sealed,
        pending_digest=pending,
        locked_at=str(lock["locked_at"]),
        confirmed_by=str(lock["confirmed_by"]),
    )


def load_policy_digest(checkout_root: str | Path) -> str:
    """Return the sealed or registered digest the checkout currently satisfies."""
    return read_policy_snapshot(checkout_root).accepted_digest
