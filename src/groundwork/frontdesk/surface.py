"""Verification-surface change detection (ADR-016 rule 4).

A pull request that edits the files deciding whether it passes can make its own
checks lenient. `gate` therefore forces a NEEDS_HUMAN conclusion whenever the
base..head change set touches the verification surface. This module only
classifies paths; the caller supplies them from
`git diff -z --name-only --no-renames base head`, which lists both sides of a
rename. `-z` is required: without it Git C-quotes unusual paths, so a path
that starts with a double quote is treated as touching the surface.

The fixed surface is ADR-016 rule 4's list plus every audit script of the
deliver-change skill (the R0 baseline check lives there). `gate` also passes
the program paths named by the base revision's verification manifest
(`manifest_command_paths`), so a test runner the manifest invokes is covered.

Paths are compared after Unicode NFC normalisation and case folding, because a
case-insensitive or normalising filesystem checks out `.Agents/Verification/x`
into the same directory as `.agents/verification/x`. A changed path that is an
ancestor of a surface entry (for example `.agents` replaced by a symlink or a
file) also counts: it rewrites everything below it.
"""

from __future__ import annotations

import unicodedata
from typing import Any, Iterable, Mapping

from ..control_plane.policy_gate import L2_PATHS_V1

VERIFICATION_SURFACE_DIRECTORIES = (
    ".agents/verification",
    ".agents/policy",
    ".agents/skills/deliver-change/scripts",
)
VERIFICATION_SURFACE_FILES = (
    ".agents/skills/deliver-change/scripts/verify_repo.py",
    *L2_PATHS_V1,
)


def _normalise(path: str) -> str:
    text = unicodedata.normalize("NFC", path).replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.strip("/").casefold()


_DIRECTORIES = tuple(_normalise(entry) for entry in VERIFICATION_SURFACE_DIRECTORIES)
_FILES = tuple(_normalise(entry) for entry in VERIFICATION_SURFACE_FILES)


def manifest_command_paths(manifest: Mapping[str, Any]) -> tuple[str, ...]:
    """Repository paths a verification manifest may execute or load.

    Deliberately over-inclusive, because a missed entry lets a pull request
    rewrite a check that judges it:
    - the program itself when it is a path (`tests/run.sh`, `./check.py`);
    - every other argument that is not an option, `.` or `..` (files,
      directories such as `tests/unit`, bare names such as `discover -s tests`);
    - for `-m pkg.mod`, also `pkg/mod` and `pkg/mod.py`.
    Directory entries cover everything below them. A manifest that cannot be
    read this way raises ValueError, so the caller fails closed.
    """
    checks = manifest.get("checks") if isinstance(manifest, Mapping) else None
    if not isinstance(checks, list):
        raise ValueError("the verification manifest has no checks list")
    found: set[str] = set()
    for check in checks:
        command = check.get("command") if isinstance(check, Mapping) else None
        if not isinstance(command, list) or not all(isinstance(a, str) for a in command):
            raise ValueError("a verification manifest command is not an argv list")
        if not command:
            raise ValueError("a verification manifest command is empty")
        program = command[0]
        if "/" in program or program.endswith((".py", ".sh")):
            found.add(program)
        previous = ""
        for argument in command[1:]:
            if argument.startswith("-") or argument in (".", ".."):
                previous = argument
                continue
            found.add(argument)
            if previous == "-m":
                module = argument.replace(".", "/")
                found.update({module, module + ".py"})
            previous = argument
    return tuple(sorted(found))


def touches_verification_surface(path: str, *, extra: Iterable[str] = ()) -> bool:
    """Return whether one repository-relative path belongs to the surface."""
    if not isinstance(path, str):
        raise TypeError("a changed path must be a string")
    if path.startswith('"'):
        # A C-quoted path from Git output without -z: its real name is unknown.
        return True
    candidate = _normalise(path)
    if not candidate:
        # An empty or root path cannot be attributed to a file; fail closed.
        return True
    for directory in _DIRECTORIES:
        if candidate == directory or candidate.startswith(directory + "/"):
            return True
        if directory.startswith(candidate + "/"):
            return True
    for name in _FILES:
        if candidate == name or name.startswith(candidate + "/"):
            return True
    for entry in extra:
        name = _normalise(entry)
        if not name:
            return True  # an extra entry naming the root covers everything
        if (
            candidate == name
            or name.startswith(candidate + "/")
            or candidate.startswith(name + "/")
        ):
            return True
    return False


def verification_surface_changes(
    paths: Iterable[str], *, extra: Iterable[str] = ()
) -> tuple[str, ...]:
    """Return the changed paths that touch the verification surface, sorted.

    `extra` adds files to the fixed surface, normally `manifest_command_paths`
    of the base revision's manifest.
    """
    if isinstance(paths, (str, bytes)) or isinstance(extra, (str, bytes)):
        raise TypeError("paths and extra must be sequences of path strings")
    additions = tuple(extra)
    return tuple(
        sorted({path for path in paths if touches_verification_surface(path, extra=additions)})
    )


__all__ = [
    "VERIFICATION_SURFACE_DIRECTORIES",
    "VERIFICATION_SURFACE_FILES",
    "manifest_command_paths",
    "touches_verification_surface",
    "verification_surface_changes",
]
