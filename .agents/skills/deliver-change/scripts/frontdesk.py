#!/usr/bin/env python3
"""Front desk command line for external dispatchers (ADR-016).

Commands (JSON on stdout, fixed exit codes, independent of any front desk):

  admit   Run the target repository's intake_readiness.py for one Issue and,
          when the contract passes, record Requirement, Envelope, Work Graph,
          Work Item and Claim. Exit 0 ADMITTED, 1 NOT_ADMITTED, 2 UNAVAILABLE,
          3 NEEDS_HUMAN. Repeating the same --frontdesk/--external-ref returns
          the existing admission without running intake again.
  gate    Independently verify one front desk pull request on its fixed head
          SHA and post one idempotent PR comment with the conclusion, the
          receipt digest and the required Review tier. Exit 0 PASSED,
          1 FAILED, 2 UNAVAILABLE, 3 NEEDS_HUMAN, 4 REFUSED.
  settle  Retire an admission after its pull request was merged or closed:
          release the claim and remove gate verification worktrees.
          Exit 0 SETTLED, 2 UNAVAILABLE, 3 NEEDS_HUMAN, 4 REFUSED.
  status  Read-only list of the front desk admissions of the target repository.

Three more commands serve a front desk that manages several projects and
dispatches a goal as several Issues (ADR-017). None of them reads or writes a
Claim, and they change nothing about the four commands above:

  projects  list/show/add/remove the front desk's project registry, a JSON file
            in the state directory (never in a repository). It only records
            where each project's clones are and how many tickets may be in
            flight; it grants no authority.
  board     Read-only, across every registered project: the active admissions
            and the free parallel slots. A project whose controller clone is
            missing or whose database cannot be read reports its own error and
            does not stop the others. Exit 0, or 2 when any project errored.
  plan      Offline: order a goal's Issues into waves that may be dispatched in
            parallel (dependencies, overlapping paths, the front desk's risk
            ceiling and the verification surface). Exit 0 PLANNED, 3
            NEEDS_HUMAN (some Issue cannot be dispatched by a front desk), 2 for
            an input that is not a plan.

The control database lives outside the target checkout, under
`$GROUNDWORK_STATE_DIR` (default `~/.local/state/groundwork`), one directory
per target checkout path. Two clones of the same repository therefore get two
independent controllers that cannot see each other's claims; the pilot runs one
controller checkout per repository on one host. Writes hold the single-instance controller lock; a busy
lock is retried for --lock-wait-seconds before the command reports
UNAVAILABLE. This script never pushes and never merges. Its only GitHub write
is the gate comment on the pull request (`gh api` POST to the issue comments
endpoint, through the idempotent write-back executor). The processes it starts
are read-only `git` queries, `git fetch` of the pull request head into
`refs/groundwork/pr/<N>`, `git worktree` through the control plane's
worktree manager, `gh pr view`, `gh api` for the comment, the trusted
intake_readiness.py and the target's verify_repo.py inside a detached
verification worktree.

Gate (ADR-016 rule 4, owner scope 2026-12-05): the pull request must come
from the same repository, name the claim's branch, have been opened after the
claim was taken, be an open Draft whose body says `Refs #<issue>` and closes
nothing; only then is the lease extended. The head is fetched by number into
`refs/groundwork/pr/<N>` and must equal the head gh reported; git runs with
hooks, the filesystem monitor and auto maintenance off, and a controller
checkout whose local config could run commands is refused. When the head's
verification surface (ADR-016's fixed list plus every program the trusted
ref's manifest runs) differs from the pull request's merge base or from the
trusted ref, the conclusion is NEEDS_HUMAN and nothing runs. Otherwise the
target's verify_repo.py runs at the frozen envelope risk in a detached
worktree under `$GROUNDWORK_STATE_DIR/frontdesk-worktrees/`, with no token
environment and a throwaway HOME and TMPDIR. The receipt must be new, valid
under this checkout's own receipt validator, bound to the head and risk, run
exactly the checks the trusted manifest selects, and agree with the exit
code; then this run's own verification fact is recorded. Gate always
verifies afresh and never adopts a fact it did not record itself. Before
recording it re-reads the pull request and the claim, and refuses when either
closed meanwhile. Gate stops there: the Acceptance Packet and
READY_FOR_ACCEPTANCE need the Review evidence and follow the Review. The
comment is keyed by (pull request, head, conclusion), written at most once,
and only a comment by the account gh is signed in as counts as already
written. Its body carries the receipt digest of the run that first wrote it;
a later run on the same head records its own fact but does not comment
again. The front desk must use a different GitHub account from the one gh is
signed in as here: anyone posting as that account could pre-empt the comment.
`gh api user` must work for that account (a GitHub App installation token
cannot answer it, so the comment stays unknown). --gh-repo is binding
configuration like --trusted-ref: the pull request's URL must name it, so a
rewritten remote cannot point gh and fetch at another repository. The
controller lock is held only for the store phases, never during
verification.

Not a sandbox: the code under verification runs as the operator's OS user and
can read or write what that user can, including this control state. ADR-016
accepts that gate is not a trusted runner; run gate under an account that
holds nothing else of value, keep the pilot to R0/R1 work from your own front
desk, and treat a gate conclusion as the input to Review, never as approval.

Each gate and settle conclusion appends one deduplicated line to
`northstar.jsonl` beside the control database: the charter's record of human
interventions per merged change.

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
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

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
        WritebackExecutor,
        WritebackFailed,
        WritebackNeedsReconciliation,
        WritebackOutcomeUnknown,
        operation_key,
        resolve_database_path,
    )
    from groundwork.frontdesk import gate as fdgate  # noqa: E402
    from groundwork.frontdesk import (  # noqa: E402
        DEFAULT_LEASE_SECONDS,
        MAX_LEASE_SECONDS,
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
        manifest_command_paths,
        verification_surface_changes,
    )
    from groundwork.frontdesk import projects as fdprojects  # noqa: E402
    from groundwork.frontdesk import schedule as fdschedule  # noqa: E402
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
VERIFY_REL = ".agents/skills/deliver-change/scripts/verify_repo.py"
MANIFEST_REL = ".agents/verification/manifest.json"
RECEIPT_VALIDATOR = Path(__file__).resolve().parent / "verify_repo.py"
PR_FIELDS = "number,url,state,isDraft,headRefName,headRefOid,body,createdAt,isCrossRepository"
NORTHSTAR_NAME = "northstar.jsonl"
GH_TIMEOUT_SECONDS = 120
VERIFY_TIMEOUT_SECONDS = 3600
VERIFY_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR")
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
        if args.refresh:
            refresh_controller(repo_root, checked_remote(args.remote))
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
            branch_leaf=args.branch_leaf,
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


def read_admissions(
    state: Path, repo_root: Path, *, active_only: bool
) -> tuple[Path, list[dict]]:
    """Read-only admissions of one target; raises CommandUnavailable on a store error."""
    database = database_path(state, repo_root)
    admissions: list[dict] = []
    if database.exists():
        try:
            with ControlStore(database, checkout_root=repo_root) as store:
                # A database the first admit has not migrated yet holds nothing.
                if store.schema_version() > 0:
                    admissions = list_admissions(store)
        except (ControlPlaneError, OSError, sqlite3.Error) as exc:
            raise CommandUnavailable(f"control store error: {exc}") from exc
    if active_only:
        admissions = [
            entry
            for entry in admissions
            if any(claim["state"] == "active" for claim in entry["claims"])
        ]
    return database, admissions


def command_status(args: argparse.Namespace) -> int:
    try:
        repo_root = repository_root(args.repo_root)
        state = state_root(args.state_dir)
        database, admissions = read_admissions(state, repo_root, active_only=args.active)
    except CommandUnavailable as exc:
        return unavailable("status", str(exc))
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


# -- projects, board and plan (ADR-017) -------------------------------------------


def registry_path(state: Path) -> Path:
    return state / fdprojects.REGISTRY_FILE


def load_registry(state: Path) -> tuple:
    path = registry_path(state)
    try:
        text = path.read_text(encoding="utf-8") if path.exists() else ""
    except OSError as exc:
        raise CommandUnavailable(f"cannot read the project registry {path}: {exc}") from exc
    try:
        return fdprojects.parse_registry(text)
    except fdprojects.ProjectInputError as exc:
        raise CommandUnavailable(f"the project registry {path} is invalid: {exc}") from exc


def save_registry(state: Path, projects: tuple) -> None:
    """Replace the registry atomically; a failure leaves the old file untouched."""
    path = registry_path(state)
    text = fdprojects.render_registry(projects)
    descriptor = None
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=".projects-", suffix=".tmp", dir=str(path.parent))
        temporary = Path(name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = None
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    except OSError as exc:
        raise CommandUnavailable(f"cannot write the project registry {path}: {exc}") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def command_projects(args: argparse.Namespace) -> int:
    try:
        state = state_root(args.state_dir)
        projects = load_registry(state)
        action = args.action
        selected = None
        if action == "show":
            selected = fdprojects.find_project(projects, args.name)
        elif action == "add":
            project = fdprojects.make_project(
                args.name,
                args.gh_repo,
                args.work_clone,
                controller_clone=args.controller_clone,
                tickets_dir=args.tickets_dir,
                trusted_ref=args.trusted_ref,
                max_parallel=args.max_parallel,
            )
            projects = fdprojects.add_project(projects, project, replace=args.replace)
            save_registry(state, projects)
            selected = project
        elif action == "remove":
            projects = fdprojects.remove_project(projects, args.name)
            save_registry(state, projects)
    except fdprojects.ProjectInputError as exc:
        return unavailable("projects", str(exc))
    except CommandUnavailable as exc:
        return unavailable("projects", str(exc))
    payload: dict = {
        "schema_version": 1,
        "command": "projects",
        "action": args.action,
        "registry": str(registry_path(state)),
    }
    if selected is not None:
        payload["project"] = selected.as_dict()
    if args.action in ("list", "add", "remove"):
        payload["projects"] = [project.as_dict() for project in projects]
    emit(payload)
    return 0


def command_board(args: argparse.Namespace) -> int:
    try:
        state = state_root(args.state_dir)
        projects = load_registry(state)
        if args.project:
            projects = (fdprojects.find_project(projects, args.project),)
    except (CommandUnavailable, fdprojects.ProjectInputError) as exc:
        return unavailable("board", str(exc))
    entries: list[dict] = []
    failed = False
    for project in projects:
        entry: dict = {
            "name": project.name,
            "gh_repo": project.gh_repo,
            "controller_clone": project.controller_clone,
            "max_parallel": project.max_parallel,
        }
        controller = Path(project.controller_clone)
        if not controller.is_dir():
            # Nothing is admitted until the front desk clones the controller.
            entry.update(
                controller_present=False,
                active=0,
                free_slots=project.max_parallel,
                admissions=[],
            )
        else:
            try:
                _database, admissions = read_admissions(
                    state, controller.resolve(), active_only=True
                )
            except CommandUnavailable as exc:
                failed = True
                entry.update(controller_present=True, error=str(exc), admissions=[])
            else:
                entry.update(
                    controller_present=True,
                    active=len(admissions),
                    free_slots=max(0, project.max_parallel - len(admissions)),
                    admissions=admissions,
                )
        entries.append(entry)
    emit(
        {
            "schema_version": 1,
            "command": "board",
            "projects": entries,
        }
    )
    return EXIT_UNAVAILABLE if failed else 0


def command_plan(args: argparse.Namespace) -> int:
    try:
        text = sys.stdin.read() if args.items == "-" else Path(args.items).read_text("utf-8")
        raw = json.loads(text)
        units = fdschedule.parse_units(raw)
        max_parallel = args.max_parallel
        if max_parallel is None:
            max_parallel = 1
            if args.project:
                max_parallel = fdprojects.find_project(
                    load_registry(state_root(args.state_dir)), args.project
                ).max_parallel
        plan = fdschedule.plan_waves(units, max_parallel=max_parallel)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return unavailable("plan", f"cannot read the items: {exc}")
    except (
        fdschedule.ScheduleInputError,
        fdprojects.ProjectInputError,
        CommandUnavailable,
    ) as exc:
        return unavailable("plan", str(exc))
    emit(plan.as_dict())
    return plan.exit_code


# -- gate and settle -------------------------------------------------------------


class GhError(Exception):
    """A gh invocation failed; its effect on GitHub is unknown to the caller."""


_REMOTE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_REPO_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(\[bot\])?")
# The only repository-local (and per-worktree) configuration a controller
# checkout may carry: what `git clone` writes. Anything else - a command-running
# key, an include, worktree config, a redirect - is refused rather than judged,
# because a list of dangerous keys is never complete.
_ALLOWED_LOCAL_CONFIG = re.compile(
    r"core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase"
    r"|precomposeunicode|symlinks)"
    r"|extensions\.objectformat"
    r"|remote\.[^.\s]+\.(url|fetch)"
    r"|branch\..+\.(remote|merge)",
    re.IGNORECASE,
)
_VERIFIER: Any = None


def git_output(
    repo_root: Path, args: list[str], *, label: str, timeout: float = GIT_TIMEOUT_SECONDS
) -> bytes:
    """Run git with hooks, the filesystem monitor and auto maintenance off."""
    argv = [
        "git",
        "--no-replace-objects",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "gc.auto=0",
        "-c",
        "maintenance.auto=false",
        "-C",
        str(repo_root),
        *args,
    ]
    environment = dict(os.environ)
    environment.update({"GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"})
    try:
        completed = subprocess.run(
            argv, check=False, capture_output=True, timeout=timeout, env=environment
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CommandUnavailable(f"git {label} failed: {exc}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()[:300]
        raise CommandUnavailable(f"git {label} failed: {detail}")
    return completed.stdout


def refuse_risky_local_config(repo_root: Path) -> None:
    """Refuse a controller checkout carrying anything beyond clone defaults.

    Checked: every local and worktree configuration entry against an
    allowlist, active hooks, and object alternates (which let
    core.alternateRefsCommand run during a fetch).
    """
    raw = git_output(
        repo_root, ["config", "--show-scope", "--null", "--list"], label="config"
    )
    fields = raw.decode("utf-8", "replace").split("\0")
    unexpected: set[str] = set()
    for scope, entry in zip(fields[0::2], fields[1::2]):
        if scope not in ("local", "worktree"):
            continue
        key = entry.split("\n", 1)[0].strip()
        if key and _ALLOWED_LOCAL_CONFIG.fullmatch(key) is None:
            unexpected.add(f"{scope}:{key}")
    if unexpected:
        raise CommandUnavailable(
            "the controller checkout carries git config beyond clone defaults:"
            f" {', '.join(sorted(unexpected))}; use a clean clone for the controller"
        )
    common = Path(
        git_output(repo_root, ["rev-parse", "--git-common-dir"], label="rev-parse")
        .decode("utf-8", "replace")
        .strip()
    )
    if not common.is_absolute():
        common = repo_root / common
    if (common / "objects" / "info" / "alternates").exists():
        raise CommandUnavailable("the controller checkout uses object alternates; refused")
    hooks = common / "hooks"
    if hooks.is_dir() and any(
        entry.is_file() and not entry.name.endswith(".sample") for entry in hooks.iterdir()
    ):
        raise CommandUnavailable(
            f"the controller checkout has active hooks in {hooks}; remove them"
        )


def gh_output(args: list[str], *, cwd: Path, input_text: str | None = None) -> str:
    argv = ["gh", *args]
    try:
        completed = subprocess.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            input=input_text,
            cwd=str(cwd),
            timeout=GH_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GhError(f"gh {args[0] if args else ''} did not complete: {exc}") from exc
    if completed.returncode != 0:
        raise GhError(
            f"gh {args[0] if args else ''} failed: {completed.stderr.strip()[:300]}"
        )
    return completed.stdout


def checked_remote(value: str) -> str:
    if _REMOTE_NAME.fullmatch(value) is None:
        raise CommandUnavailable(f"--remote must be a plain remote name, not {value!r}")
    return value


def checked_lease(value: int) -> int:
    if not 1 <= value <= MAX_LEASE_SECONDS:
        raise CommandUnavailable(f"--lease-seconds must be within 1..{MAX_LEASE_SECONDS}")
    return value


def read_pull_request(
    repo_root: Path, number: int, gh_repo: str | None
) -> "fdgate.PullRequestFacts":
    args = ["pr", "view", str(number), "--json", PR_FIELDS]
    if gh_repo:
        args += ["--repo", gh_repo]
    try:
        data = json.loads(gh_output(args, cwd=repo_root))
        pr = fdgate.PullRequestFacts.from_gh(data)
    except (GhError, ValueError, ControlPlaneError) as exc:
        raise CommandUnavailable(f"cannot read pull request #{number}: {exc}") from exc
    if pr.number != number:
        raise CommandUnavailable(f"gh returned pull request #{pr.number}, not #{number}")
    if gh_repo is not None:
        slug, _host = url_slug(pr.url, number)
        if slug.casefold() != gh_repo.casefold():
            raise CommandUnavailable(
                f"pull request #{number} belongs to {slug}, not the bound {gh_repo}"
            )
    return pr


def refresh_controller(repo_root: Path, remote: str) -> None:
    """Fetch the controller's remote so the trusted ref is current before admitting."""
    refuse_risky_local_config(repo_root)
    git_output(
        repo_root,
        [
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            remote,
        ],
        label="fetch",
        timeout=GH_TIMEOUT_SECONDS,
    )


