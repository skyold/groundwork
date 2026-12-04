"""Verification-surface change detection (ADR-016 rule 4).

A pull request that edits the files deciding whether it passes can make its own
checks lenient. `gate` therefore forces a NEEDS_HUMAN conclusion whenever the
base..head change set touches the verification surface. This module only
classifies paths; the caller supplies them (for example from
`git diff --name-only --no-renames base head`, which lists both sides of a
rename).

Paths are compared after Unicode NFC normalisation and case folding, because a
case-insensitive or normalising filesystem checks out `.Agents/Verification/x`
into the same directory as `.agents/verification/x`. A changed path that is an
ancestor of a surface entry (for example `.agents` replaced by a symlink or a
file) also counts: it rewrites everything below it.
"""

from __future__ import annotations

import unicodedata
from typing import Iterable

from ..control_plane.policy_gate import L2_PATHS_V1

VERIFICATION_SURFACE_DIRECTORIES = (
    ".agents/verification",
    ".agents/policy",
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


def touches_verification_surface(path: str) -> bool:
    """Return whether one repository-relative path belongs to the surface."""
    if not isinstance(path, str):
        raise TypeError("a changed path must be a string")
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
    return False


def verification_surface_changes(paths: Iterable[str]) -> tuple[str, ...]:
    """Return the changed paths that touch the verification surface, sorted."""
    if isinstance(paths, (str, bytes)):
        raise TypeError("paths must be a sequence of path strings")
    return tuple(sorted({path for path in paths if touches_verification_surface(path)}))


__all__ = [
    "VERIFICATION_SURFACE_DIRECTORIES",
    "VERIFICATION_SURFACE_FILES",
    "touches_verification_surface",
    "verification_surface_changes",
]
