#!/usr/bin/env python3
"""Assert that the substrate never holds authority over an L2 policy slot.

The substrate may describe, route and check a project's policy. It must not
contain a file that the policy layer itself treats as authoritative. This
checker compares the declared substrate path set against the L2 slot set.

The L2 slot list is imported from check_l2_policy, never copied: two copies of
the slot list drift silently, and the drift would hide a violation.

Until the AGENTS.md split lands, the two sets genuinely overlap. The checker
reports that overlap and exits zero. Passing --enforce turns the overlap into
a non-zero exit; the verification manifest adds that flag once the split is
in place.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]

DECLARATION_REL = ".agents/substrate.manifest.json"
DECLARATION_SCHEMA_VERSION = 1
DECLARATION_KEYS = frozenset({"schema_version", "e_paths"})
L2_CHECKER_REL = ".agents/skills/deliver-change/scripts/check_l2_policy.py"
SKIP_PARTS = frozenset({"__pycache__", ".ruff_cache", ".pytest_cache"})
SKIP_NAMES = frozenset({".DS_Store"})
EXIT_INPUT = 2
EXIT_OVERLAP = 1


class BoundaryInputError(Exception):
    """A declaration or environment problem that the checker cannot resolve."""


def _v(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _reject(message: str) -> BoundaryInputError:
    return BoundaryInputError(f"{DECLARATION_REL}: {message}")


def _checked_entry(value: object, index: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _reject(f"e_paths[{index}] must be a non-empty string")
    raw = value.strip()
    candidate = Path(raw)
    if candidate.is_absolute() or raw.startswith("/") or raw.startswith("\\"):
        raise _reject(f"e_paths[{index}] must be relative: {_v(raw)}")
    if ".." in candidate.parts:
        raise _reject(f"e_paths[{index}] must not escape the root: {_v(raw)}")
    normalized = candidate.as_posix().rstrip("/")
    if normalized in {"", "."}:
        raise _reject(f"e_paths[{index}] must name a file or directory")
    return normalized


def load_declaration(root: Path) -> tuple[str, ...]:
    """Return the declared substrate path set, or raise BoundaryInputError."""

    path = root / DECLARATION_REL
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise _reject("missing declaration") from None
    except OSError as error:
        raise _reject(f"cannot read declaration: {error.strerror}") from None
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as error:
        raise _reject(f"not valid JSON: {error}") from None
    if not isinstance(document, dict):
        raise _reject(f"declaration must be an object, got {_v(type(document).__name__)}")
    unknown = sorted(set(document) - DECLARATION_KEYS)
    if unknown:
        raise _reject(f"unknown keys: {', '.join(unknown)}")
    missing = sorted(DECLARATION_KEYS - set(document))
    if missing:
        raise _reject(f"missing keys: {', '.join(missing)}")
    version = document["schema_version"]
    if isinstance(version, bool) or version != DECLARATION_SCHEMA_VERSION:
        raise _reject(f"schema_version must be {DECLARATION_SCHEMA_VERSION}")
    entries = document["e_paths"]
    if not isinstance(entries, list) or not entries:
        raise _reject("e_paths must be a non-empty array")
    return tuple(_checked_entry(item, index) for index, item in enumerate(entries))


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise BoundaryInputError(f"cannot load module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loaded = False
    try:
        spec.loader.exec_module(module)
        loaded = True
    finally:
        if not loaded:
            sys.modules.pop(name, None)
    return module


def l2_slots(root: Path) -> tuple[str, ...]:
    """Read the L2 slot list from the policy checker itself."""

    path = root / L2_CHECKER_REL
    if not path.is_file():
        raise BoundaryInputError(f"cannot locate the policy checker: {L2_CHECKER_REL}")
    module = _load_module(path, "_substrate_boundary_l2_policy")
    slots = getattr(module, "L2_PATHS_V1", None)
    if not isinstance(slots, tuple) or not all(isinstance(item, str) for item in slots):
        raise BoundaryInputError(
            f"{L2_CHECKER_REL}: L2_PATHS_V1 must be a tuple of strings"
        )
    return slots


def _skipped(relative: Path) -> bool:
    if relative.name in SKIP_NAMES:
        return True
    return any(part in SKIP_PARTS for part in relative.parts)


def expand(root: Path, entries: tuple[str, ...]) -> tuple[str, ...]:
    """Expand declared paths to the concrete files they cover."""

    files: set[str] = set()
    for entry in entries:
        target = root / entry
        if target.is_file():
            files.add(entry)
            continue
        if not target.is_dir():
            raise _reject(f"e_paths entry does not exist: {_v(entry)}")
        for child in target.rglob("*"):
            if not child.is_file():
                continue
            relative = child.relative_to(root)
            if _skipped(relative):
                continue
            files.add(relative.as_posix())
    return tuple(sorted(files))


def scan(root: Path) -> dict[str, object]:
    entries = load_declaration(root)
    files = expand(root, entries)
    slots = l2_slots(root)
    overlap = tuple(sorted(set(files) & set(slots)))
    report: dict[str, object] = {
        "schema_version": 1,
        "status": "overlap" if overlap else "disjoint",
        "root": str(root),
        "e_entries": list(entries),
        "e_files": len(files),
        "l2_paths": list(slots),
        "overlap": list(overlap),
    }
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Report where the substrate and the L2 policy slots overlap.",
    )
    parser.add_argument("--root", default=str(ROOT), help="repository root to scan")
    parser.add_argument("--json", action="store_true", help="emit a JSON report")
    parser.add_argument(
        "--enforce",
        action="store_true",
        help="exit non-zero when the two sets overlap",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    root = Path(arguments.root).resolve()
    try:
        report = scan(root)
    except BoundaryInputError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_INPUT
    if arguments.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    elif report["overlap"]:
        print(f"substrate boundary: overlap ({len(report['overlap'])} file(s))")
        for item in report["overlap"]:
            print(f"  {item}")
    else:
        print(f"substrate boundary: disjoint ({report['e_files']} substrate file(s))")
    if report["overlap"] and arguments.enforce:
        print(
            "error: the substrate holds authority over an L2 policy slot",
            file=sys.stderr,
        )
        return EXIT_OVERLAP
    return 0


if __name__ == "__main__":
    sys.exit(main())