def fetch_pull_head(repo_root: Path, remote: str, number: int, expected: str) -> None:
    """Fetch the head by pull request number and pin it to the reported SHA."""
    local_ref = f"refs/groundwork/pr/{number}"
    git_output(
        repo_root,
        [
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            remote,
            f"+refs/pull/{number}/head:{local_ref}",
        ],
        label="fetch",
        timeout=GH_TIMEOUT_SECONDS,
    )
    fetched = resolve_commit(repo_root, local_ref)
    if fetched != expected:
        raise CommandUnavailable(
            f"pull request #{number} head moved: gh reported {expected}, the remote"
            f" has {fetched}; run gate again"
        )


def diff_names(repo_root: Path, left: str, right: str) -> list[str]:
    raw = git_output(
        repo_root,
        [
            "diff",
            "-z",
            "--name-only",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            left,
            right,
            "--",
        ],
        label="diff",
    )
    return [path for path in raw.decode("utf-8", "surrogateescape").split("\0") if path]


def changed_paths(repo_root: Path, trusted_sha: str, head_sha: str) -> list[str]:
    """The pull request's own changes plus every difference from the trusted ref.

    The second set matters for the surface: head must carry exactly the
    trusted ref's checks, not the older copies of its merge base, which may
    lack a check main added or still run a program main has since dropped.
    """
    base = git_output(
        repo_root, ["merge-base", trusted_sha, head_sha], label="merge-base"
    ).decode("ascii", "replace").strip()
    return sorted(
        set(diff_names(repo_root, base, head_sha)) | set(diff_names(repo_root, trusted_sha, head_sha))
    )


