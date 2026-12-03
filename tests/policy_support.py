"""Synthetic L2 policy fixtures for control-plane tests (D-100, Issue #77).

The control-plane gate reads a real bundle and lock. Tests must not point at the
repository's own policy tree (a test would then fail whenever the real L2 files
change), so these helpers build a self-consistent synthetic tree with the same
shape: the six confirmed L2 paths, a bundle that digests them, and a lock that
seals the bundle digest.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

DIGEST_DOMAIN = "l2-policy-bundle-v1"

L2_PATHS = (
    "AGENTS.md",
    "doc/00_project_charter.md",
    "doc/01_personal_operating_model.md",
    "doc/03_risk_execution_ledger_and_operations.md",
    "doc/05_delivery_roadmap_and_gates.md",
    "doc/06_decision_register.md",
)

BUNDLE_REL = ".agents/policy/l2-policy.bundle.json"
LOCK_REL = ".agents/policy/l2-policy.lock.json"


def bundle_digest(entries: dict[str, str]) -> str:
    digest = hashlib.sha256()
    digest.update((DIGEST_DOMAIN + "\n").encode("utf-8"))
    for path, file_digest in sorted(entries.items()):
        digest.update(f"{path}\n{file_digest}\n".encode("utf-8"))
    return digest.hexdigest()


def read_entries(root: Path) -> dict[str, str]:
    return {
        path: hashlib.sha256((root / path).read_bytes()).hexdigest() for path in L2_PATHS
    }


def rewrite_bundle(root: Path, entries: dict[str, str]) -> str:
    policy = root / ".agents" / "policy"
    policy.mkdir(parents=True, exist_ok=True)
    document = {
        "algorithm": "sha256",
        "files": [
            {"path": path, "sha256": entries[path]} for path in sorted(entries)
        ],
        "schema_version": 1,
    }
    (policy / "l2-policy.bundle.json").write_text(
        json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return bundle_digest(entries)


def write_lock(root: Path, digest: str, *, pending: str | None = None) -> None:
    lock = {
        "schema_version": 2,
        "algorithm": "sha256",
        "bundle_digest": digest,
        "locked_at": "2026-11-25",
        "confirmed_by": "synthetic-fixture",
        "reason": "synthetic L2 policy lock for control-plane tests",
        "decision_refs": ["Issue #77"],
        "issue": "#77",
    }
    if pending is not None:
        lock["pending"] = {
            "bundle_digest": pending,
            "registered_at": "2026-11-25",
            "confirmed_by": "synthetic-fixture",
            "reason": "synthetic pending digest for control-plane tests",
            "decision_refs": ["Issue #77"],
            "issue": "#77",
        }
    (root / ".agents" / "policy").mkdir(parents=True, exist_ok=True)
    (root / LOCK_REL).write_text(
        json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def write_policy_fixture(root: Path) -> str:
    """Create a sealed synthetic policy tree and return its bundle digest."""
    for path in L2_PATHS:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# synthetic L2 policy file: {path}\n", encoding="utf-8")
    digest = rewrite_bundle(root, read_entries(root))
    write_lock(root, digest)
    return digest


def edit_policy_file(root: Path, path: str, text: str) -> None:
    """Change an L2 file without re-sealing the bundle."""
    (root / path).write_text(text, encoding="utf-8")
