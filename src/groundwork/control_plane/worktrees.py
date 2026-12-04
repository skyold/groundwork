"""Deterministic worktree lifecycle for one Claim (E1 evidence 3).

The manager is the only control-plane module allowed to start a process: it
invokes the local `git` executable with argument arrays, a fixed minimal
environment, no shell, no network and a hard timeout. It creates a temporary
worktree from the base SHA recorded on a Claim, verifies that worktree against
the recorded facts, records head advances and removes the worktree only when
that is provably safe.

Guarantees:

* a worktree is created only from a live Claim -- active and inside its lease --
  whose recorded base SHA is still an ancestor of the checkout HEAD, and only
  from a clean checkout; a lost claim can never create or advance a worktree;
  ignored files count as dirty, so cleanup can never delete local artifacts;
* the worktree path must be absolute, outside the checkout and inside the
  registered worktree root, and it must not be a symlink or an existing path;
* repository-local configuration cannot run code: hooks are redirected to an
  empty path, the filesystem monitor is disabled, and a repository that
  declares a checkout filter driver in any configuration scope (local and, with
  extensions.worktreeConfig, the worktree scope), in the git directory
  info/attributes, in a linked worktree git directory or in the base tree -- is
  refused before any checkout and again before a removal; a partial clone is
  refused outright, and every git call runs with GIT_NO_LAZY_FETCH=1, so a
  missing object can never reach a remote;
* creation writes an ownership marker inside the new worktree git directory;
  verify and remove refuse a recorded path without that marker, so a forged
  event cannot make a pre-existing worktree removable;
* a dirty checkout, a drifted base SHA, an existing branch or path, or a
  path-safety violation stops before anything is created;
* `remove` never forces: tracked changes, untracked files, ignored files, a
  changed HEAD or a symlink stop the removal and leave the worktree untouched;
* a removal whose directory is already gone stops and demands an explicit
  reconciliation: a missing directory is not evidence of a safe removal;
* failure cleanup only removes a worktree that carries the ownership marker
  this manager writes; an ambiguous Git failure keeps the pending intent for
  reconciliation instead of deleting a directory it cannot prove it created;
* creation and removal first record a durable intent in the sidecar intent
  journal beside the database before touching Git, so a crash between the Git
  change and the recorded fact is resumed on retry from the actual Git state; a
  creation fact must close that pending intent; a failed creation keeps its
  pending intent with a failure reason, and is marked abandoned once Git proves
  nothing was left behind;
* a resumed creation keeps its existing directory and pending intent when the
  completion fact cannot be recorded; such a worktree is never deleted,
  because this call did not create it;
* failure cleanup removes only the worktree it just created and keeps the
  branch on disk for audit;
* every successful write appends exactly one `worktree.*` event to the store;
  a pending intent is never an event, so a successful creation adds exactly one
  event and it is `worktree.created`.

Verification worktrees (ADR-016, Requirement #5 W2) are a second, separate
kind. A release gate checks one fixed candidate SHA -- usually a pull request
head written by an external front desk -- in a directory this manager owns:

* it is detached at the target SHA, never on a branch, so it cannot advance or
  delete any branch;
* the target commit must already be present locally and must descend from the
  claim's recorded base SHA; this module never fetches, so obtaining the commit
  is the caller's step and a missing commit is refused, not fetched;
* every attempt gets its own path under the `verify/` directory of the
  registered root, derived from the claim, the target SHA and a random attempt
  token; removal needs that token, so one gate cannot remove another's
  directory, and Claim worktrees may never be placed in `verify/`;
* an intent record is written beside the path before Git runs, so a checkout
  that was killed (leaving Git's "initializing" lock) or a crash before the
  marker stays discoverable and removable, and never blocks a new attempt;
* the same repository, configuration, filter and partial-clone refusals apply
  to the checkout and to the target tree before any checkout;
* it carries its own ownership marker, whose shape can never match a Claim
  worktree marker, and removal requires that marker, the detached target HEAD
  and a clean status including ignored files; removal never forces, so a
  verification run that leaves anything behind keeps the directory for
  inspection;
* it holds no work and appends no event: the gate records the verification
  outcome itself, and the intent records plus the markers are the recovery
  facts (`verification_attempts`).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Sequence

from .errors import (
    ClaimConflict,
    ControlPlaneError,
    UnsafeWorktreePath,
    WorktreeConflict,
    WorktreeDrifted,
    WorktreeFactCommitUncertain,
    WorktreeNotClean,
)
from .store import ControlStore, WorktreeFacts, from_iso, utc_now

#: Fixed environment for every git invocation: no inherited proxy, credential,
#: SSH, GPG or editor configuration can change the result.
GIT_ENVIRONMENT: dict[str, str] = {
    "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
    "LC_ALL": "C",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    # Refuse the lazy object fetch: a partial clone must never reach a remote.
    "GIT_NO_LAZY_FETCH": "1",
    # A replace ref rewrites what a SHA means.  Refusing it keeps every read
    # (cat-file, checkout, worktree add) on the original object.
    "GIT_NO_REPLACE_OBJECTS": "1",
}

#: Configuration overrides prefixed to every git invocation. Repository-local
#: configuration still loads, so hooks, the filesystem monitor, attribute files
#: and recursive submodule updates are neutralized explicitly. The list is flat
#: and literal so the boundary checker can resolve every token statically.
GIT_PREFIX_ARGUMENTS: tuple[str, ...] = (
    "--no-replace-objects",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    # The evidence digest is content-level, but these settings are still forced
    # so a repository cannot make its own status cheap and stale: fileMode and
    # trustctime false would hide a chmod or an equal-length rewrite, and
    # checkStat/ignoreStat would let Git assume a tracked file is unchanged.
    "-c",
    "core.fileMode=true",
    "-c",
    "core.trustctime=true",
    "-c",
    "core.checkStat=default",
    "-c",
    "core.ignoreStat=false",
    "-c",
    "diff.ignoreSubmodules=none",
    "-c",
    "core.attributesFile=/dev/null",
    "-c",
    "submodule.recurse=false",
    # An untrusted tree is checked out: keep Git's refusal of names that a
    # case-folding or NTFS-like filesystem would treat as `.git`.
    "-c",
    "core.protectHFS=true",
    "-c",
    "core.protectNTFS=true",
)

#: Status arguments that also report ignored files, so a removal cannot delete
#: ignored local artifacts and a creation cannot run from an unclean checkout.
GIT_STATUS_ARGUMENTS: tuple[str, ...] = (
    "status",
    "--porcelain=v1",
    "--untracked-files=all",
    "--ignored=matching",
)

#: The same status, NUL-terminated so a path containing a newline cannot forge
#: an evidence record.  Only the evidence digest uses this form.
GIT_EVIDENCE_STATUS_ARGUMENTS: tuple[str, ...] = (
    "status",
    "--porcelain=v1",
    "-z",
    "--untracked-files=all",
    "--ignored=matching",
)

WORKTREE_STATUSES = ("active", "missing", "dirty", "drift", "unknown")

_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_UNSAFE_BRANCH = re.compile(r"^[-.]|\.\.|\s")


def _is_literal_branch(branch: str) -> bool:
    """Whether branch is a literal name, not a ref shorthand Git expands.

    `git check-ref-format --branch` expands previous-branch syntax such as
    `@{-1}`, so it cannot prove the caller named a literal branch.  These are
    the local rules it would otherwise apply to a literal name.
    """
    if not branch or branch in {"HEAD", "@"}:
        return False
    if branch.startswith("-") or "@{" in branch:
        return False
    if any(character in branch for character in "..~^:?*[\\"):
        return False
    if any(character <= " " or ord(character) == 127 for character in branch):
        return False
    if branch.startswith(".") or branch.endswith(".") or branch.endswith("/"):
        return False
    if "//" in branch:
        return False
    for component in branch.split("/"):
        if not component or component.startswith(".") or component.endswith(".lock"):
            return False
    return True
_FILTER_ATTRIBUTE = re.compile(r"(?m)(?:^|\s)filter(?:=|[ \t]|$)")
_OWNER_FILE = "3t-worktree-owner"
_VERIFICATION_DIRECTORY = "verify"
_VERIFICATION_KIND = "verification"
_INTENT_KIND = "verification-intent"
_INTENT_SUFFIX = ".intent"
_ATTEMPT_BYTES = 6
_ATTEMPT_TOKEN = re.compile(r"[0-9a-f]{12}")
_ATTEMPT_NAME = re.compile(
    r"(?P<claim>[0-9a-f]{16})-(?P<sha>[0-9a-f]{40})-(?P<attempt>[0-9a-f]{12})"
)
#: The lock reason `git worktree add` writes while it is still checking out
#: (LC_ALL=C keeps it untranslated).  Only this lock may be lifted, and only
#: for an attempt whose creation intent matches and that carries no marker.
_GIT_INITIALIZING_LOCK = "initializing"
_UNREGISTERED = object()
_DETACHED = "HEAD"


@dataclass(frozen=True)
class WorktreeHandle:
    """A worktree whose creation or head advance was recorded."""

    claim_id: str
    path: str
    branch: str
    base_sha: str
    head_sha: str


@dataclass(frozen=True)
class VerificationWorktree:
    """One verification attempt: a detached worktree at a fixed candidate SHA."""

    claim_id: str
    target_sha: str
    path: str
    attempt: str


@dataclass(frozen=True)
class WorktreeStatus:
    """Observation of a recorded worktree; never a substitute for its facts."""

    claim_id: str
    status: str
    path: str | None
    branch: str | None
    expected_head: str | None
    actual_head: str | None
    detail: str


class WorktreeManager:
    """Create, verify, advance and remove the worktree of one Claim."""

    def __init__(
        self,
        store: ControlStore,
        *,
        checkout_root: str | os.PathLike[str],
        worktree_root: str | os.PathLike[str],
        git_executable: str = "git",
        timeout_seconds: float = 120.0,
    ) -> None:
        checkout = Path(checkout_root).resolve()
        root = Path(worktree_root).resolve()
        if not checkout.is_dir():
            raise UnsafeWorktreePath("the checkout root must be an existing directory")
        if not root.is_dir():
            raise UnsafeWorktreePath("the worktree root must be an existing directory")
        if root == checkout or checkout in root.parents:
            raise UnsafeWorktreePath("the worktree root must live outside the checkout")
        if root in checkout.parents:
            raise UnsafeWorktreePath("the checkout must not live inside the worktree root")
        if not git_executable:
            raise ControlPlaneError("a git executable is required")
        # The command line always names the literal program "git"; only the PATH
        # entry is derived from the validated executable, so the program that
        # runs is the one the caller proved and the boundary stays static.
        executable_directory = os.path.dirname(git_executable)
        if executable_directory:
            if os.path.basename(git_executable) != "git":
                raise ControlPlaneError("the git executable must be named git")
            search_path = f"{executable_directory}:{GIT_ENVIRONMENT['PATH']}"
        elif git_executable != "git":
            raise ControlPlaneError("the git executable must be named git")
        else:
            search_path = GIT_ENVIRONMENT["PATH"]
        if timeout_seconds <= 0:
            raise ControlPlaneError("timeout_seconds must be positive")
        bound_checkout = getattr(store, "checkout_root", None)
        if bound_checkout is None:
            raise UnsafeWorktreePath(
                "the store does not expose the checkout it is bound to"
            )
        if bound_checkout != checkout:
            raise UnsafeWorktreePath(
                "the store is bound to a different checkout than the manager"
            )
        self._store = store
        self._checkout = checkout
        self._root = root
        self._git = git_executable
        self._environment = dict(GIT_ENVIRONMENT)
        self._environment["PATH"] = search_path
        self._timeout = timeout_seconds

    # -- public operations ---------------------------------------------

    def create(self, claim_id: str) -> WorktreeHandle:
        """Create the recorded worktree or stop without leaving one behind."""
        claim = self._store.get_claim(claim_id)
        if claim.state != "active":
            raise ClaimConflict(
                f"claim {claim_id} is {claim.state}; a worktree needs an active claim"
            )
        if utc_now() >= from_iso(claim.lease_expires_at):
            raise ClaimConflict(
                f"claim {claim_id} lease expired at {claim.lease_expires_at};"
                " a worktree needs a live claim"
            )
        recorded = claim.worktree
        target = self._checked_path(recorded)
        verification_root = self._root / _VERIFICATION_DIRECTORY
        if target == verification_root or verification_root in target.parents:
            raise UnsafeWorktreePath(
                "a claim worktree must not live in the verification directory"
            )
        facts = self._store.worktree_facts(claim_id)
        if facts.path is not None:
            raise WorktreeConflict(f"claim {claim_id} already recorded a worktree")
        branch = claim.branch
        if not branch or _UNSAFE_BRANCH.search(branch):
            raise WorktreeConflict(f"branch {branch!r} is not a safe branch name")
        self._assert_valid_branch(branch)
        self._assert_checkout_identity()
        # Refuse filter drivers before the first status call: status applies
        # clean filters and can therefore run configured code.
        self._assert_no_filter_configuration(self._checkout)
        self._assert_not_partial_clone(self._checkout)
        self._assert_no_gitdir_filter_attributes(self._checkout)
        self._assert_checkout_clean()
        recorded_base = claim.base_sha
        if _FULL_SHA.fullmatch(recorded_base) is None:
            raise WorktreeDrifted(
                "the claim records a base SHA that is not a full lowercase"
                " 40-character commit SHA"
            )
        head = self._commit(self._checkout, "HEAD")
        base = self._commit(self._checkout, recorded_base)
        if base != recorded_base:
            raise WorktreeDrifted(
                f"the base SHA resolves to {base}, not {recorded_base}"
            )
        if not self._is_ancestor(base, head):
            raise WorktreeDrifted(f"base SHA {base} is not an ancestor of {head}")
        self._assert_no_filter_attributes(base)
        # A closed creation intent without its durable event is no longer a
        # recoverable state: worktree_facts fails closed on it before Git runs.
        if facts.pending_create:
            resumed = self._resume_create(claim_id, recorded, target, branch, base)
            if resumed is not None:
                return resumed
        if self._branch_exists(branch):
            raise WorktreeConflict(f"branch {branch} already exists")
        if os.path.lexists(target):
            raise WorktreeConflict(f"path {target} already exists")
        # Ownership is taken the moment git worktree add succeeds: a later
        # validation failure must clean up the directory this call created even
        # though no ownership marker exists yet.
        added_this_call = False
        self._store.record_worktree_create_pending(
            claim_id, path=recorded, branch=branch, base_sha=base
        )
        try:
            self._run_command(
                ["worktree", "add", "-q", "-b", branch, str(target), base],
                cwd=self._checkout,
            )
            added_this_call = True
        except ControlPlaneError as exc:
            # Only a worktree this call provably created (its ownership marker
            # matches this claim, branch and base) may be cleaned up. An
            # ambiguous failure keeps the pending intent so a retry can
            # reconcile against Git state.
            abandoned = False
            if self._marker_matches(
                target, claim_id=claim_id, branch=branch, base_sha=base
            ):
                self._discard_created(target)
                tip = self._branch_tip(branch)
                if not os.path.lexists(target) and tip is None:
                    self._store.record_worktree_create_abandoned(
                        claim_id, reason=str(exc)
                    )
                    abandoned = True
            if not abandoned:
                self._note_intent_failure(claim_id, "create", str(exc))
            raise
        created = False
        keep_evidence = False
        try:
            self._assert_no_gitdir_filter_attributes(target)
            actual = self._commit(target, "HEAD")
            actual_branch = self._branch_name(target)
            if actual != base or actual_branch != branch:
                raise WorktreeDrifted(
                    f"the new worktree is at {actual} on {actual_branch},"
                    f" not {base} on {branch}"
                )
            self._write_owner(target, claim_id=claim_id, branch=branch, base_sha=base)
            evidence = self._evidence_digest(target)
            self._store.record_worktree_created(
                claim_id,
                path=recorded,
                branch=branch,
                base_sha=base,
                evidence_digest=evidence,
            )
            created = True
        except WorktreeFactCommitUncertain as exc:
            # The fact COMMIT may have taken effect.  The directory, its branch
            # and the pending intent are the only evidence that can reconcile
            # it, so fail closed and keep all of them.
            keep_evidence = True
            self._note_intent_failure(claim_id, "create", str(exc))
            raise
        except ControlPlaneError as exc:
            self._note_intent_failure(claim_id, "create", str(exc))
            raise
        finally:
            if (
                not created
                and not keep_evidence
                and not self._creation_fact_recorded(
                    claim_id, recorded, branch, base
                )
            ):
                owned = False
                if added_this_call:
                    # The branch name is the only cheap proof this directory is
                    # the one this call added; a moved HEAD keeps it on disk.
                    try:
                        owned = self._branch_name(target) == branch
                    except ControlPlaneError:
                        owned = False
                if owned or self._marker_matches(
                    target, claim_id=claim_id, branch=branch, base_sha=base
                ):
                    self._discard_created(target)
        return WorktreeHandle(
            claim_id=claim_id,
            path=recorded,
            branch=branch,
            base_sha=base,
            head_sha=base,
        )

    def verify(self, claim_id: str) -> WorktreeStatus:
        """Classify the recorded worktree without changing anything."""
        facts = self._store.worktree_facts(claim_id)
        if facts.path is None or facts.head_sha is None:
            return WorktreeStatus(
                claim_id=claim_id,
                status="unknown",
                path=None,
                branch=None,
                expected_head=None,
                actual_head=None,
                detail="no worktree was recorded",
            )
        base = WorktreeStatus(
            claim_id=claim_id,
            status="missing",
            path=facts.path,
            branch=facts.branch,
            expected_head=facts.head_sha,
            actual_head=None,
            detail="",
        )
        if facts.removed:
            return replace(base, detail="the recorded worktree was removed")
        path = Path(facts.path)
        if not os.path.lexists(path):
            return replace(base, detail="the recorded worktree is absent")
        if path.is_symlink() or not path.is_dir():
            return replace(
                base,
                status="unknown",
                detail="the recorded path is not a real directory",
            )
        try:
            actual = self._commit(path, "HEAD")
            actual_branch = self._branch_name(path)
        except ControlPlaneError:
            return replace(
                base,
                status="unknown",
                detail="the recorded path is not a git worktree",
            )
        if actual != facts.head_sha:
            return replace(
                base,
                status="drift",
                actual_head=actual,
                detail=f"HEAD {actual} differs from recorded {facts.head_sha}",
            )
        if actual_branch != facts.branch:
            return replace(
                base,
                status="drift",
                actual_head=actual,
                detail=f"branch {actual_branch} differs from recorded {facts.branch}",
            )
        if not self._owner_matches(path, facts):
            return replace(
                base,
                status="unknown",
                actual_head=actual,
                detail="the recorded path lacks the creation ownership marker",
            )
        if facts.evidence_digest is None:
            return replace(
                base,
                status="unknown",
                actual_head=actual,
                detail="the recorded worktree has no evidence digest",
            )
        try:
            self._assert_no_filter_configuration(path)
            self._assert_not_partial_clone(path)
            self._assert_no_gitdir_filter_attributes(path)
            pending = self._pending(path)
            evidence = None if pending else self._evidence_digest(path)
        except ControlPlaneError as exc:
            return replace(
                base,
                status="unknown",
                actual_head=actual,
                detail=str(exc),
            )
        if pending:
            return replace(
                base,
                status="dirty",
                actual_head=actual,
                detail=f"{len(pending.splitlines())} pending path(s)",
            )
        if evidence != facts.evidence_digest:
            return replace(
                base,
                status="dirty",
                actual_head=actual,
                detail="the worktree content differs from the recorded evidence digest",
            )
        return replace(
            base,
            status="active",
            actual_head=actual,
            detail="clean at the recorded head",
        )

    def record_head(self, claim_id: str, head: str) -> WorktreeHandle:
        """Record a fast-forward of the worktree from its recorded head."""
        facts = self._store.worktree_facts(claim_id)
        self._require_recorded(facts)
        if facts.pending_remove:
            raise WorktreeConflict(
                "a removal intent is pending; cancel it before recording a new head"
            )
        if _FULL_SHA.fullmatch(head) is None:
            raise WorktreeDrifted("head must be a full lowercase 40-character SHA")
        path = Path(str(facts.path))
        if not os.path.lexists(path) or path.is_symlink() or not path.is_dir():
            raise WorktreeConflict("the recorded worktree is missing or not a directory")
        self._assert_owner(path, facts)
        self._assert_not_partial_clone(path)
        if self._branch_name(path) != facts.branch:
            raise WorktreeDrifted("the worktree branch differs from the recorded branch")
        actual = self._commit(path, "HEAD")
        if actual != head:
            raise WorktreeDrifted(f"the worktree is at {actual}, not {head}")
        expected = facts.head_sha
        if expected is None:
            raise WorktreeConflict("the recorded worktree has no expected head")
        if head == expected:
            raise WorktreeConflict("the recorded head already equals the worktree HEAD")
        if not self._is_ancestor(expected, head):
            raise WorktreeDrifted(f"{head} does not descend from the recorded head {expected}")
        updated = self._store.record_worktree_head(
            claim_id,
            previous_head=expected,
            head=head,
            evidence_digest=self._evidence_digest(path),
        )
        return WorktreeHandle(
            claim_id=claim_id,
            path=str(path),
            branch=str(updated.branch),
            base_sha=str(updated.base_sha),
            head_sha=str(updated.head_sha),
        )

    def remove(self, claim_id: str) -> None:
        """Remove the recorded worktree only when nothing would be lost."""
        facts = self._store.worktree_facts(claim_id)
        self._require_recorded(facts)
        recorded = str(facts.path)
        path = self._checked_path(recorded)
        if facts.pending_remove and not os.path.lexists(path):
            if self._worktree_registered(path):
                raise WorktreeConflict(
                    f"git still registers {path}; keep the pending removal"
                    " intent and reconcile it explicitly"
                )
            self._store.record_worktree_removed(claim_id, path=recorded)
            return
        if not os.path.lexists(path):
            raise WorktreeConflict(
                f"recorded worktree {path} is absent; a missing directory is not"
                " evidence of a safe removal, reconcile it explicitly"
            )
        if path.is_symlink() or not path.is_dir():
            raise UnsafeWorktreePath("the recorded worktree is not a real directory")
        self._assert_owner(path, facts)
        self._assert_not_partial_clone(path)
        actual = self._commit(path, "HEAD")
        if actual != facts.head_sha:
            raise WorktreeDrifted(
                f"the worktree is at {actual}, not the recorded {facts.head_sha}"
            )
        if self._branch_name(path) != facts.branch:
            raise WorktreeDrifted("the worktree branch differs from the recorded branch")
        self._assert_no_filter_configuration(path)
        self._assert_no_gitdir_filter_attributes(path)
        pending = self._pending(path)
        if pending:
            raise WorktreeNotClean(
                f"the worktree has {len(pending.splitlines())} pending path(s)"
            )
        if facts.evidence_digest is None:
            raise WorktreeConflict(
                "the recorded worktree has no evidence digest; refusing a removal"
                " no content check can prove safe"
            )
        if self._evidence_digest(path) != facts.evidence_digest:
            raise WorktreeNotClean(
                "the worktree content differs from the recorded evidence digest"
            )
        if not facts.pending_remove:
            self._store.record_worktree_remove_pending(claim_id)
        try:
            self._run_command(["worktree", "remove", str(path)], cwd=self._checkout)
        except ControlPlaneError as exc:
            if os.path.lexists(path):
                self._store.record_worktree_remove_cancelled(
                    claim_id, reason=str(exc)
                )
            raise
        self._store.record_worktree_removed(claim_id, path=recorded)

    # -- verification worktrees ----------------------------------------

    def create_verification(
        self, claim_id: str, target_sha: str
    ) -> VerificationWorktree:
        """Check out one fixed candidate SHA, detached, for a release gate.

        The commit must already exist locally and descend from the claim's
        recorded base SHA.  Nothing is fetched, no branch is created and no
        event is appended.  Every call is a new attempt with its own path; an
        intent record is written before Git runs, so a killed or crashed
        checkout stays discoverable through `verification_attempts` and never
        blocks the next attempt.  A validation failure after the checkout
        removes only the directory this call added.
        """
        if _FULL_SHA.fullmatch(target_sha) is None:
            raise WorktreeDrifted(
                "the target must be a full lowercase 40-character commit SHA"
            )
        claim = self._store.get_claim(claim_id)
        if claim.state != "active":
            raise ClaimConflict(
                f"claim {claim_id} is {claim.state}; verification needs an active claim"
            )
        if utc_now() >= from_iso(claim.lease_expires_at):
            raise ClaimConflict(
                f"claim {claim_id} lease expired at {claim.lease_expires_at};"
                " verification needs a live claim"
            )
        recorded_base = claim.base_sha
        if _FULL_SHA.fullmatch(recorded_base) is None:
            raise WorktreeDrifted(
                "the claim records a base SHA that is not a full lowercase"
                " 40-character commit SHA"
            )
        self._assert_checkout_identity()
        self._assert_no_filter_configuration(self._checkout)
        self._assert_not_partial_clone(self._checkout)
        self._assert_no_gitdir_filter_attributes(self._checkout)
        if not self._commit_present(target_sha):
            raise WorktreeConflict(
                f"commit {target_sha} is not present locally; fetch it before"
                " verification, this manager never fetches"
            )
        target = self._commit(self._checkout, target_sha)
        if target != target_sha:
            raise WorktreeDrifted(f"the target resolves to {target}, not {target_sha}")
        if self._commit(self._checkout, recorded_base) != recorded_base:
            raise WorktreeDrifted(f"the claim base {recorded_base} does not resolve")
        if not self._is_ancestor(recorded_base, target):
            raise WorktreeDrifted(
                f"target {target} does not descend from the claim base {recorded_base}"
            )
        self._assert_no_filter_attributes(target)
        attempt = secrets.token_hex(_ATTEMPT_BYTES)
        path = self._verification_path(claim_id, target, attempt, create_parent=True)
        if os.path.lexists(path):
            raise WorktreeConflict(f"verification path {path} already exists")
        intent = self._write_verification_intent(
            path, claim_id=claim_id, target_sha=target, attempt=attempt
        )
        # A failed or killed add keeps the intent: whatever Git left behind is
        # then recoverable through remove_verification with this attempt.
        self._run_command(
            ["worktree", "add", "-q", "--detach", str(path), target], cwd=self._checkout
        )
        ready = False
        try:
            self._assert_no_gitdir_filter_attributes(path)
            actual = self._commit(path, "HEAD")
            actual_branch = self._branch_name(path)
            if actual != target or actual_branch != _DETACHED:
                raise WorktreeDrifted(
                    f"the verification worktree is at {actual} on {actual_branch},"
                    f" not detached at {target}"
                )
            self._write_verification_owner(
                path, claim_id=claim_id, target_sha=target, attempt=attempt
            )
            ready = True
        finally:
            if not ready:
                self._discard_created(path)
                if not os.path.lexists(path) and not self._worktree_registered(path):
                    self._unlink_intent(intent)
        return VerificationWorktree(
            claim_id=claim_id, target_sha=target, path=str(path), attempt=attempt
        )

    def verification_attempts(self, claim_id: str) -> list[VerificationWorktree]:
        """List the recorded verification attempts of one claim, oldest name first.

        Intent records are the recovery facts: an attempt whose checkout was
        killed or whose process crashed is listed even without a marker.
        """
        parent = self._verification_parent(create=False)
        if parent is None:
            return []
        prefix = self._claim_digest(claim_id) + "-"
        found: list[VerificationWorktree] = []
        for entry in sorted(parent.iterdir()):
            name = entry.name
            if not (name.startswith(prefix) and name.endswith(_INTENT_SUFFIX)):
                continue
            match = _ATTEMPT_NAME.fullmatch(name[: -len(_INTENT_SUFFIX)])
            if match is None or match.group("claim") + "-" != prefix:
                continue
            record = self._read_verification_intent(entry)
            expected = self._verification_marker(
                claim_id=claim_id,
                target_sha=match.group("sha"),
                attempt=match.group("attempt"),
                kind=_INTENT_KIND,
            )
            if record != expected:
                continue
            found.append(
                VerificationWorktree(
                    claim_id=claim_id,
                    target_sha=match.group("sha"),
                    path=str(parent / name[: -len(_INTENT_SUFFIX)]),
                    attempt=match.group("attempt"),
                )
            )
        return found

    def remove_verification(
        self, claim_id: str, target_sha: str, attempt: str
    ) -> bool:
        """Remove one verification attempt; False means its worktree is gone.

        The claim may already be released.  Removal never forces: ownership
        (the marker, or for an interrupted creation the matching intent), the
        detached target HEAD and a clean status (ignored files included) are
        all required, otherwise the directory is kept for inspection.  Only
        Git's own "initializing" lock left by an interrupted add is lifted.
        """
        if _FULL_SHA.fullmatch(target_sha) is None:
            raise WorktreeDrifted(
                "the target must be a full lowercase 40-character commit SHA"
            )
        if _ATTEMPT_TOKEN.fullmatch(attempt) is None:
            raise WorktreeConflict("the attempt must be the token create_verification returned")
        self._store.get_claim(claim_id)
        path = self._verification_path(claim_id, target_sha, attempt, create_parent=False)
        intent = path.with_name(path.name + _INTENT_SUFFIX)
        intent_matches = self._read_verification_intent(intent) == self._verification_marker(
            claim_id=claim_id, target_sha=target_sha, attempt=attempt, kind=_INTENT_KIND
        )
        if not os.path.lexists(path):
            if self._worktree_registered(path):
                raise WorktreeConflict(
                    f"git still registers {path} although it is absent;"
                    " reconcile it explicitly"
                )
            if intent_matches:
                self._unlink_intent(intent)
            return False
        if path.is_symlink() or not path.is_dir():
            raise UnsafeWorktreePath("the verification path is not a real directory")
        marked = self._verification_owner_matches(
            path, claim_id=claim_id, target_sha=target_sha, attempt=attempt
        )
        if not marked and not intent_matches:
            raise WorktreeConflict(
                "the verification path carries neither the verification ownership"
                " marker nor a matching creation intent"
            )
        lock = self._worktree_lock(path)
        if lock is _UNREGISTERED:
            raise WorktreeConflict(f"git does not register {path} as a worktree")
        if lock is not None and (marked or lock != _GIT_INITIALIZING_LOCK):
            raise WorktreeConflict(
                f"the verification worktree is locked ({lock!r}); reconcile it explicitly"
            )
        self._assert_not_partial_clone(path)
        actual = self._commit(path, "HEAD")
        actual_branch = self._branch_name(path)
        if actual != target_sha or actual_branch != _DETACHED:
            raise WorktreeDrifted(
                f"the verification worktree is at {actual} on {actual_branch},"
                f" not detached at {target_sha}"
            )
        self._assert_no_filter_configuration(path)
        self._assert_no_gitdir_filter_attributes(path)
        pending = self._pending(path)
        if pending:
            raise WorktreeNotClean(
                f"the verification worktree has {len(pending.splitlines())}"
                " pending path(s); it is kept for inspection"
            )
        if lock is not None:
            self._run_command(["worktree", "unlock", str(path)], cwd=self._checkout)
        self._run_command(["worktree", "remove", str(path)], cwd=self._checkout)
        if intent_matches:
            self._unlink_intent(intent)
        return True

    @staticmethod
    def _claim_digest(claim_id: str) -> str:
        return hashlib.sha256(claim_id.encode("utf-8")).hexdigest()[:16]

    def _verification_parent(self, *, create: bool) -> Path | None:
        parent = self._root / _VERIFICATION_DIRECTORY
        if create and not os.path.lexists(parent):
            try:
                parent.mkdir()
            except FileExistsError:
                pass
            except OSError as exc:
                raise ControlPlaneError(
                    f"cannot create the verification directory: {exc}"
                ) from exc
        if not os.path.lexists(parent):
            return None
        if parent.is_symlink() or not parent.is_dir():
            raise UnsafeWorktreePath(
                "the verification directory must be a real directory"
            )
        return parent

    def _verification_path(
        self, claim_id: str, target_sha: str, attempt: str, *, create_parent: bool
    ) -> Path:
        parent = self._verification_parent(create=create_parent)
        if parent is None:
            parent = self._root / _VERIFICATION_DIRECTORY
        name = f"{self._claim_digest(claim_id)}-{target_sha}-{attempt}"
        return self._checked_path(str(parent / name))

    def _commit_present(self, sha: str) -> bool:
        """Whether the commit exists locally; any lookup error counts as absent."""
        completed = self._invoke(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=self._checkout)
        return completed.returncode == 0

    def _worktree_lock(self, path: Path) -> str | None | object:
        """Return Git's lock reason for path, None when unlocked, or _UNREGISTERED."""
        listing = self._run_command(
            ["worktree", "list", "--porcelain", "-z"], cwd=self._checkout
        )
        current: Path | None = None
        lock: str | None = None
        found = False
        for field in listing.split("\x00") + [""]:
            if field.startswith("worktree "):
                current = Path(field[len("worktree "):]).resolve()
                lock = None
            elif field == "locked" or field.startswith("locked "):
                lock = field[len("locked "):] if field.startswith("locked ") else ""
            elif field == "":
                if current == path:
                    found = True
                    break
                current = None
        if not found:
            return _UNREGISTERED
        return lock

    def _verification_marker(
        self,
        *,
        claim_id: str,
        target_sha: str,
        attempt: str,
        kind: str = _VERIFICATION_KIND,
    ) -> dict[str, str]:
        return {
            "kind": kind,
            "claim_id": claim_id,
            "target_sha": target_sha,
            "attempt": attempt,
        }

    def _write_verification_intent(
        self, path: Path, *, claim_id: str, target_sha: str, attempt: str
    ) -> Path:
        intent = path.with_name(path.name + _INTENT_SUFFIX)
        record = self._verification_marker(
            claim_id=claim_id, target_sha=target_sha, attempt=attempt, kind=_INTENT_KIND
        )
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(intent, flags, 0o600)
        except OSError as exc:
            raise ControlPlaneError(
                f"cannot record the verification intent: {exc}"
            ) from exc
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True))
        return intent

    def _read_verification_intent(self, intent: Path) -> dict[str, str] | None:
        try:
            descriptor = os.open(intent, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            return None
        try:
            with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
                record = json.loads(handle.read(4096))
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        return record if isinstance(record, dict) else None

    def _unlink_intent(self, intent: Path) -> None:
        try:
            intent.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise ControlPlaneError(
                f"cannot retire the verification intent {intent.name}: {exc}"
            ) from exc

    def _write_verification_owner(
        self, path: Path, *, claim_id: str, target_sha: str, attempt: str
    ) -> None:
        marker = self._verification_marker(
            claim_id=claim_id, target_sha=target_sha, attempt=attempt
        )
        try:
            self._owner_path(path).write_text(
                json.dumps(marker, sort_keys=True), encoding="utf-8"
            )
        except OSError as exc:
            raise ControlPlaneError(
                f"cannot write the verification ownership marker: {exc}"
            ) from exc

    def _verification_owner_matches(
        self, path: Path, *, claim_id: str, target_sha: str, attempt: str
    ) -> bool:
        try:
            text = self._owner_path(path).read_text(encoding="utf-8")
        except (OSError, ControlPlaneError, UnicodeDecodeError):
            return False
        try:
            marker = json.loads(text)
        except ValueError:
            return False
        return marker == self._verification_marker(
            claim_id=claim_id, target_sha=target_sha, attempt=attempt
        )

    # -- validation helpers --------------------------------------------

    def _require_recorded(self, facts: WorktreeFacts) -> None:
        if facts.path is None:
            raise WorktreeConflict(f"claim {facts.claim_id} has no recorded worktree")
        if facts.removed:
            raise WorktreeConflict(
                f"claim {facts.claim_id} recorded its worktree removed"
            )

    def _checked_path(self, recorded: str) -> Path:
        candidate = Path(recorded)
        if not candidate.is_absolute():
            raise UnsafeWorktreePath("the recorded worktree path must be absolute")
        resolved = candidate.resolve()
        if resolved == self._checkout or self._checkout in resolved.parents:
            raise UnsafeWorktreePath("the worktree must live outside the checkout")
        if resolved == self._root or self._root not in resolved.parents:
            raise UnsafeWorktreePath("the worktree must live inside the registered root")
        if candidate.is_symlink():
            raise UnsafeWorktreePath("the worktree path must not be a symlink")
        return resolved

    def _assert_checkout_identity(self) -> None:
        toplevel = Path(
            self._run_command(["rev-parse", "--show-toplevel"], cwd=self._checkout)
        ).resolve()
        if toplevel != self._checkout:
            raise UnsafeWorktreePath("the checkout root is not the repository toplevel")

    def _assert_checkout_clean(self) -> None:
        pending = self._pending(self._checkout)
        if pending:
            raise WorktreeNotClean(
                f"the checkout has {len(pending.splitlines())} pending path(s)"
            )

    def _assert_no_filter_attributes(self, base: str) -> None:
        listing = self._run_command(
            ["ls-tree", "-r", "--name-only", "-z", base], cwd=self._checkout
        )
        for entry in listing.split("\x00"):
            name = entry.strip()
            # Case-insensitive: on a case-folding filesystem `.GITATTRIBUTES`
            # is read as `.gitattributes` once it is checked out.
            folded = name.lower()
            if not name or not (
                folded == ".gitattributes" or folded.endswith("/.gitattributes")
            ):
                continue
            text = self._run_command(
                ["cat-file", "blob", f"{base}:{name}"], cwd=self._checkout
            )
            if _FILTER_ATTRIBUTE.search(text):
                raise WorktreeConflict(
                    f"{name} declares a filter driver; refusing to run a checkout filter"
                )

    def _assert_no_filter_configuration(self, repository: Path) -> None:
        """Refuse any configuration scope that runs a checkout filter.

        Every scope is inspected, not only the repository-local one: with
        extensions.worktreeConfig a filter driver can live in the worktree
        scope (config.worktree), which --local never reads.
        """
        completed = self._invoke(
            ["config", "--show-scope", "--get-regexp", r"^filter\."], cwd=repository
        )
        if completed.returncode not in (0, 1):
            raise ControlPlaneError("git config failed")
        for line in completed.stdout.splitlines():
            fields = line.split()
            if len(fields) < 2:
                continue
            if re.search(r"\.(?:smudge|clean|process)$", fields[1]):
                raise WorktreeConflict(
                    f"configuration scope {fields[0]!r} defines a checkout filter"
                    " driver; refusing to run one"
                )

    def _assert_not_partial_clone(self, repository: Path) -> None:
        """Refuse a partial clone: a missing object could trigger a fetch."""
        completed = self._invoke(
            ["config", "--get-regexp", r"^(extensions\.partialClone|remote\..*\.promisor)$"],
            cwd=repository,
        )
        if completed.returncode not in (0, 1):
            raise ControlPlaneError("git config failed")
        if completed.returncode == 0 and completed.stdout.strip():
            raise WorktreeConflict(
                "the repository is a partial clone; a lazy object fetch could"
                " reach a remote, so the worktree manager refuses it"
            )
        directories = {
            self._git_directory(repository, "--git-dir"),
            self._git_directory(repository, "--git-common-dir"),
        }
        for git_directory in sorted(directories):
            for pack in sorted(
                (git_directory / "objects" / "pack").glob("*.promisor")
            ):
                raise WorktreeConflict(
                    f"the repository holds promisor pack {pack.name}; refusing Git"
                    " that could fetch it"
                )

    def _git_directory(self, repository: Path, flag: str) -> Path:
        raw = self._run_command(["rev-parse", flag], cwd=repository)
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = repository / candidate
        return candidate.resolve()

    def _assert_no_gitdir_filter_attributes(self, repository: Path) -> None:
        """Refuse git directory info/attributes entries that declare a filter."""
        seen: set[Path] = set()
        for flag in ("--git-common-dir", "--git-dir"):
            candidate = self._git_directory(repository, flag) / "info" / "attributes"
            if candidate in seen:
                continue
            seen.add(candidate)
            if not candidate.is_file():
                continue
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                raise ControlPlaneError(
                    f"git directory attributes are unreadable: {exc}"
                ) from exc
            if _FILTER_ATTRIBUTE.search(text):
                raise WorktreeConflict(
                    f"{candidate} declares a filter driver;"
                    " refusing to run a checkout filter"
                )

    def _pending(self, repository: Path) -> str:
        return self._run_command(list(GIT_STATUS_ARGUMENTS), cwd=repository)

    def _pending_raw(self, repository: Path) -> str:
        completed = self._invoke(list(GIT_EVIDENCE_STATUS_ARGUMENTS), cwd=repository)
        if completed.returncode != 0:
            output = (completed.stderr or completed.stdout).strip().splitlines()
            first = output[0] if output else "no output"
            raise ControlPlaneError(f"git status failed: {first}")
        return completed.stdout

    def _evidence(self, repository: Path) -> tuple[str, str]:
        """Return the content-level evidence digest and the raw status.

        The digest covers HEAD, the branch, the status records, the full index
        (mode, blob and path for every stage), every tracked worktree entry --
        its presence, its executable bit, its symlink target or the bytes of a
        regular file -- and the content of the git directory attribute files.
        It is computed from file content, never from cached stat data, so a
        repository-local core.fileMode, core.trustctime, core.checkStat or
        core.ignoreStat cannot make a changed file look clean.
        """
        pending = self._pending_raw(repository)
        hasher = hashlib.sha256()

        def absorb(label: str, payload: bytes) -> None:
            hasher.update(label.encode("utf-8"))
            hasher.update(b"\x00")
            hasher.update(str(len(payload)).encode("ascii"))
            hasher.update(b"\x00")
            hasher.update(payload)

        absorb("head", self._commit(repository, "HEAD").encode("utf-8"))
        absorb("branch", self._branch_name(repository).encode("utf-8"))
        absorb("status", pending.encode("utf-8"))
        absorb(
            "index",
            self._run_command(["ls-files", "-s", "-z"], cwd=repository).encode(
                "utf-8"
            ),
        )
        listing = self._run_command(
            ["ls-tree", "-r", "-z", "--full-tree", "HEAD"], cwd=repository
        )
        for entry in listing.split("\x00"):
            if not entry:
                continue
            absorb("entry", entry.encode("utf-8"))
            _, name = entry.split("\t", 1)
            absorb("file", self._file_record(repository, name))
        for attributes in self._gitdir_attributes(repository):
            absorb("attributes", str(attributes).encode("utf-8"))
            absorb("attributes-bytes", attributes.read_bytes())
        return hasher.hexdigest(), pending

    def _evidence_digest(self, repository: Path) -> str:
        return self._evidence(repository)[0]

    def _file_record(self, repository: Path, name: str) -> bytes:
        """Describe one tracked worktree entry by content, not by stat data."""
        if not name or name.startswith("/") or ".." in name.split("/"):
            raise ControlPlaneError(f"refusing a tracked path outside the worktree: {name!r}")
        candidate = repository / name
        try:
            info = os.lstat(candidate)
        except FileNotFoundError:
            return b"absent"
        except OSError as exc:
            raise ControlPlaneError(
                f"the worktree entry {name!r} is unreadable: {exc}"
            ) from exc
        if stat.S_ISLNK(info.st_mode):
            target = os.readlink(candidate).encode("utf-8", "surrogateescape")
            return b"link:" + target
        if not stat.S_ISREG(info.st_mode):
            return b"other:" + str(stat.S_IFMT(info.st_mode)).encode("ascii")
        executable = b"exec" if info.st_mode & 0o111 else b"plain"
        try:
            content = candidate.read_bytes()
        except OSError as exc:
            raise ControlPlaneError(
                f"the worktree entry {name!r} is unreadable: {exc}"
            ) from exc
        return (
            b"file:"
            + executable
            + b":"
            + hashlib.sha256(content).hexdigest().encode("ascii")
        )

    def _gitdir_attributes(self, repository: Path) -> list[Path]:
        seen: set[Path] = set()
        found: list[Path] = []
        for flag in ("--git-common-dir", "--git-dir"):
            candidate = self._git_directory(repository, flag) / "info" / "attributes"
            if candidate in seen:
                continue
            seen.add(candidate)
            if candidate.is_file():
                found.append(candidate)
        return found

    def _commit(self, repository: Path, revision: str) -> str:
        return self._run_command(
            ["rev-parse", "--verify", f"{revision}^{{commit}}"], cwd=repository
        )

    def _branch_name(self, repository: Path) -> str:
        return self._run_command(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repository)

    def _branch_exists(self, branch: str) -> bool:
        completed = self._invoke(
            ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=self._checkout,
        )
        if completed.returncode not in (0, 1):
            raise ControlPlaneError("git show-ref failed")
        return completed.returncode == 0

    def _is_ancestor(self, ancestor: str, descendant: str) -> bool:
        completed = self._invoke(
            ["merge-base", "--is-ancestor", ancestor, descendant], cwd=self._checkout
        )
        if completed.returncode not in (0, 1):
            raise ControlPlaneError("git merge-base failed")
        return completed.returncode == 0

    def _worktree_registered(self, path: Path) -> bool:
        """Whether git still registers a worktree at path; failures fail closed."""
        try:
            listing = self._run_command(
                ["worktree", "list", "--porcelain", "-z"], cwd=self._checkout
            )
        except ControlPlaneError:
            return True
        for record in listing.split("\x00"):
            if not record.startswith("worktree "):
                continue
            try:
                registered = Path(record[len("worktree "):]).resolve()
            except OSError:
                return True
            if registered == path:
                return True
        return False

    # -- ownership marker ----------------------------------------------

    def _owner_path(self, path: Path) -> Path:
        git_directory = self._run_command(
            ["rev-parse", "--absolute-git-dir"], cwd=path
        )
        return Path(git_directory) / _OWNER_FILE

    def _write_owner(self, path: Path, *, claim_id: str, branch: str, base_sha: str) -> None:
        marker = {"claim_id": claim_id, "branch": branch, "base_sha": base_sha}
        try:
            self._owner_path(path).write_text(
                json.dumps(marker, sort_keys=True), encoding="utf-8"
            )
        except OSError as exc:
            raise ControlPlaneError(
                f"cannot write the worktree ownership marker: {exc}"
            ) from exc

    def _marker_matches(
        self, path: Path, *, claim_id: str, branch: str, base_sha: str
    ) -> bool:
        try:
            text = self._owner_path(path).read_text(encoding="utf-8")
        except (OSError, ControlPlaneError, UnicodeDecodeError):
            return False
        try:
            marker = json.loads(text)
        except ValueError:
            return False
        return marker == {"claim_id": claim_id, "branch": branch, "base_sha": base_sha}

    def _owner_matches(self, path: Path, facts: WorktreeFacts) -> bool:
        try:
            text = self._owner_path(path).read_text(encoding="utf-8")
        except (OSError, ControlPlaneError, UnicodeDecodeError):
            return False
        try:
            marker = json.loads(text)
        except ValueError:
            return False
        expected = {
            "claim_id": facts.claim_id,
            "branch": facts.branch,
            "base_sha": facts.base_sha,
        }
        return marker == expected

    def _assert_owner(self, path: Path, facts: WorktreeFacts) -> None:
        if not self._owner_matches(path, facts):
            raise WorktreeConflict(
                "the recorded worktree lacks the creation ownership marker"
            )

    def _resume_create(
        self,
        claim_id: str,
        recorded: str,
        target: Path,
        branch: str,
        base: str,
    ) -> WorktreeHandle | None:
        """Finish a pending creation; None means the intent left nothing to keep."""
        if os.path.lexists(target):
            actual = self._commit(target, "HEAD")
            actual_branch = self._branch_name(target)
            if actual != base or actual_branch != branch:
                raise WorktreeConflict(
                    f"the pending worktree is at {actual} on {actual_branch},"
                    f" not {base} on {branch}; reconcile it explicitly"
                )
            if not self._marker_matches(
                target, claim_id=claim_id, branch=branch, base_sha=base
            ):
                raise WorktreeConflict(
                    "the pending worktree carries no matching ownership marker;"
                    " keep the pending creation intent and reconcile it explicitly"
                )
            # This directory predates the call: either the previous call ran
            # git but crashed before recording, or a concurrent recovery left
            # it.  Removing it here would destroy work this call did not
            # create, so a failed completion keeps both the directory and the
            # pending intent and fails closed; only the branch that actually
            # ran git worktree add below may discard what it just created.
            try:
                self._store.record_worktree_created(
                    claim_id,
                    path=recorded,
                    branch=branch,
                    base_sha=base,
                    evidence_digest=self._evidence_digest(target),
                )
            except ControlPlaneError as exc:
                # The failure reason is recorded, but the directory and the
                # pending intent both survive: this call did not create them.
                self._note_intent_failure(claim_id, "create", str(exc))
                raise
            return WorktreeHandle(
                claim_id=claim_id,
                path=recorded,
                branch=branch,
                base_sha=base,
                head_sha=base,
            )
        tip = self._branch_tip(branch)
        if tip is None:
            self._store.record_worktree_create_abandoned(
                claim_id, reason="the pending intent left neither a directory nor a branch"
            )
            return None
        if tip != base:
            raise WorktreeConflict(
                f"branch {branch} is at {tip}, not the recorded base {base};"
                " a pending creation can only resume at its recorded base"
            )
        # Ownership is taken the moment git worktree add succeeds: this branch
        # of the resume runs git itself, so a later validation failure may
        # remove the directory it just created (never the branch).
        added_this_call = False
        try:
            self._run_command(
                ["worktree", "add", "-q", str(target), branch], cwd=self._checkout
            )
            added_this_call = True
            self._assert_no_gitdir_filter_attributes(target)
            actual = self._commit(target, "HEAD")
            actual_branch = self._branch_name(target)
            if actual != base or actual_branch != branch:
                raise WorktreeConflict(
                    f"the resumed worktree is at {actual} on {actual_branch},"
                    f" not {base} on {branch}; reconcile it explicitly"
                )
            self._write_owner(target, claim_id=claim_id, branch=branch, base_sha=base)
            self._store.record_worktree_created(
                claim_id,
                path=recorded,
                branch=branch,
                base_sha=base,
                evidence_digest=self._evidence_digest(target),
            )
        except WorktreeFactCommitUncertain as exc:
            # An unconfirmed fact COMMIT keeps the directory it just added:
            # the worktree is the evidence recovery needs.
            self._note_intent_failure(claim_id, "create", str(exc))
            raise
        except ControlPlaneError as exc:
            self._note_intent_failure(claim_id, "create", str(exc))
            if added_this_call and not self._creation_fact_recorded(
                claim_id, recorded, branch, base
            ):
                self._discard_created(target)
            raise
        return WorktreeHandle(
            claim_id=claim_id,
            path=recorded,
            branch=branch,
            base_sha=base,
            head_sha=base,
        )

    def _assert_valid_branch(self, branch: str) -> None:
        """Refuse branch names Git itself would reject, before any intent.

        The name must be literal before Git sees it: `git check-ref-format
        --branch` also accepts previous-branch shorthand like `@{-1}` and
        expands it, which would bypass a check that only asks Git.
        """
        if not _is_literal_branch(branch):
            raise WorktreeConflict(f"{branch!r} is not a literal branch name")
        completed = self._invoke(
            ["check-ref-format", "--branch", branch], cwd=self._checkout
        )
        if completed.returncode != 0:
            raise WorktreeConflict(
                f"git rejects {branch!r} as a branch name"
            )

    def _branch_tip(self, branch: str) -> str | None:
        """Return the branch tip, or None only when the ref is proven absent."""
        completed = self._invoke(
            ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=self._checkout,
        )
        if completed.returncode == 1:
            return None
        if completed.returncode != 0:
            raise ControlPlaneError("git show-ref failed")
        return self._run_command(
            ["rev-parse", "--verify", f"refs/heads/{branch}"], cwd=self._checkout
        )

    def _has_owner_marker(self, path: Path) -> bool:
        """Whether path carries the ownership marker this manager writes."""
        if not os.path.lexists(path):
            return False
        try:
            return self._owner_path(path).is_file()
        except ControlPlaneError:
            return False

    def _creation_fact_recorded(
        self, claim_id: str, recorded: str, branch: str, base: str
    ) -> bool:
        """Whether the durable creation fact already proves this worktree.

        Cleanup runs only when this returns False.  A facts read that fails
        also returns True: the fact may exist, so the directory and its intent
        must be kept rather than deleted on an unproven absence.
        """
        try:
            facts = self._store.worktree_facts(claim_id)
        except (ControlPlaneError, OSError, sqlite3.Error):
            return True
        return (
            facts.path == recorded
            and facts.branch == branch
            and facts.base_sha == base
            and not facts.removed
        )

    def _discard_created(self, path: Path) -> None:
        """Remove the worktree this call just created; keep its branch on disk."""
        if not os.path.lexists(path):
            return
        try:
            self._run_command(["worktree", "remove", str(path)], cwd=self._checkout)
        except ControlPlaneError:
            return

    def _note_intent_failure(self, claim_id: str, kind: str, reason: str) -> None:
        """Record why a pending intent failed without masking the real error."""
        try:
            self._store.note_worktree_intent_failure(
                claim_id, kind=kind, reason=reason
            )
        except ControlPlaneError:
            # The pending intent may already be gone (an uncertain COMMIT is
            # re-raised as-is); the original failure stays the reported one.
            pass

    # -- git invocation ------------------------------------------------

    def _invoke(
        self, arguments: Sequence[str], *, cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        # Only the nine git subcommands below may run, and each one is written
        # as a literal token after the fixed prefix. Everything the caller may
        # influence is an operand after the statically decidable subcommand, so
        # neither the program nor the protected operation can be data-driven.
        match list(arguments[:1]):
            case ["rev-parse"]:
                command = ["git", *GIT_PREFIX_ARGUMENTS, "rev-parse", *arguments[1:]]
            case ["worktree"]:
                command = ["git", *GIT_PREFIX_ARGUMENTS, "worktree", *arguments[1:]]
            case ["ls-tree"]:
                command = ["git", *GIT_PREFIX_ARGUMENTS, "ls-tree", *arguments[1:]]
            case ["cat-file"]:
                command = ["git", *GIT_PREFIX_ARGUMENTS, "cat-file", *arguments[1:]]
            case ["ls-files"]:
                command = ["git", *GIT_PREFIX_ARGUMENTS, "ls-files", *arguments[1:]]
            case ["config"]:
                command = ["git", *GIT_PREFIX_ARGUMENTS, "config", *arguments[1:]]
            case ["status"]:
                command = ["git", *GIT_PREFIX_ARGUMENTS, "status", *arguments[1:]]
            case ["show-ref"]:
                command = ["git", *GIT_PREFIX_ARGUMENTS, "show-ref", *arguments[1:]]
            case ["merge-base"]:
                command = ["git", *GIT_PREFIX_ARGUMENTS, "merge-base", *arguments[1:]]
            case ["check-ref-format"]:
                command = [
                    "git",
                    *GIT_PREFIX_ARGUMENTS,
                    "check-ref-format",
                    *arguments[1:],
                ]
            case _:
                name = arguments[0] if arguments else ""
                raise ControlPlaneError(f"unsupported git command: {name!r}")
        try:
            return subprocess.run(
                command,
                cwd=str(cwd),
                env=dict(self._environment),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ControlPlaneError(f"git invocation failed: {exc}") from exc

    def _run_command(self, arguments: Sequence[str], *, cwd: Path) -> str:
        completed = self._invoke(arguments, cwd=cwd)
        if completed.returncode != 0:
            output = (completed.stderr or completed.stdout).strip().splitlines()
            first = output[0] if output else "no output"
            raise ControlPlaneError(f"git {arguments[0]} failed: {first}")
        return completed.stdout.strip()


__all__ = [
    "GIT_ENVIRONMENT",
    "GIT_EVIDENCE_STATUS_ARGUMENTS",
    "GIT_PREFIX_ARGUMENTS",
    "GIT_STATUS_ARGUMENTS",
    "WORKTREE_STATUSES",
    "VerificationWorktree",
    "WorktreeHandle",
    "WorktreeManager",
    "WorktreeStatus",
]