def trusted_manifest(repo_root: Path, trusted_sha: str) -> dict:
    raw = git_output(
        repo_root, ["cat-file", "blob", f"{trusted_sha}:{MANIFEST_REL}"], label="cat-file"
    )
    try:
        manifest = json.loads(raw)
        manifest_command_paths(manifest)
    except ValueError as exc:
        raise CommandUnavailable(
            f"the trusted verification manifest cannot be read: {exc}"
        ) from exc
    return manifest


def receipt_validator() -> Any:
    """This checkout's own verify_repo.py: the receipt schema gate trusts."""
    global _VERIFIER
    if _VERIFIER is None:
        name = "verify_repo_for_frontdesk"
        spec = importlib.util.spec_from_file_location(name, RECEIPT_VALIDATOR)
        if spec is None or spec.loader is None:
            raise CommandUnavailable("cannot load the receipt validator")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(name, None)
            raise
        _VERIFIER = module
    return _VERIFIER


def parse_receipt(
    path: Path, *, head_sha: str, risk: str, check_ids: tuple[str, ...]
) -> tuple[str, str]:
    """Return (outcome, receipt digest) of a receipt bound to head, risk and checks."""
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CommandUnavailable(f"the verification receipt cannot be read: {exc}") from exc
    if not isinstance(receipt, dict):
        raise CommandUnavailable("the verification receipt is not a JSON object")
    verifier = receipt_validator()
    try:
        verifier.validate_receipt_structure(receipt)
    except (verifier.VerificationError, TypeError, KeyError, AttributeError) as exc:
        raise CommandUnavailable(f"the verification receipt is invalid: {exc}") from exc
    target = receipt["target"]
    if target.get("commit") != head_sha or target.get("head_commit") != head_sha:
        raise CommandUnavailable("the verification receipt is not bound to the pull request head")
    if receipt["risk"] != risk:
        raise CommandUnavailable(
            f"the verification receipt ran at {receipt['risk']}, not the admitted {risk}"
        )
    ran = tuple(sorted(str(check.get("id")) for check in receipt["checks"]))
    if ran != check_ids:
        raise CommandUnavailable(
            f"the receipt ran checks {list(ran)}, the trusted manifest selects {list(check_ids)}"
        )
    status = receipt["overall_status"]
    if status == "passed" and receipt["final_gate_eligible"] is True:
        outcome = "passed"
    elif status == "failed":
        outcome = "failed"
    else:
        raise CommandUnavailable(
            f"verification could not judge the head ({status}): {receipt.get('gate_error')}"
        )
    return outcome, str(receipt["receipt_digest"]["value"])


