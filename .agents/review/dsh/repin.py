#!/usr/bin/env python3
"""Regenerate the sealed DSH composition lock and contract after a DSH upgrade.

The sealed adapter pins one exact DSH composition. A DSH upgrade changes the row
inventory, default-disabled rows, or the dumped configuration, so the pinned
composition must be regenerated from the installed binary and the fixed semantic
evaluation must be re-qualified before private-repository data may be sent
again. Nothing here may be hand-written.

Procedure (documented in .agents/review/dsh/README.md and doc/09):

1. Install or select the target DSH binary.
2. Run python3 .agents/review/dsh/repin.py (dry run) to see the version, the
   canonical composition digest, the row inventory, and the disabled rows.
3. If the overlay reports missing rows, update sealed.patch.yml so it only
   targets rows that exist in the new dump; never add empty config stanzas for
   rows the base profile already disables.
4. Run python3 .agents/review/dsh/repin.py --write to regenerate
   composition.lock.yml (never edit it by hand) and composition_contract.json.
5. Update DSH_SUPPORTED_VERSION and DSH_DISABLED_ROWS in
   run_sealed_review.py to the values the script prints, plus the version
   constants listed in the README.
6. Re-run the fixed evaluation (.agents/evals/dsh-reviewer/run_cases.py)
   against the exact component, refresh baseline.json hashes, and only then ask
   for an independent I3 decision.

This tool is offline: it only runs dsh --version and dsh --dump-config with an
isolated DSH_HOME. It makes no provider calls and reads no credentials.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[3]
RUNNER = ROOT / ".agents/skills/validate-change/scripts/run_sealed_review.py"
CONTRACT_DIR = ROOT / ".agents/review/dsh"
OVERLAY = CONTRACT_DIR / "sealed.patch.yml"
LOCK = CONTRACT_DIR / "composition.lock.yml"
CONTRACT = CONTRACT_DIR / "composition_contract.json"
EXCLUDED_DISABLED_ROWS = ("hmr",)
DEFAULT_DSH_BIN = Path("/usr/local/bin/dsh")
SAFE_ENVIRONMENT = (
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "NO_COLOR",
    "PATH",
    "SHELL",
    "SSL_CERT_DIR",
    "SSL_CERT_FILE",
    "TERM",
    "TMPDIR",
)


def load_runner() -> Any:
    spec = importlib.util.spec_from_file_location("sealed_runner", RUNNER)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load run_sealed_review.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("sealed_runner", module)
    spec.loader.exec_module(module)
    return module


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sealed_environment(dsh_home: Path) -> dict[str, str]:
    environment = {
        name: os.environ[name] for name in SAFE_ENVIRONMENT if name in os.environ
    }
    environment["HOME"] = str(dsh_home)
    environment["DSH_HOME"] = str(dsh_home)
    environment["DSH_PERMISSION_MODE"] = "read-only"
    environment["DSH_TELEMETRY_MODE"] = "DISABLED"
    return environment


def run(command: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        env=environment,
        timeout=180,
    )


def dsh_version(binary: Path, environment: dict[str, str]) -> str:
    completed = run([str(binary), "--version"], environment)
    if completed.returncode != 0:
        raise SystemExit(f"dsh --version failed: {completed.stderr.strip()}")
    version = completed.stdout.strip()
    if not version or "\n" in version:
        raise SystemExit(f"unexpected dsh --version output: {version!r}")
    return version


def dump_composition(
    binary: Path, workdir: Path, environment: dict[str, str]
) -> tuple[str, Path, Path, Path]:
    runner = load_runner()
    sessions = workdir / "dsh-sessions"
    storage = workdir / "dsh-storage"
    sessions.mkdir(mode=0o700)
    storage.mkdir(mode=0o700)
    runtime_patch = workdir / "dsh-runtime.patch.yml"
    role, _role_bytes = runner.load_dsh_role()
    patch_bytes = runner.build_dsh_runtime_patch(sessions, storage, role)
    if isinstance(patch_bytes, str):
        runtime_patch.write_text(patch_bytes, encoding="utf-8")
    else:
        runtime_patch.write_bytes(patch_bytes)
    completed = run(
        [
            str(binary),
            "--profile",
            "headless",
            "--patch",
            str(OVERLAY),
            "--patch",
            str(runtime_patch),
            "--dump-config",
        ],
        environment,
    )
    if completed.returncode != 0:
        raise SystemExit(f"dsh --dump-config failed: {completed.stderr.strip()}")
    composition = completed.stdout
    if not composition.strip():
        raise SystemExit("dsh --dump-config produced no composition")
    if "not found" in completed.stderr:
        raise SystemExit(
            "the sealed overlay targets rows that no longer exist:\n"
            f"{completed.stderr.strip()}\n"
            "update .agents/review/dsh/sealed.patch.yml first"
        )
    return composition, sessions, storage, runtime_patch


def row_inventory(composition: str) -> list[str]:
    return [
        line[len("- id: ") :].strip()
        for line in composition.splitlines()
        if line.startswith("- id: ")
    ]


def disabled_rows(composition: str) -> list[str]:
    rows = row_inventory(composition)
    blocks: dict[str, list[str]] = {}
    current: str | None = None
    for line in composition.splitlines():
        if line.startswith("- id: "):
            current = line[len("- id: ") :].strip()
            blocks[current] = []
        elif current is not None:
            blocks[current].append(line)
    return [
        row
        for row in rows
        if any(line.strip() == "disabled: true" for line in blocks.get(row, []))
    ]


def binary_digest(binary: Path) -> str:
    """Return the SHA-256 of the executable bytes, never of its path."""

    value = hashlib.sha256()
    with binary.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def candidate_binaries(argument: Path | None) -> list[Path]:
    """List every place the wrapper may find a dsh binary, most explicit first."""

    candidates: list[Path] = []
    if argument is not None:
        candidates.append(argument)
    environment_binary = os.environ.get("DSH_BIN")
    if environment_binary:
        candidates.append(Path(environment_binary))
    candidates.append(DEFAULT_DSH_BIN)
    on_path = shutil.which("dsh")
    if on_path:
        candidates.append(Path(on_path))
    unique: list[Path] = []
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved not in unique:
            unique.append(resolved)
    return unique


def resolve_binary(argument: Path | None, pinned_version: str | None) -> Path:
    """Return the first installed binary that reports the pinned version.

    Resolution never depends on a temporary directory: the order is --dsh-bin,
    DSH_BIN, /usr/local/bin/dsh, then PATH. A candidate that reports another
    version is reported and skipped, so a host upgrade cannot silently change
    the pinned composition.
    """

    checked: list[str] = []
    if pinned_version is None:
        for candidate in candidate_binaries(argument):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
            checked.append(f"{candidate}: not an executable file")
        raise SystemExit(
            "no dsh binary found; install one, set DSH_BIN, or pass --dsh-bin. "
            "Candidates checked: " + "; ".join(checked)
        )
    scratch = Path(tempfile.mkdtemp(prefix="groundwork-dsh-probe-"))
    try:
        environment = sealed_environment(scratch)
        for candidate in candidate_binaries(argument):
            if not candidate.is_file() or not os.access(candidate, os.X_OK):
                checked.append(f"{candidate}: not an executable file")
                continue
            version = dsh_version(candidate, environment)
            if version == pinned_version:
                return candidate
            checked.append(f"{candidate}: version {version}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    raise SystemExit(
        f"no dsh binary reports the pinned version {pinned_version!r}; "
        "install that release, set DSH_BIN, or re-pin with --write and the new "
        "binary. Candidates checked: " + "; ".join(checked)
    )


def write_pin(
    version: str,
    canonical: str,
    rows: list[str],
    pinned: list[str],
    binary_sha256: str,
) -> None:
    runner = load_runner()
    existing = json.loads(CONTRACT.read_text(encoding="utf-8"))
    contract = dict(existing)
    contract["dsh_version"] = version
    contract["canonical_composition_sha256"] = digest(canonical)
    contract["row_ids"] = rows
    contract["disabled_rows"] = pinned
    contract["dsh_sha256"] = binary_sha256
    runner.DSH_DISABLED_ROWS = tuple(pinned)
    runner.DSH_SUPPORTED_VERSION = version
    runner.validate_dsh_composition_contract(contract)
    LOCK.write_text(canonical, encoding="utf-8")
    CONTRACT.write_text(
        json.dumps(contract, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print("wrote composition.lock.yml and composition_contract.json")
    print(f"lock_sha256: {digest(canonical)}")
    print(f"contract_sha256: {digest(CONTRACT.read_text(encoding='utf-8'))}")
    print(f"overlay_sha256: {digest(OVERLAY.read_text(encoding='utf-8'))}")
    print(f"  DSH_SUPPORTED_VERSION = {version!r}")
    print(f"  DSH_DISABLED_ROWS = {tuple(pinned)!r}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Regenerate the sealed DSH pin.")
    parser.add_argument(
        "--dsh-bin",
        type=Path,
        default=None,
        help="Explicit binary; otherwise DSH_BIN, /usr/local/bin/dsh, then PATH.",
    )
    parser.add_argument("--write", action="store_true", help="Rewrite the lock and contract.")
    parser.add_argument("--check", action="store_true", help="Fail if the pin is stale.")
    parser.add_argument(
        "--allow-version-change",
        action="store_true",
        help="Dry run against a binary that reports another version; never with --check.",
    )
    arguments = parser.parse_args()

    existing = json.loads(CONTRACT.read_text(encoding="utf-8"))
    # --write is the deliberate re-pin path: it must accept the newly installed
    # release. Every other mode refuses a binary that reports another version.
    pinned_version = (
        None
        if arguments.write or arguments.allow_version_change
        else existing["dsh_version"]
    )
    binary = resolve_binary(arguments.dsh_bin, pinned_version)
    binary_sha256 = binary_digest(binary)
    workdir = Path(tempfile.mkdtemp(prefix="groundwork-dsh-repin-"))
    try:
        environment = sealed_environment(workdir)
        version = dsh_version(binary, environment)
        composition, sessions, storage, runtime_patch = dump_composition(
            binary, workdir, environment
        )
        runner = load_runner()
        canonical = runner.canonicalize_dsh_composition(
            composition, runtime_patch, sessions, storage
        )
        canonical_sha = digest(canonical)
        rows = row_inventory(composition)
        disabled = disabled_rows(composition)
        pinned = [row for row in disabled if row not in set(EXCLUDED_DISABLED_ROWS)]
        excluded = [row for row in disabled if row in set(EXCLUDED_DISABLED_ROWS)]
        print(f"dsh_binary: {binary}")
        print(f"dsh_version: {version}")
        print(f"dsh_sha256: {binary_sha256}")
        print(f"canonical_composition_sha256: {canonical_sha}")
        print(f"rows: {len(rows)} disabled_observed: {len(disabled)} pinned: {len(pinned)}")
        if excluded:
            print(f"profile-disabled rows (not pinned): {', '.join(excluded)}")

        drift: list[str] = []
        if existing.get("dsh_sha256") != binary_sha256:
            drift.append(f"dsh_sha256 {existing.get('dsh_sha256')} -> {binary_sha256}")
        if existing.get("dsh_version") != version:
            drift.append(f"dsh_version {existing.get('dsh_version')} -> {version}")
        if existing.get("canonical_composition_sha256") != canonical_sha:
            drift.append("canonical_composition_sha256 changed")
        if existing.get("row_ids") != rows:
            drift.append(f"row_ids {len(existing.get('row_ids', []))} -> {len(rows)}")
        if existing.get("disabled_rows") != pinned:
            drift.append(
                "disabled_rows "
                f"{len(existing.get('disabled_rows', []))} -> {len(pinned)}"
            )

        if arguments.check:
            if drift:
                print("stale pin: " + "; ".join(drift))
                return 1
            print("pin is current")
            return 0

        if not arguments.write:
            print("dry run; nothing written" + ("" if not drift else ": " + "; ".join(drift)))
            print("update these constants in run_sealed_review.py after --write:")
            print(f"  DSH_SUPPORTED_VERSION = {version!r}")
            print(f"  DSH_DISABLED_ROWS = {tuple(pinned)!r}")
            if drift:
                return 1
            return 0

        write_pin(version, canonical, rows, pinned, binary_sha256)
        return 0
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
