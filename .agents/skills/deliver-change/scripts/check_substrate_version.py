#!/usr/bin/env python3
"""Check the substrate version fields declared in .agents/substrate.json.

ADR-014 §3 gives the substrate (E) its own version; ADR-015 §2 (Issue #120)
requires that version to be carried by the declaration and enforced by a
checker. Two fields are involved:

    substrate_version   "MAJOR.MINOR", decimal, no leading zeros
    substrate_commit    40 lowercase hex characters

Semantics of substrate_commit
-----------------------------
`substrate_commit` is **the commit at which the recorded substrate_version took
effect**: the commit whose own .agents/substrate.json already carries that
version, i.e. the last commit that changed the substrate. It is a seal, not a
pointer to "the base of the last change". The distinction matters: a pointer to
a base commit whose version is older than the current one makes every later
substrate edit look like "the version already changed relative to that commit",
so drift would never be detected after the first bump.

The rule that follows is simple and has no history-free escape:

1. `substrate_commit` resolves locally (`git cat-file -e`, offline) and is an
   ancestor of HEAD; a version cannot have taken effect at a commit this history
   never contained.
2. The .agents/substrate.json recorded at `substrate_commit` carries the same
   `substrate_version` as the tree being checked.
3. Between `substrate_commit` and the tree being checked, no file under the
   declared substrate path set (`e_paths` in .agents/substrate.manifest.json,
   read through the boundary checker and never copied) may differ, except
   .agents/substrate.json itself, and that file may differ only in its
   `substrate_commit` field.
4. Monotonicity along the seal chain: the declaration at `substrate_commit`
   names the previous seal; when that earlier declaration carries a version, it
   must be lower than the current one.

Changing the substrate therefore takes two commits: one that makes the change
and raises `substrate_version` (this checker fails on it, by design, because
the seal still names the old version), and one that records that first commit
as the new `substrate_commit`. The final gate runs on the second commit. A
history that keeps merge commits keeps the seal reachable; a squash merge
would drop it and fail the post-merge receipt, which is the intended signal.

The comparison is against the working tree, so an uncommitted or untracked
substrate change is already reported during development; the final gate runs
on a clean checkout, where the working tree equals HEAD.

A derived repository that consumes a pinned substrate records the substrate's
commit, which its own history never contained; it does not satisfy this
checker until ADR-015 C3 adds the consumer-side tree digest. That is a
documented limitation, not a skip.

Exit codes: 0 pass; 1 the declaration fails the rule (missing or malformed
field, unresolvable or foreign commit, seal/version mismatch, substrate drift,
non-increasing version); 2 the checker could not read its inputs (declaration,
manifest, git). There is no skip flag and no environment override.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]

DECLARATION_REL = ".agents/substrate.json"
BOUNDARY_CHECKER_REL = ".agents/skills/deliver-change/scripts/check_substrate_boundary.py"
VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
GIT = "git"
GIT_TIMEOUT_SECONDS = 60
MAX_LISTED_CHANGES = 20
EXIT_FAIL = 1
EXIT_INPUT = 2
BUMP_HINT = (
    "to change the substrate: raise substrate_version and commit, then record "
    "that commit as substrate_commit in a second commit"
)


class VersionInputError(Exception):
    """The checker cannot read what it needs; never a pass."""


class VersionCheckFailure(Exception):
    """The declaration violates the version rule."""


def _git_env() -> dict[str, str]:
    env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT")
        if key in os.environ
    }
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def _git(root: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    argv = [GIT, "--no-replace-objects", *arguments]
    try:
        return subprocess.run(
            argv,
            cwd=root,
            capture_output=True,
            env=_git_env(),
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as error:
        raise VersionInputError("git is not available") from error
    except subprocess.TimeoutExpired as error:
        raise VersionInputError(f"git timed out: {' '.join(arguments)}") from error


def _stderr(result: subprocess.CompletedProcess[bytes]) -> str:
    return result.stderr.decode("utf-8", "replace").strip()


def _load_boundary_module(root: Path):
    path = root / BOUNDARY_CHECKER_REL
    if not path.is_file():
        raise VersionInputError(f"cannot locate the boundary checker: {BOUNDARY_CHECKER_REL}")
    spec = importlib.util.spec_from_file_location("_substrate_version_boundary", path)
    if spec is None or spec.loader is None:
        raise VersionInputError(f"cannot load module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["_substrate_version_boundary"] = module
    loaded = False
    try:
        spec.loader.exec_module(module)
        loaded = True
    finally:
        if not loaded:
            sys.modules.pop("_substrate_version_boundary", None)
    return module


def e_paths(root: Path) -> tuple[str, ...]:
    """The declared substrate path set, read through the boundary checker."""

    module = _load_boundary_module(root)
    try:
        return tuple(module.load_declaration(root))
    except module.BoundaryInputError as error:
        raise VersionInputError(str(error)) from error


def read_declaration(root: Path) -> dict[str, object]:
    path = root / DECLARATION_REL
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise VersionInputError(f"{DECLARATION_REL}: missing declaration") from None
    except OSError as error:
        raise VersionInputError(f"{DECLARATION_REL}: cannot read: {error.strerror}") from None
    try:
        document = json.loads(text)
    except json.JSONDecodeError as error:
        raise VersionInputError(f"{DECLARATION_REL}: not valid JSON: {error}") from None
    if not isinstance(document, dict):
        raise VersionInputError(f"{DECLARATION_REL}: declaration must be an object")
    return document


def version_fields(document: dict[str, object]) -> tuple[str, str]:
    """Return (substrate_version, substrate_commit) or raise VersionCheckFailure."""

    missing = [key for key in ("substrate_version", "substrate_commit") if key not in document]
    if missing:
        raise VersionCheckFailure(
            f"{DECLARATION_REL}: missing field(s): {', '.join(missing)}"
        )
    version = document["substrate_version"]
    commit = document["substrate_commit"]
    if not isinstance(version, str) or not VERSION_RE.match(version):
        raise VersionCheckFailure(
            f"{DECLARATION_REL}: substrate_version must be MAJOR.MINOR, got {version!r}"
        )
    if not isinstance(commit, str) or not COMMIT_RE.match(commit):
        raise VersionCheckFailure(
            f"{DECLARATION_REL}: substrate_commit must be 40 lowercase hex characters, "
            f"got {commit!r}"
        )
    return version, commit


def _version_tuple(version: str) -> tuple[int, int]:
    major, minor = version.split(".")
    return int(major), int(minor)


def resolve_commit(root: Path, commit: str) -> None:
    probe = _git(root, "rev-parse", "--is-inside-work-tree")
    if probe.returncode != 0:
        raise VersionInputError(f"{root} is not inside a git work tree")
    exists = _git(root, "cat-file", "-e", f"{commit}^{{commit}}")
    if exists.returncode != 0:
        raise VersionCheckFailure(
            f"substrate_commit {commit} does not resolve to a commit in this repository"
        )
    ancestor = _git(root, "merge-base", "--is-ancestor", commit, "HEAD")
    if ancestor.returncode == 1:
        raise VersionCheckFailure(f"substrate_commit {commit} is not an ancestor of HEAD")
    if ancestor.returncode != 0:
        raise VersionInputError("git merge-base failed: " + _stderr(ancestor))


def declaration_at(root: Path, commit: str) -> dict[str, object] | None:
    """The parsed .agents/substrate.json at `commit`, or None if absent/invalid."""

    exists = _git(root, "cat-file", "-e", f"{commit}:{DECLARATION_REL}")
    if exists.returncode != 0:
        return None
    blob = _git(root, "show", f"{commit}:{DECLARATION_REL}")
    if blob.returncode != 0:
        raise VersionInputError(f"cannot read {DECLARATION_REL} at {commit}")
    try:
        document = json.loads(blob.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return document if isinstance(document, dict) else None


def _valid_version(document: dict[str, object] | None) -> str | None:
    if document is None:
        return None
    value = document.get("substrate_version")
    if isinstance(value, str) and VERSION_RE.match(value):
        return value
    return None


def changed_substrate_files(root: Path, commit: str, paths: tuple[str, ...]) -> tuple[str, ...]:
    """Substrate files that differ between `commit` and the working tree."""

    changed: set[str] = set()
    diff = _git(root, "diff", "--name-only", "-z", commit, "--", *paths)
    if diff.returncode != 0:
        raise VersionInputError("git diff failed: " + _stderr(diff))
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", *paths)
    if untracked.returncode != 0:
        raise VersionInputError("git ls-files failed: " + _stderr(untracked))
    for output in (diff.stdout, untracked.stdout):
        changed.update(
            item.decode("utf-8", "surrogateescape") for item in output.split(b"\0") if item
        )
    return tuple(sorted(changed))


def _listing(files: tuple[str, ...]) -> str:
    sample = "\n".join(f"  {item}" for item in files[:MAX_LISTED_CHANGES])
    if len(files) > MAX_LISTED_CHANGES:
        sample += f"\n  ... {len(files) - MAX_LISTED_CHANGES} more"
    return sample


def check(root: Path) -> dict[str, object]:
    """Run the whole rule; raise VersionCheckFailure or VersionInputError."""

    paths = e_paths(root)
    document = read_declaration(root)
    version, commit = version_fields(document)
    resolve_commit(root, commit)
    sealed = declaration_at(root, commit)
    sealed_version = _valid_version(sealed)
    if sealed_version != version:
        raise VersionCheckFailure(
            f"substrate_version at substrate_commit {commit[:12]} is "
            f"{sealed_version!r} but the tree declares {version!r}; substrate_commit must "
            f"be the commit that introduced {version} ({BUMP_HINT})"
        )
    assert sealed is not None
    changed = changed_substrate_files(root, commit, paths)
    drifted = tuple(item for item in changed if item != DECLARATION_REL)
    if drifted:
        raise VersionCheckFailure(
            f"{len(drifted)} substrate file(s) changed since substrate_commit "
            f"{commit[:12]} (version {version}) without a version bump; {BUMP_HINT}\n"
            + _listing(drifted)
        )
    if DECLARATION_REL in changed:
        current = {key: value for key, value in document.items() if key != "substrate_commit"}
        recorded = {key: value for key, value in sealed.items() if key != "substrate_commit"}
        if current != recorded:
            raise VersionCheckFailure(
                f"{DECLARATION_REL} differs from the copy sealed at {commit[:12]} beyond "
                f"substrate_commit; {BUMP_HINT}"
            )
    previous_version: str | None = None
    previous_seal = sealed.get("substrate_commit")
    if isinstance(previous_seal, str) and COMMIT_RE.match(previous_seal) and previous_seal != commit:
        previous_version = _valid_version(declaration_at(root, previous_seal))
        if previous_version is not None and _version_tuple(version) <= _version_tuple(
            previous_version
        ):
            raise VersionCheckFailure(
                f"substrate_version {version} does not increase over {previous_version} "
                f"sealed at {previous_seal[:12]}"
            )
    return {
        "schema_version": 1,
        "root": str(root),
        "substrate_version": version,
        "substrate_commit": commit,
        "previous_version": previous_version,
        "declaration_repointed": DECLARATION_REL in changed,
        "status": "passed",
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify the substrate version seal and the no-silent-drift rule.",
    )
    parser.add_argument("--root", default=str(ROOT), help="repository root to check")
    parser.add_argument("--json", action="store_true", help="emit a JSON report")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    root = Path(arguments.root).resolve()
    try:
        report = check(root)
    except VersionInputError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_INPUT
    except VersionCheckFailure as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_FAIL
    if arguments.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"substrate version: {report['substrate_version']} sealed at "
            f"{str(report['substrate_commit'])[:12]}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