def verification_environment(home: Path, scratch: Path) -> dict[str, str]:
    """A minimal environment: no tokens, a throwaway HOME and TMPDIR.

    This removes credentials carried in the environment and the default
    configuration lookups under HOME. It is not a sandbox: the code under
    verification still runs as this OS user (see the module docstring).
    """
    environment = {
        key: os.environ[key] for key in VERIFY_ENV_KEYS if os.environ.get(key)
    }
    environment.update(
        {
            "HOME": str(home),
            "TMPDIR": str(scratch),
            "PYTHONDONTWRITEBYTECODE": "1",
            "NO_COLOR": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
    )
    return environment


VERIFY_EXIT = {"passed": 0, "failed": 1}


def run_verification(
    worktree: Path,
    *,
    risk: str,
    head_sha: str,
    output: Path,
    check_ids: tuple[str, ...],
) -> tuple[str, str]:
    """Run the target's verify_repo.py in the detached worktree."""
    if output.exists():
        raise CommandUnavailable(f"receipt path {output} already exists")
    argv = [
        "python3",
        "-B",
        str(worktree / VERIFY_REL),
        "--risk",
        risk,
        "--target",
        head_sha,
        "--output",
        str(output),
    ]
    with tempfile.TemporaryDirectory(prefix="frontdesk-verify-") as scratch:
        home = Path(scratch) / "home"
        temporary = Path(scratch) / "tmp"
        home.mkdir()
        temporary.mkdir()
        try:
            completed = subprocess.run(
                argv,
                check=False,
                capture_output=True,
                text=True,
                cwd=str(worktree),
                env=verification_environment(home, temporary),
                timeout=VERIFY_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CommandUnavailable(f"verify_repo.py did not complete: {exc}") from exc
    if completed.returncode not in VERIFY_EXIT.values():
        raise CommandUnavailable(
            f"verify_repo.py exited {completed.returncode}:"
            f" {completed.stderr.strip()[-300:]}"
        )
    if not output.is_file():
        raise CommandUnavailable(f"verify_repo.py wrote no receipt (exit {completed.returncode})")
    outcome, digest = parse_receipt(output, head_sha=head_sha, risk=risk, check_ids=check_ids)
    if VERIFY_EXIT[outcome] != completed.returncode:
        raise CommandUnavailable(
            f"the receipt says {outcome} but verify_repo.py exited {completed.returncode}"
        )
    return outcome, digest


def verification_root(database: Path) -> Path:
    """Gate worktrees live beside, not inside, the control state of one checkout."""
    root = database.parents[2] / "frontdesk-worktrees" / database.parent.name
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    return root


def verify_head(
    database: Path,
    repo_root: Path,
    admission: "fdgate.Admission",
    *,
    risk: str,
    head_sha: str,
    check_ids: tuple[str, ...],
) -> tuple[str, str, list[str]]:
    """Verify in a fresh detached worktree; return (outcome, digest, notes)."""
    worktree_root = verification_root(database)
    receipts = database.parent / "receipts"
    receipts.mkdir(mode=0o700, exist_ok=True)
    output = receipts / f"{admission.claim.id}-{head_sha}-{time.time_ns()}.json"
    claim_id = admission.claim.id
    notes: list[str] = []
    with ControlStore(database, checkout_root=repo_root) as store:
        manager = WorktreeManager(store, checkout_root=repo_root, worktree_root=worktree_root)
        attempt = manager.create_verification(claim_id, head_sha)
    try:
        outcome, digest = run_verification(
            Path(attempt.path),
            risk=risk,
            head_sha=head_sha,
            output=output,
            check_ids=check_ids,
        )
    finally:
        try:
            with ControlStore(database, checkout_root=repo_root) as store:
                manager = WorktreeManager(
                    store, checkout_root=repo_root, worktree_root=worktree_root
                )
                manager.remove_verification(claim_id, head_sha, attempt.attempt)
        except (ControlPlaneError, OSError, sqlite3.Error) as exc:
            notes.append(f"verification worktree {attempt.path} kept: {exc}")
    notes.append(f"receipt: {output}")
    return outcome, digest, notes


def comment_tag(marker: str) -> str:
    return f"<!-- groundwork-op:{marker} -->"


class GhCommentAdapter:
    """Write-back adapter for one pull request comment through `gh api`.

    lookup() pages through every comment of the pull request and answers None
    only after a complete, successful listing; any gh failure raises, so the
    executor records the outcome as unknown instead of creating again. Only a
    comment written by the account gh is signed in as counts: anyone can paste
    the marker, so a marker in someone else's comment proves nothing.
    """

    def __init__(
        self, slug: str, number: int, *, host: str | None, cwd: Path, body: str
    ) -> None:
        self._slug = slug
        self._number = number
        self._host = host
        self._cwd = cwd
        self._body = body
        self._login: str | None = None

    def _api(self, extra: list[str]) -> list[str]:
        args = ["api"]
        if self._host:
            args += ["--hostname", self._host]
        return args + extra

    def _endpoint(self) -> str:
        return f"repos/{self._slug}/issues/{self._number}/comments"

    def login(self) -> str:
        if self._login is None:
            login = gh_output(self._api(["user", "--jq", ".login"]), cwd=self._cwd).strip()
            if _LOGIN.fullmatch(login) is None:
                raise GhError(f"gh reported an unexpected login {login!r}")
            self._login = login
        return self._login

    def lookup(self, marker: str) -> Mapping[str, Any] | None:
        tag = comment_tag(marker)
        login = self.login()
        text = gh_output(
            self._api(
                [
                    "--paginate",
                    self._endpoint(),
                    "--jq",
                    ".[] | {id: .id, url: .html_url, body: .body, author: .user.login}",
                ]
            ),
            cwd=self._cwd,
        )
        for line in text.splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if item.get("author") == login and tag in str(item.get("body") or ""):
                return {"id": item.get("id"), "url": item.get("url")}
        return None

    def create(self, marker: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        body = self._body + "\n" + comment_tag(marker) + "\n"
        text = gh_output(
            self._api(["--method", "POST", self._endpoint(), "--input", "-"]),
            cwd=self._cwd,
            input_text=json.dumps({"body": body}, ensure_ascii=False),
        )
        item = json.loads(text)
        return {"id": item.get("id"), "url": item.get("html_url")}


def url_slug(url: str, number: int) -> tuple[str, str | None]:
    parsed = urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 4 or parts[2] != "pull" or parts[3] != str(number):
        raise CommandUnavailable(f"cannot derive OWNER/NAME from {url!r}")
    slug = f"{parts[0]}/{parts[1]}"
    if _REPO_SLUG.fullmatch(slug) is None:
        raise CommandUnavailable(f"cannot derive OWNER/NAME from {url!r}")
    return slug, parsed.hostname or None


def checked_gh_repo(value: str) -> str:
    if _REPO_SLUG.fullmatch(value) is None:
        raise CommandUnavailable(f"--gh-repo must be OWNER/NAME, not {value!r}")
    return value


def comment_target(
    pr: "fdgate.PullRequestFacts", gh_repo: str
) -> tuple[str, str | None]:
    slug, host = url_slug(pr.url, pr.number)
    if slug.casefold() != gh_repo.casefold():
        raise CommandUnavailable(f"pull request belongs to {slug}, not the bound {gh_repo}")
    return gh_repo, host


COMMENT_ATTEMPTS = 5


def post_gate_comment(
    store: ControlStore,
    result: "fdgate.GateResult",
    *,
    repo_root: Path,
    gh_repo: str | None,
) -> dict[str, Any]:
    """Write the gate comment at most once per (pull request, head, conclusion).

    An unknown earlier outcome is reconciled first; only an attempt that
    GitHub proved absent (settled as failed) moves on to the next
    attempt-scoped key, so a lost response never produces a second comment.
    """
    assert result.pr is not None
    payload = fdgate.comment_payload(result)
    report: dict[str, Any] = {}
    try:
        slug, host = comment_target(result.pr, gh_repo)
    except CommandUnavailable as exc:
        report.update(status="not_written", error=str(exc))
        return report
    adapter = GhCommentAdapter(
        slug,
        result.pr.number,
        host=host,
        cwd=repo_root,
        body=fdgate.render_gate_comment(result),
    )
    executor = WritebackExecutor(store)
    for attempt in range(1, COMMENT_ATTEMPTS + 1):
        scope = f"frontdesk-gate:pr:{result.pr.number}:attempt:{attempt}"
        key = operation_key(scope, fdgate.OPERATION_KIND, payload)
        report["operation_key"] = key
        try:
            try:
                written = executor.run(
                    key, kind=fdgate.OPERATION_KIND, payload=payload, adapter=adapter
                )
            except WritebackNeedsReconciliation:
                written = executor.resolve(
                    key, kind=fdgate.OPERATION_KIND, payload=payload, adapter=adapter
                )
        except WritebackFailed:
            continue  # proven absent: this attempt wrote nothing
        except WritebackOutcomeUnknown as exc:
            report.update(status="unknown", error=str(exc))
            return report
        except ControlPlaneError as exc:
            report.update(status="error", error=str(exc))
            return report
        report.update(
            status=written.status,
            deduplicated=written.deduplicated,
            url=(written.result or {}).get("url") if written.result else None,
        )
        return report
    report.update(status="error", error=f"{COMMENT_ATTEMPTS} comment attempts were proven absent")
    return report


def append_northstar(path: Path, record: Mapping[str, Any]) -> bool:
    """Append one line unless the same (command, pr, head, decision) is recorded."""
    identity = (record["command"], record["pr"], record["head_sha"], record["decision"])
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                seen = json.loads(line)
            except ValueError:
                continue
            if isinstance(seen, dict) and (
                seen.get("command"),
                seen.get("pr"),
                seen.get("head_sha"),
                seen.get("decision"),
            ) == identity:
                return False
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(record), ensure_ascii=False, sort_keys=True) + "\n")
    return True


def note_northstar(
    database: Path,
    command: str,
    decision: str,
    *,
    admission: "fdgate.Admission | None",
    pr: "fdgate.PullRequestFacts | None",
    required_review: str | None = None,
) -> dict[str, Any]:
    record = fdgate.northstar_record(
        command,
        decision,
        admission=admission,
        pr=pr,
        human_action=fdgate.human_action_for(command, decision, required_review),
    )
    path = database.parent / NORTHSTAR_NAME
    try:
        appended = append_northstar(path, record)
    except OSError as exc:
        return {"path": str(path), "appended": False, "error": str(exc)}
    return {"path": str(path), "appended": appended}


def finish_gate(
    result: "fdgate.GateResult",
    *,
    database: Path | None,
    store: ControlStore | None,
    repo_root: Path,
    gh_repo: str | None,
    write_comment: bool,
    notes: list[str],
) -> int:
    payload = result.as_dict()
    if notes:
        payload["notes"] = notes
    if (
        write_comment
        and store is not None
        and result.admission is not None
        and result.decision in (fdgate.PASSED, fdgate.FAILED, fdgate.NEEDS_HUMAN)
    ):
        payload["comment"] = post_gate_comment(
            store, result, repo_root=repo_root, gh_repo=gh_repo
        )
    if database is not None and database.parent.is_dir():
        payload["northstar"] = note_northstar(
            database,
            "gate",
            result.decision,
            admission=result.admission,
            pr=result.pr,
            required_review=result.required_review,
        )
    emit(payload)
    return result.exit_code


def locked_store(
    database: Path, repo_root: Path, wait_seconds: float
) -> "ControllerInstance":
    instance = ControllerInstance(database, checkout_root=repo_root)
    acquire_lock(instance, wait_seconds)
    return instance


def command_gate(args: argparse.Namespace) -> int:
    try:
        repo_root = repository_root(args.repo_root)
        database = database_path(state_root(args.state_dir), repo_root)
        resolve_database_path(database, repo_root)
        remote = checked_remote(args.remote)
        checked_gh_repo(args.gh_repo)
        lease_seconds = checked_lease(args.lease_seconds)
        refuse_risky_local_config(repo_root)
        trusted_sha = resolve_commit(repo_root, args.trusted_ref)
        pr = read_pull_request(repo_root, args.pr, args.gh_repo)
    except (CommandUnavailable, ControlPlaneError, OSError) as exc:
        return unavailable("gate", str(exc))
    common = {
        "database": database,
        "repo_root": repo_root,
        "gh_repo": args.gh_repo,
        "write_comment": not args.no_comment,
    }
    if not database.is_file():
        result = fdgate.GateResult(
            fdgate.REFUSED, ("no front desk admission is recorded for this repository",), pr=pr
        )
        return finish_gate(result, store=None, notes=[], **{**common, "database": None})

    # Phase A (locked): match the admission, precheck, then extend its lease.
    try:
        instance = locked_store(database, repo_root, args.lock_wait_seconds)
    except (ControllerInstanceLocked, OSError) as exc:
        return unavailable("gate", f"controller lock unavailable: {exc}")
    try:
        with ControlStore(database, checkout_root=repo_root) as store:
            admission = None
            if store.schema_version() > 0:
                admission = fdgate.find_admission(store, pr.head_ref)
            check = fdgate.precheck(pr, admission)
            risk = fdgate.admission_risk(store, admission) if admission else None
            if check.decision is not None:
                result = fdgate.GateResult(
                    check.decision, check.reasons, pr=pr, admission=admission, risk=risk
                )
                return finish_gate(result, store=store, notes=[], **common)
            assert admission is not None
            if risk is None:
                return unavailable("gate", "the admission records no risk ceiling", pr=pr.number)
            store.heartbeat(admission.claim.id, lease_seconds=lease_seconds)
            admission = fdgate.find_admission(store, pr.head_ref)
    except (ControlPlaneError, OSError, sqlite3.Error) as exc:
        return unavailable("gate", f"control store error: {exc}", pr=pr.number)
    finally:
        instance.release()
    assert admission is not None

    # Phase B (unlocked): fetch the fixed head, classify, verify.
    notes: list[str] = []
    surface: tuple[str, ...] = ()
    outcome: str | None = None
    digest: str | None = None
    escalation: tuple[str, ...] = ()
    try:
        fetch_pull_head(repo_root, remote, pr.number, pr.head_sha)
        if not is_ancestor(repo_root, admission.claim.base_sha, pr.head_sha):
            escalation = (
                f"head {pr.head_sha} does not descend from the admitted base"
                f" {admission.claim.base_sha}",
            )
        else:
            manifest = trusted_manifest(repo_root, trusted_sha)
            surface = verification_surface_changes(
                changed_paths(repo_root, trusted_sha, pr.head_sha),
                extra=manifest_command_paths(manifest),
            )
            if surface:
                escalation = (
                    "the verification surface at the head differs from the trusted"
                    f" ref {args.trusted_ref}; its own checks cannot judge it (if only"
                    " the trusted ref moved, rebase the branch onto it)",
                )
            else:
                outcome, digest, notes = verify_head(
                    database,
                    repo_root,
                    admission,
                    risk=risk,
                    head_sha=pr.head_sha,
                    check_ids=fdgate.manifest_check_ids(manifest, risk),
                )
    except (CommandUnavailable, ControlPlaneError, OSError, sqlite3.Error) as exc:
        result = fdgate.GateResult(
            fdgate.UNAVAILABLE, (str(exc),), pr=pr, admission=admission, risk=risk
        )
        return finish_gate(result, store=None, notes=notes, **common)

    # Phase C (locked): re-check the admission and the pull request, then
    # record this run's own fact, comment and write the north star.
    try:
        current_pr = read_pull_request(repo_root, args.pr, args.gh_repo)
    except CommandUnavailable as exc:
        return unavailable("gate", str(exc), pr=pr.number)
    try:
        instance = locked_store(database, repo_root, args.lock_wait_seconds)
    except (ControllerInstanceLocked, OSError) as exc:
        return unavailable("gate", f"controller lock unavailable: {exc}", pr=pr.number)
    try:
        with ControlStore(database, checkout_root=repo_root) as store:
            current = fdgate.find_admission(store, pr.head_ref)
            changed: list[str] = []
            if current is None or current.claim.id != admission.claim.id:
                changed.append("the admission changed while verification ran")
            elif not fdgate.lease_live(current.claim):
                changed.append(
                    f"claim {current.claim.id} is {current.claim.state} or its lease"
                    " lapsed while verification ran"
                )
            if current_pr.state != "OPEN":
                changed.append(
                    f"pull request #{pr.number} became {current_pr.state} while"
                    " verification ran"
                )
            if changed:
                result = fdgate.GateResult(
                    fdgate.REFUSED, tuple(changed), pr=pr, admission=current, risk=risk
                )
                return finish_gate(result, store=None, notes=notes, **common)
            assert current is not None
            if current_pr.head_sha != pr.head_sha:
                notes.append(
                    f"the pull request head moved to {current_pr.head_sha}; this"
                    f" conclusion is for {pr.head_sha} only"
                )
            if escalation:
                result = fdgate.GateResult(
                    fdgate.NEEDS_HUMAN,
                    escalation,
                    pr=pr,
                    admission=current,
                    risk=risk,
                    surface_changes=surface,
                )
                return finish_gate(result, store=store, notes=notes, **common)
            assert outcome is not None and digest is not None
            fdgate.record_verification(
                store, current, head_sha=pr.head_sha, outcome=outcome, receipt_digest=digest
            )
            result = fdgate.GateResult(
                fdgate.decision_for(outcome),
                (),
                pr=pr,
                admission=current,
                risk=risk,
                receipt_digest=digest,
            )
            return finish_gate(result, store=store, notes=notes, **common)
    except (ControlPlaneError, OSError, sqlite3.Error) as exc:
        return unavailable(
            "gate", f"verification ran but could not be recorded: {exc}", pr=pr.number
        )
    finally:
        instance.release()


SETTLE_MIN_ATTEMPT_AGE_SECONDS = VERIFY_TIMEOUT_SECONDS + 300


def settle_cleanup(
    store: ControlStore,
    admission: "fdgate.Admission",
    *,
    repo_root: Path,
    worktree_root: Path,
) -> tuple[list[str], list[str]]:
    """Remove gate verification worktrees and a controller claim worktree.

    An attempt younger than the verification timeout may belong to a gate
    still running (gate verifies without the controller lock); it is kept.
    """
    removed: list[str] = []
    kept: list[str] = []
    claim_id = admission.claim.id
    manager = WorktreeManager(store, checkout_root=repo_root, worktree_root=worktree_root)
    now = time.time()
    for attempt in manager.verification_attempts(claim_id):
        intent = Path(attempt.path + ".intent")
        try:
            age = now - intent.stat().st_mtime
        except OSError:
            age = SETTLE_MIN_ATTEMPT_AGE_SECONDS
        if age < SETTLE_MIN_ATTEMPT_AGE_SECONDS:
            kept.append(f"{attempt.path}: may belong to a gate still running; settle again later")
            continue
        try:
            manager.remove_verification(claim_id, attempt.target_sha, attempt.attempt)
            removed.append(attempt.path)
        except (ControlPlaneError, OSError) as exc:
            kept.append(f"{attempt.path}: {exc}")
    if not admission.external_workspace:
        facts = store.worktree_facts(claim_id)
        if facts.path is not None and not facts.removed:
            try:
                owner = WorktreeManager(
                    store, checkout_root=repo_root, worktree_root=Path(facts.path).parent
                )
                owner.remove(claim_id)
                removed.append(str(facts.path))
            except (ControlPlaneError, OSError) as exc:
                kept.append(f"{facts.path}: {exc}")
    return removed, kept


def command_settle(args: argparse.Namespace) -> int:
    try:
        repo_root = repository_root(args.repo_root)
        database = database_path(state_root(args.state_dir), repo_root)
        resolve_database_path(database, repo_root)
        checked_gh_repo(args.gh_repo)
        pr = read_pull_request(repo_root, args.pr, args.gh_repo)
    except (CommandUnavailable, ControlPlaneError, OSError) as exc:
        return unavailable("settle", str(exc))
    payload: dict[str, Any] = {
        "schema_version": fdgate.GATE_SCHEMA_VERSION,
        "command": "settle",
        "pr": pr.number,
        "pr_state": pr.state,
        "head_sha": pr.head_sha,
    }
    if not database.is_file():
        payload.update(
            decision=fdgate.REFUSED,
            exit_code=fdgate.SETTLE_EXIT_CODES[fdgate.REFUSED],
            reasons=["no front desk admission is recorded for this repository"],
        )
        emit(payload)
        return int(payload["exit_code"])
    try:
        instance = locked_store(database, repo_root, args.lock_wait_seconds)
    except (ControllerInstanceLocked, OSError) as exc:
        return unavailable("settle", f"controller lock unavailable: {exc}")
    try:
        with ControlStore(database, checkout_root=repo_root) as store:
            admission = None
            if store.schema_version() > 0:
                admission = fdgate.find_admission(store, pr.head_ref)
            check = fdgate.settle_precheck(pr, admission)
            reasons = list(check.reasons)
            if check.decision is not None:
                decision = check.decision
            else:
                assert admission is not None
                payload.update(
                    issue=admission.issue,
                    frontdesk=admission.ref.frontdesk,
                    ticket=admission.ref.ticket,
                    claim_id=admission.claim.id,
                    claim=fdgate.release_admission(store, admission, pr),
                )
                removed, kept = settle_cleanup(
                    store,
                    admission,
                    repo_root=repo_root,
                    worktree_root=verification_root(database),
                )
                payload.update(removed_worktrees=removed, kept_worktrees=kept)
                if kept:
                    decision = fdgate.NEEDS_HUMAN
                    reasons.append("some worktrees were kept; inspect them, then settle again")
                else:
                    decision = fdgate.SETTLED
            payload.update(
                decision=decision,
                exit_code=fdgate.SETTLE_EXIT_CODES[decision],
                reasons=reasons,
            )
            payload["northstar"] = note_northstar(
                database, "settle", decision, admission=admission, pr=pr
            )
    except (CommandUnavailable, ControlPlaneError, OSError, sqlite3.Error) as exc:
        return unavailable("settle", f"control store error: {exc}", pr=pr.number)
    finally:
        instance.release()
    emit(payload)
    return int(payload["exit_code"])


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
        "--branch-leaf",
        help="last branch segment the front desk binds pull requests by;"
        " the branch becomes <agent>/<issue>/<leaf>",
    )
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
        "--refresh",
        action="store_true",
        help="fetch --remote before resolving the trusted ref",
    )
    admit_parser.add_argument(
        "--remote", default="origin", help="remote fetched by --refresh (default origin)"
    )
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

    def pull_request(command: argparse.ArgumentParser) -> None:
        command.add_argument("--pr", type=int, required=True, help="pull request number")
        command.add_argument(
            "--gh-repo",
            required=True,
            help="OWNER/NAME of the target on GitHub (binding configuration, never ticket"
            " input); the pull request must belong to it",
        )
        command.add_argument(
            "--lock-wait-seconds", type=float, default=120.0, help="bounded wait for the lock"
        )

    gate_parser = sub.add_parser("gate", help="verify one front desk pull request")
    common(gate_parser)
    pull_request(gate_parser)
    gate_parser.add_argument(
        "--trusted-ref",
        default="origin/main",
        help="reviewed branch whose manifest defines the surface (default origin/main)",
    )
    gate_parser.add_argument(
        "--remote", default="origin", help="remote that serves refs/pull/<N>/head"
    )
    gate_parser.add_argument(
        "--lease-seconds",
        type=int,
        default=DEFAULT_LEASE_SECONDS,
        help="extend the live claim lease by at least this much",
    )
    gate_parser.add_argument(
        "--no-comment", action="store_true", help="do not write the PR comment"
    )
    gate_parser.set_defaults(handler=command_gate)

    settle_parser = sub.add_parser("settle", help="retire a merged or closed admission")
    common(settle_parser)
    pull_request(settle_parser)
    settle_parser.set_defaults(handler=command_settle)

    status_parser = sub.add_parser("status", help="list front desk admissions (read-only)")
    common(status_parser)
    status_parser.add_argument(
        "--active", action="store_true", help="only admissions with an active claim"
    )
    status_parser.set_defaults(handler=command_status)

    projects_parser = sub.add_parser(
        "projects", help="the front desk's project registry (list, show, add, remove)"
    )
    projects_parser.add_argument(
        "--state-dir",
        help=f"control state directory (default ${STATE_ENV} or {DEFAULT_STATE_DIR})",
    )
    actions = projects_parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="list registered projects")
    show_parser = actions.add_parser("show", help="show one project")
    show_parser.add_argument("name")
    add_parser = actions.add_parser("add", help="register a project")
    add_parser.add_argument("--name", required=True, help="short lowercase project name")
    add_parser.add_argument("--gh-repo", required=True, help="OWNER/NAME on GitHub")
    add_parser.add_argument("--work-clone", required=True, help="absolute path of the working clone")
    add_parser.add_argument(
        "--controller-clone",
        help="absolute path of the separate controller clone (default <repo>-controller beside the working clone)",
    )
    add_parser.add_argument(
        "--tickets-dir",
        help="absolute path for ticket worktrees (default <repo>-tickets beside the working clone)",
    )
    add_parser.add_argument(
        "--trusted-ref",
        default=fdprojects.DEFAULT_TRUSTED_REF,
        help="reviewed ref admission and gate trust (default origin/main)",
    )
    add_parser.add_argument(
        "--max-parallel",
        type=int,
        default=fdprojects.DEFAULT_MAX_PARALLEL,
        help=f"tickets in flight at once, 1-{fdprojects.MAX_PARALLEL_LIMIT} (default 1)",
    )
    add_parser.add_argument(
        "--replace", action="store_true", help="update the project when the name exists"
    )
    remove_parser = actions.add_parser(
        "remove", help="unregister a project (clones and state are left untouched)"
    )
    remove_parser.add_argument("name")
    projects_parser.set_defaults(handler=command_projects)

    board_parser = sub.add_parser(
        "board", help="active admissions and free slots across registered projects (read-only)"
    )
    board_parser.add_argument(
        "--state-dir",
        help=f"control state directory (default ${STATE_ENV} or {DEFAULT_STATE_DIR})",
    )
    board_parser.add_argument("--project", help="only this registered project")
    board_parser.set_defaults(handler=command_board)

    plan_parser = sub.add_parser(
        "plan", help="order a goal's Issues into parallel waves (offline)"
    )
    plan_parser.add_argument(
        "--items",
        required=True,
        help='JSON file (or - for stdin): [{"id", "depends_on", "paths", "risk"}, ...]',
    )
    plan_parser.add_argument(
        "--max-parallel",
        type=int,
        help="largest wave (default: the --project's max_parallel, else 1)",
    )
    plan_parser.add_argument("--project", help="registered project whose max_parallel applies")
    plan_parser.add_argument(
        "--state-dir",
        help=f"control state directory (default ${STATE_ENV} or {DEFAULT_STATE_DIR})",
    )
    plan_parser.set_defaults(handler=command_plan)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
