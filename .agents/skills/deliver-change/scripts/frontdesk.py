#!/usr/bin/env python3
"""Front desk command line for external dispatchers (ADR-016).

Commands (JSON on stdout, fixed exit codes, independent of any front desk):

  admit   Run the target repository's intake_readiness.py for one Issue and,
          when the contract passes, record Requirement, Envelope, Work Graph,
          Work Item and Claim. Exit 0 ADMITTED, 1 NOT_ADMITTED, 2 UNAVAILABLE,
          3 NEEDS_HUMAN. Repeating the same --frontdesk/--external-ref returns
          the existing admission without running intake again.
  status  Read-only list of the front desk admissions of the target repository.

`gate` and `settle` follow in a separate change (Requirement #5, W3b).

The control database lives outside the target checkout, under
`$GROUNDWORK_STATE_DIR` (default `~/.local/state/groundwork`), one directory
per target checkout path. Two clones of the same repository therefore get two
independent controllers that cannot see each other's claims; the pilot runs one
controller checkout per repository on one host. Writes hold the single-instance controller lock; a busy
lock is retried for --lock-wait-seconds before the command reports
UNAVAILABLE. This script never pushes, never merges and never writes to
GitHub; the only processes it starts are `git rev-parse`, `git merge-base`,
`git cat-file` and the target repository's read-only intake_readiness.py.

Trust: intake_readiness.py runs as committed at --trusted-ref (default
`origin/main`, the reviewed branch), copied out of the repository, never from
the mutable working tree or from a revision the request names. The claim's
base must be that ref or one of its ancestors, so a front desk cannot point the
admission at an unreviewed branch whose intake rules it rewrote. The trusted
ref is binding configuration fixed by the operator, never ticket input.

The command runs from a Groundwork checkout (it imports the runtime package
under that checkout's `src/`) and manages another repository through
--repo-root. A derived checkout that lacks the package reports UNAVAILABLE.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

try:
    from groundwork.control_plane import (  # noqa: E402
        ControlPlaneError,
        ControlStore,
        ControllerInstance,
        ControllerInstanceLocked,
        WorktreeManager,
        resolve_database_path,
    )
    from groundwork.frontdesk import (  # noqa: E402
        DEFAULT_LEASE_SECONDS,
        UNAVAILABLE,
        WORKSPACE_CONTROLLER,
        WORKSPACE_EXTERNAL,
        WORKSPACE_MODES,
        AdmissionRequest,
        AdmissionResult,
        ExternalRef,
        IntakeReport,
        admission_ids,
        admit,
        list_admissions,
    )
except ImportError as exc:  # a derived checkout without the runtime package
    print(
        json.dumps(
            {
                "schema_version": 1,
                "decision": "UNAVAILABLE",
                "exit_code": 2,
                "reason": (
                    "the front desk runtime package is not importable from"
                    f" {SRC}: {exc}; run this command from a Groundwork checkout"
                    " and point --repo-root at the target repository"
                ),
            },
            ensure_ascii=False,
        )
    )
    raise SystemExit(2) from exc

INTAKE_REL = ".agents/skills/deliver-change/scripts/intake_readiness.py"
STATE_ENV = "GROUNDWORK_STATE_DIR"
DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "groundwork"
DATABASE_NAME = "control.sqlite3"
INTAKE_TIMEOUT_SECONDS = 300
GIT_TIMEOUT_SECONDS = 60
LOCK_POLL_SECONDS = 0.25
EXIT_UNAVAILABLE = 2


class CommandUnavailable(Exception):
    """A required local input could not be read; reported as UNAVAILABLE."""


def state_root(value: str | None) -> Path:
    raw = value or os.environ.get(STATE_ENV) or str(DEFAULT_STATE_DIR)
    root = Path(raw).expanduser()
    if not root.is_absolute():
        raise CommandUnavailable(f"state directory must be absolute: {raw}")
    return root


def database_path(state: Path, repo_root: Path) -> Path:
    key = hashlib.sha256(str(repo_root).encode("utf-8")).hexdigest()[:16]
    return state / "frontdesk" / f"{repo_root.name}-{key}" / DATABASE_NAME


def repository_root(value: str) -> Path:
    root = Path(value).expanduser().resolve()
    if not root.is_dir():
        raise CommandUnavailable(f"target repository does not exist: {root}")
    return root


def resolve_commit(repo_root: Path, revision: str) -> str:
    argv = [
        "git",
        "-C",
        str(repo_root),
        "rev-parse",
        "--verify",
        "--quiet",
        "--end-of-options",
        f"{revision}^{{commit}}",
    ]
    try:
        completed = subprocess.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CommandUnavailable(f"git rev-parse failed: {exc}") from exc
    sha = completed.stdout.strip()
    if completed.returncode != 0 or len(sha) != 40:
        raise CommandUnavailable(f"cannot resolve base revision {revision!r} to a commit")
    return sha


def is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    argv = [
        "git",
        "--no-replace-objects",
        "-C",
        str(repo_root),
        "merge-base",
        "--is-ancestor",
        ancestor,
        descendant,
    ]
    try:
        completed = subprocess.run(
            argv, check=False, capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CommandUnavailable(f"git merge-base failed: {exc}") from exc
    if completed.returncode in (0, 1):
        return completed.returncode == 0
    raise CommandUnavailable(f"git merge-base failed: {completed.stderr.strip()[:200]}")


def read_intake_script(repo_root: Path, trusted_sha: str) -> bytes:
    """Return intake_readiness.py as committed at the trusted revision.

    A front desk agent may share or edit the checkout; the admission verdict and
    the risk it reports must come from the reviewed branch.
    """
    argv = [
        "git",
        "--no-replace-objects",
        "-C",
        str(repo_root),
        "cat-file",
        "blob",
        f"{trusted_sha}:{INTAKE_REL}",
    ]
    try:
        completed = subprocess.run(
            argv, check=False, capture_output=True, timeout=GIT_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CommandUnavailable(f"git cat-file failed: {exc}") from exc
    if completed.returncode != 0 or not completed.stdout:
        raise CommandUnavailable(f"trusted commit {trusted_sha} has no {INTAKE_REL}")
    return completed.stdout


def run_intake(
    repo_root: Path, trusted_sha: str, issue: int, gh_repo: str | None
) -> IntakeReport:
    try:
        source = read_intake_script(repo_root, trusted_sha)
    except CommandUnavailable as exc:
        return IntakeReport.unavailable(str(exc))
    with tempfile.TemporaryDirectory(prefix="frontdesk-intake-") as scratch:
        script = Path(scratch) / "intake_readiness.py"
        script.write_bytes(source)
        argv = [
            "python3",
            "-B",
            str(script),
            "--issue",
            str(issue),
            "--repo-root",
            str(repo_root),
            "--json",
        ]
        if gh_repo:
            argv += ["--repo", gh_repo]
        try:
            completed = subprocess.run(
                argv,
                check=False,
                capture_output=True,
                text=True,
                cwd=str(repo_root),
                timeout=INTAKE_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return IntakeReport.unavailable(f"intake_readiness.py did not complete: {exc}")
    return IntakeReport.parse(completed.stdout, exit_code=completed.returncode)


def acquire_lock(instance: ControllerInstance, wait_seconds: float) -> None:
    deadline = time.monotonic() + max(wait_seconds, 0.0)
    while True:
        try:
            instance.acquire()
            return
        except ControllerInstanceLocked:
            if time.monotonic() >= deadline:
                raise
            time.sleep(LOCK_POLL_SECONDS)


def emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False))


def unavailable(command: str, reason: str, **extra: object) -> int:
    payload = {
        "schema_version": 1,
        "command": command,
        "decision": UNAVAILABLE,
        "exit_code": EXIT_UNAVAILABLE,
        "reason": reason,
    }
    payload.update(extra)
    emit(payload)
    return EXIT_UNAVAILABLE


def ensure_controller_worktree(
    store: ControlStore, result: AdmissionResult, repo_root: Path, worktree_root: Path
) -> str | None:
    """Create the controller-owned worktree; return an error or None.

    A fresh claim whose worktree cannot be created is released at once, so a
    failed admission never leaves an active claim blocking the Issue. The
    ticket is then closed; the front desk requests again with a new ticket.
    """
    claim = result.claim
    if claim is None:
        return None
    if store.worktree_facts(claim.id).path is not None:
        return None
    manager = WorktreeManager(store, checkout_root=repo_root, worktree_root=worktree_root)
    try:
        manager.create(claim.id)
    except ControlPlaneError as exc:
        try:
            facts = store.worktree_facts(claim.id)
        except ControlPlaneError as facts_error:
            return (
                f"controller worktree creation failed: {exc}; its state could not be"
                f" read ({facts_error}); the claim stays active"
            )
        if facts.path is not None or facts.pending_create:
            # Git may have acted: keep the claim so a repeated admit can
            # reconcile the pending intent instead of orphaning the worktree.
            return (
                f"controller worktree creation failed: {exc}; a pending creation"
                " is recorded, so the claim stays active; repeat the same admit to"
                " resume it"
            )
        try:
            store.release_claim(
                claim.id, run_id=claim.run_id, reason="controller worktree creation failed"
            )
            released = "the claim was released; request again with a new ticket"
        except ControlPlaneError as release_error:
            released = f"the claim could not be released ({release_error})"
        return f"controller worktree creation failed: {exc}; {released}"
    return None


def command_admit(args: argparse.Namespace) -> int:
    try:
        repo_root = repository_root(args.repo_root)
        state = state_root(args.state_dir)
        ref = ExternalRef(args.frontdesk, args.external_ref)
        worktree_root: Path | None = None
        worktree_path: str | None = None
        if args.workspace == WORKSPACE_CONTROLLER:
            if not args.worktree_root:
                raise CommandUnavailable("--workspace controller needs --worktree-root")
            worktree_root = Path(args.worktree_root).expanduser().resolve()
            if not worktree_root.is_dir():
                raise CommandUnavailable(f"worktree root does not exist: {worktree_root}")
            worktree_path = str(worktree_root / admission_ids(ref, args.issue).work_item_id)
        elif args.worktree_root:
            raise CommandUnavailable("--worktree-root only applies to --workspace controller")
        trusted_sha = resolve_commit(repo_root, args.trusted_ref)
        base_sha = trusted_sha
        if args.base_sha:
            base_sha = resolve_commit(repo_root, args.base_sha)
            if base_sha != args.base_sha:
                raise CommandUnavailable("--base-sha must be a full commit SHA present locally")
            if not is_ancestor(repo_root, base_sha, trusted_sha):
                raise CommandUnavailable(
                    f"--base-sha {base_sha} is not on the trusted ref {args.trusted_ref}"
                )
        request = AdmissionRequest(
            ref=ref,
            issue_number=args.issue,
            base_sha=base_sha,
            agent_id=args.agent_id or args.frontdesk,
            workspace=args.workspace,
            worktree_path=worktree_path,
            lease_seconds=args.lease_seconds,
            requested_by=args.requested_by,
        )
        database = database_path(state, repo_root)
        # Validate before creating anything: the database must live outside
        # the checkout, so a state directory inside it is refused untouched.
        resolve_database_path(database, repo_root)
        database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        instance = ControllerInstance(database, checkout_root=repo_root)
    except (CommandUnavailable, ControlPlaneError, OSError) as exc:
        return unavailable("admit", str(exc))

    try:
        acquire_lock(instance, args.lock_wait_seconds)
    except ControllerInstanceLocked as exc:
        return unavailable("admit", f"controller lock is busy: {exc}")
    except OSError as exc:
        return unavailable("admit", f"controller lock unavailable: {exc}")
    try:
        with ControlStore(database, checkout_root=repo_root) as store:
            store.migrate()
            result = admit(
                store,
                request,
                intake=lambda: run_intake(repo_root, trusted_sha, args.issue, args.gh_repo),
            )
            payload = result.as_dict()
            if (
                worktree_root is not None
                and result.claim is not None
                and result.exit_code == 0
            ):
                error = ensure_controller_worktree(store, result, repo_root, worktree_root)
                if error is not None:
                    payload.update(
                        decision=UNAVAILABLE,
                        exit_code=EXIT_UNAVAILABLE,
                        reason=error,
                        delivery_fragment=None,
                    )
                else:
                    payload["worktree"] = worktree_path
    except (ControlPlaneError, OSError, sqlite3.Error) as exc:
        return unavailable("admit", f"control store error: {exc}")
    finally:
        instance.release()
    emit(payload)
    return int(payload["exit_code"])


def command_status(args: argparse.Namespace) -> int:
    try:
        repo_root = repository_root(args.repo_root)
        database = database_path(state_root(args.state_dir), repo_root)
    except CommandUnavailable as exc:
        return unavailable("status", str(exc))
    admissions: list[dict] = []
    if database.exists():
        try:
            with ControlStore(database, checkout_root=repo_root) as store:
                # A database the first admit has not migrated yet holds nothing.
                if store.schema_version() > 0:
                    admissions = list_admissions(store)
        except (ControlPlaneError, OSError, sqlite3.Error) as exc:
            return unavailable("status", f"control store error: {exc}")
    if args.active:
        admissions = [
            entry
            for entry in admissions
            if any(claim["state"] == "active" for claim in entry["claims"])
        ]
    emit(
        {
            "schema_version": 1,
            "command": "status",
            "repository": str(repo_root),
            "database": str(database),
            "admissions": admissions,
        }
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def common(command: argparse.ArgumentParser) -> None:
        command.add_argument("--repo-root", default=".", help="target repository checkout")
        command.add_argument(
            "--state-dir",
            help=f"control state directory (default ${STATE_ENV} or {DEFAULT_STATE_DIR})",
        )

    admit_parser = sub.add_parser("admit", help="admit one front desk ticket")
    common(admit_parser)
    admit_parser.add_argument("--issue", type=int, required=True, help="Change Issue number")
    admit_parser.add_argument("--frontdesk", required=True, help="front desk name, e.g. dsh")
    admit_parser.add_argument(
        "--external-ref", required=True, help="the front desk's ticket identifier"
    )
    admit_parser.add_argument(
        "--agent-id", help="branch prefix of the coding agent (default: --frontdesk)"
    )
    admit_parser.add_argument("--requested-by", help="GitHub login that asked for the work")
    admit_parser.add_argument(
        "--trusted-ref",
        default="origin/main",
        help="reviewed branch of the target (binding configuration; default origin/main)",
    )
    admit_parser.add_argument(
        "--base-sha",
        help="full base commit SHA on the trusted ref (default: the trusted ref's tip)",
    )
    admit_parser.add_argument("--gh-repo", help="OWNER/NAME passed to intake_readiness.py")
    admit_parser.add_argument(
        "--workspace",
        choices=WORKSPACE_MODES,
        default=WORKSPACE_EXTERNAL,
        help="who owns the working directory (default external: the front desk)",
    )
    admit_parser.add_argument(
        "--worktree-root", help="controller workspace mode: directory for claim worktrees"
    )
    admit_parser.add_argument(
        "--lease-seconds", type=int, default=DEFAULT_LEASE_SECONDS, help="claim lease"
    )
    admit_parser.add_argument(
        "--lock-wait-seconds", type=float, default=120.0, help="bounded wait for the lock"
    )
    admit_parser.set_defaults(handler=command_admit)

    status_parser = sub.add_parser("status", help="list front desk admissions (read-only)")
    common(status_parser)
    status_parser.add_argument(
        "--active", action="store_true", help="only admissions with an active claim"
    )
    status_parser.set_defaults(handler=command_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
