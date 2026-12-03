"""Real local development tool behind the engine contract (E1 evidence 4).

`LocalPatchEngine` applies a unified diff with `git apply` and commits the result.
It runs in a fixed environment with an argument list and no shell, skips hooks,
rejects writes outside the worktree and translates every failure into an engine
outcome instead of letting an exception escape. It never reaches the network.

Before it writes anything it proves the worktree is at the requested base SHA and
holds no uncommitted change. One monotonic budget covers the whole execution
instead of resetting for every git command. A cancellation or timeout that
interrupts a write reconciles the worktree back to its verified base, and when
that reconciliation cannot be proven the engine reports a crash instead of a
success, a timeout or a cancellation, so a partial change is never counted as one.

Repository configuration is not trusted either: before any command that can
convert content, and again before the commit stages the patch, the engine reads
the local config (with includes) and the attributes files and refuses to run
when a filter driver or a filter= attribute could execute an external program.
Global and system config and the global attributes file are removed as well.

The git program is never named by a caller: it is always the program `git`
resolved on a fixed PATH whitelist and validated before the first use, so a
public constructor cannot turn the engine into an arbitrary process launcher.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .contract import (
    CancelToken,
    EngineArtifact,
    EngineCancelled,
    EngineCrashed,
    EngineError,
    EngineRequest,
    EngineResult,
    EngineTimeout,
)

_GIT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
#: Fixed global options for every invocation. A repository may otherwise point
#: fsmonitor, hooks, pager or filters at external programs, or replace objects
#: behind the engine's back; none of that is trusted for an engine command.
#: The tuple is literal so the boundary checker can expand it statically.
_GIT_OPTIONS = (
    "--no-replace-objects",
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.attributesFile=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "protocol.version=2",
    "-c", "fetch.recurseSubmodules=false",
    "-c", "submodule.recurse=false",
)
#: Commit identity and signing are fixed, never taken from the caller.
_COMMIT_OPTIONS = (
    "-c", "user.name=3T Controller",
    "-c", "user.email=controller@invalid",
    "-c", "commit.gpgsign=false",
    "-c", "core.hooksPath=/dev/null",
)
_RECONCILE_SECONDS = 10.0
_POLL_SECONDS = 0.05
_REAP_SECONDS = 2.0
#: A filter driver can point clean/smudge/process at any external program.
_FILTER_DRIVER_SUFFIXES = (".clean", ".smudge", ".process")
#: An attributes file assigns filter=<driver>; attribute names are case-insensitive.
_FILTER_ATTRIBUTE = re.compile(r"(?:^|\s)filter\s*=\s*\S", re.IGNORECASE)
#: Attributes files are small; anything larger is refused instead of read.
_ATTRIBUTES_LIMIT = 1 << 20


def _git_environment() -> dict[str, str]:
    """A minimal environment: no user/system config, no prompts, no hooks."""
    return {
        "PATH": _GIT_PATH,
        "LC_ALL": "C",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_ASKPASS": "/bin/false",
        "GIT_PAGER": "cat",
        "HOME": tempfile.gettempdir(),
    }


def _resolve_git() -> str:
    """Resolve the fixed program name `git` on the engine PATH whitelist.

    The caller never names a program. The lookup result is validated before the
    first use: it must be absolute, it must be named `git`, and a symlink may
    only resolve to another executable that is still named `git`. `realpath` is
    used for that last comparison only; the validated lookup result is executed.
    """
    resolved = shutil.which("git", path=_GIT_PATH)
    if resolved is None:
        raise EngineCrashed(
            "cannot resolve the git program on the engine PATH whitelist"
        )
    if not os.path.isabs(resolved):
        raise EngineCrashed("the resolved git program is not an absolute path")
    if os.path.basename(resolved) != "git":
        raise EngineCrashed("the resolved git program is not named 'git'")
    canonical = os.path.realpath(resolved)
    if os.path.basename(canonical) != "git":
        raise EngineCrashed(
            "the git program resolves to an executable that is not named 'git'"
        )
    return resolved


#: Test-only observation point: called with each validated command line just
#: before it is launched. Production leaves it None; tests install a recorder
#: instead of replacing the launcher, so there is no process-launching seam a
#: caller could name a different program through.
_LAUNCH_OBSERVER: Callable[[tuple[str, ...]], None] | None = None


@dataclass(frozen=True)
class _Deadline:
    """One monotonic budget shared by every command of an execution."""

    expires_at: float

    @classmethod
    def after(cls, seconds: float) -> "_Deadline":
        return cls(expires_at=time.monotonic() + seconds)

    def remaining(self) -> float:
        left = self.expires_at - time.monotonic()
        if left <= 0:
            raise EngineTimeout("the execution budget is exhausted")
        return left


def _check_budget(
    deadline: _Deadline,
    cancel: CancelToken | None,
    phase: str,
) -> None:
    """Honour cancellation and the shared budget before a filesystem step."""
    if cancel is not None and cancel.cancelled:
        raise EngineCancelled(f"the caller cancelled {phase}")
    deadline.remaining()


@dataclass(frozen=True)
class _CommandResult:
    returncode: int
    stdout: str
    stderr: str


class _LocalGitTool:
    """Shared, auditable git invocation against one execution budget."""

    def __init__(self) -> None:
        # The program is fixed; the public constructors below expose no path.
        self._git = _resolve_git()

    def run(
        self,
        worktree: str,
        args: tuple[str, ...],
        *,
        deadline: _Deadline,
        cancel: CancelToken | None = None,
    ) -> _CommandResult:
        if cancel is not None and cancel.cancelled:
            raise EngineCancelled("the caller cancelled before the git command")
        deadline.remaining()
        # The program is the literal "git"; only the PATH entry comes from the
        # validated resolution. The subcommand is a literal per dispatch branch,
        # and everything the caller may influence is an operand after it, so no
        # call site can turn this tool into an arbitrary process launcher.
        match args[:1]:
            case ("rev-parse",):
                command = [
                    "git", *_GIT_OPTIONS, "-C", worktree, "rev-parse", *args[1:]
                ]
            case ("config",):
                command = ["git", *_GIT_OPTIONS, "-C", worktree, "config", *args[1:]]
            case ("apply",):
                command = ["git", *_GIT_OPTIONS, "-C", worktree, "apply", *args[1:]]
            case ("add",):
                command = ["git", *_GIT_OPTIONS, "-C", worktree, "add", *args[1:]]
            case ("commit",):
                command = [
                    "git",
                    *_GIT_OPTIONS,
                    *_COMMIT_OPTIONS,
                    "-C",
                    worktree,
                    "commit",
                    *args[1:],
                ]
            case ("reset",):
                command = ["git", *_GIT_OPTIONS, "-C", worktree, "reset", *args[1:]]
            case ("clean",):
                command = ["git", *_GIT_OPTIONS, "-C", worktree, "clean", *args[1:]]
            case ("status",):
                command = ["git", *_GIT_OPTIONS, "-C", worktree, "status", *args[1:]]
            case _:
                raise EngineCrashed(f"unsupported git command: {args[0]!r}")
        if _LAUNCH_OBSERVER is not None:
            _LAUNCH_OBSERVER(tuple(command))
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=_git_environment(),
                start_new_session=True,
            )
        except OSError as exc:
            raise EngineCrashed(f"cannot execute git: {exc}") from exc
        try:
            stdout, stderr = self._communicate(process, deadline, cancel)
        except (EngineCancelled, EngineTimeout):
            # Never let a git helper that inherited the pipes outlive the run.
            self._terminate_group(process)
            raise
        return _CommandResult(process.returncode, stdout, stderr)

    def _communicate(
        self,
        process: "subprocess.Popen[str]",
        deadline: _Deadline,
        cancel: CancelToken | None,
    ) -> tuple[str, str]:
        """Wait for the command while honouring cancellation and the budget."""
        while True:
            if cancel is not None and cancel.cancelled:
                raise EngineCancelled("the caller cancelled the git command")
            wait = min(_POLL_SECONDS, deadline.remaining())
            try:
                return process.communicate(timeout=wait)
            except subprocess.TimeoutExpired:
                continue

    def _terminate_group(self, process: "subprocess.Popen[str]") -> None:
        """Terminate the command and every descendant in its process group."""
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.communicate(timeout=_REAP_SECONDS)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            process.communicate(timeout=_REAP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def assert_no_content_filters(
        self,
        worktree: str,
        *,
        deadline: _Deadline,
        cancel: CancelToken | None = None,
    ) -> None:
        """Fail closed before a git command that could run a content filter.

        A repository may define filter.<name>.clean/smudge/process, and an
        attributes file may opt a path into such a driver. Both execute an
        external program outside the engine's trust boundary, so they are
        refused instead of sanitised.
        """
        self.assert_no_filter_drivers(worktree, deadline=deadline, cancel=cancel)
        root = Path(worktree)
        for path in self._attribute_files(root, deadline=deadline, cancel=cancel):
            self._refuse_filter_attribute(
                path, deadline=deadline, cancel=cancel
            )
        info = self.run(
            worktree,
            ("rev-parse", "--git-path", "info/attributes"),
            deadline=deadline,
            cancel=cancel,
        )
        if info.returncode != 0:
            raise EngineCrashed(
                "cannot locate the repository attributes file: "
                + _first_line(info.stderr)
            )
        info_path = Path(info.stdout.strip())
        if not info_path.is_absolute():
            info_path = root / info_path
        if info_path.exists():
            self._refuse_filter_attribute(
                info_path, deadline=deadline, cancel=cancel
            )

    def assert_no_filter_drivers(
        self,
        worktree: str,
        *,
        deadline: _Deadline,
        cancel: CancelToken | None = None,
    ) -> None:
        """Only a configured driver can make a content filter execute anything."""
        config = self.run(
            worktree,
            ("config", "--local", "--includes", "--get-regexp", r"^filter\."),
            deadline=deadline,
            cancel=cancel,
        )
        if config.returncode not in (0, 1):
            raise EngineCrashed(
                "cannot inspect the repository config for content filters: "
                + _first_line(config.stderr)
            )
        driver = _filter_driver(config.stdout)
        if driver is not None:
            raise EngineCrashed(
                f"the repository config defines the content filter driver {driver!r};"
                " a filter can execute an external program, so the engine refuses"
                " to run git against this repository"
            )

    @staticmethod
    def _attribute_files(
        root: Path,
        *,
        deadline: _Deadline,
        cancel: CancelToken | None = None,
    ) -> tuple[Path, ...]:
        """Every worktree attributes file that could assign a filter.

        The walk is part of the execution budget: a cancellation or an exhausted
        deadline interrupts it before another directory or file is inspected.
        """
        _check_budget(deadline, cancel, "before the content filter scan")
        found: list[Path] = []
        for directory, subdirectories, filenames in os.walk(root, followlinks=False):
            _check_budget(deadline, cancel, "during the content filter scan")
            subdirectories[:] = sorted(
                name for name in subdirectories if name != ".git"
            )
            if ".gitattributes" in filenames:
                _check_budget(
                    deadline, cancel, "before inspecting an attributes file"
                )
                candidate = Path(directory) / ".gitattributes"
                if candidate.is_file():
                    found.append(candidate)
        return tuple(found)

    @staticmethod
    def _refuse_filter_attribute(
        path: Path,
        *,
        deadline: _Deadline,
        cancel: CancelToken | None = None,
    ) -> None:
        _check_budget(deadline, cancel, "before reading an attributes file")
        try:
            if path.stat().st_size > _ATTRIBUTES_LIMIT:
                raise EngineCrashed(
                    f"the attributes file {path} is too large to inspect"
                )
            _check_budget(deadline, cancel, "before reading an attributes file")
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise EngineCrashed(
                f"cannot inspect the attributes file {path}: {exc}"
            ) from exc
        if _FILTER_ATTRIBUTE.search(text):
            raise EngineCrashed(
                f"the attributes file {path} assigns the filter attribute, which"
                " can execute an external program; the engine refuses to run git"
                " against this worktree"
            )

    def commit(
        self,
        worktree: str,
        message: str,
        *,
        deadline: _Deadline,
        cancel: CancelToken | None = None,
    ) -> str:
        self.assert_no_content_filters(worktree, deadline=deadline, cancel=cancel)
        staged = self.run(worktree, ("add", "--all"), deadline=deadline, cancel=cancel)
        if staged.returncode != 0:
            raise EngineCrashed("git add failed: " + _first_line(staged.stderr))
        result = self.run(
            worktree,
            ("commit", "-q", "--no-verify", "-m", message),
            deadline=deadline,
            cancel=cancel,
        )
        if result.returncode != 0:
            raise EngineCrashed("git commit failed: " + _first_line(result.stderr))
        head = self.run(
            worktree, ("rev-parse", "HEAD"), deadline=deadline, cancel=cancel
        )
        if head.returncode != 0:
            raise EngineCrashed("cannot read the run head: " + _first_line(head.stderr))
        return head.stdout.strip()


def _first_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[0] if lines else "no output"


def _filter_driver(config_output: str) -> str | None:
    """The first filter.<name>.clean/smudge/process key, if any."""
    for line in config_output.splitlines():
        fields = line.split(None, 1)
        if not fields:
            continue
        key = fields[0].strip().lower()
        if key.startswith("filter.") and key.endswith(_FILTER_DRIVER_SUFFIXES):
            return key
    return None


def _require_permission(request: EngineRequest, permission: str) -> None:
    if permission not in request.permissions:
        raise EngineCrashed(f"the request does not grant the {permission!r} permission")


def _failed(artifacts: list[EngineArtifact], stderr: str) -> EngineResult:
    """A patch that does not apply is an engine outcome, not an exception."""
    detail = _first_line(stderr) if stderr.strip() else "the patch does not apply"
    artifacts.append(
        EngineArtifact(label="apply.stderr", kind="report", data=detail.encode("utf-8"))
    )
    return EngineResult(outcome="failed", artifacts=tuple(artifacts), detail=detail)


class LocalPatchEngine:
    """Applies a unified diff with git and records the resulting commit."""

    engine_name = "local-patch-engine"
    engine_version = "1.0.0"

    def __init__(
        self,
        patch: bytes,
        *,
        engine_name: str | None = None,
        engine_version: str | None = None,
    ) -> None:
        if not isinstance(patch, bytes) or not patch:
            raise ValueError("patch must be non-empty bytes")
        self._patch = patch
        self._git = _LocalGitTool()
        if engine_name is not None:
            self.engine_name = engine_name
        if engine_version is not None:
            self.engine_version = engine_version

    def execute(
        self, request: EngineRequest, *, cancel: CancelToken | None = None
    ) -> EngineResult:
        _require_permission(request, "write_worktree")
        _require_permission(request, "run_git")
        if not Path(request.worktree).is_dir():
            raise EngineCrashed("the worktree does not exist")
        if cancel is not None and cancel.cancelled:
            raise EngineCancelled("the caller cancelled before the patch")
        artifacts = [EngineArtifact(label="input.patch", kind="patch", data=self._patch)]
        deadline = _Deadline.after(request.timeout_seconds)
        self._git.assert_no_content_filters(
            request.worktree, deadline=deadline, cancel=cancel
        )
        self._assert_clean_base(request, deadline, cancel)
        applied = False
        completed = False
        try:
            with tempfile.TemporaryDirectory(prefix="engine-patch-") as temporary:
                patch_path = Path(temporary) / "change.patch"
                patch_path.write_bytes(self._patch)
                check = self._git.run(
                    request.worktree,
                    ("apply", "--check", "--whitespace=nowarn", str(patch_path)),
                    deadline=deadline,
                    cancel=cancel,
                )
                if check.returncode != 0:
                    return _failed(artifacts, check.stderr)
                if cancel is not None and cancel.cancelled:
                    raise EngineCancelled("the caller cancelled before the patch")
                applied = True
                run = self._git.run(
                    request.worktree,
                    ("apply", "--whitespace=nowarn", str(patch_path)),
                    deadline=deadline,
                    cancel=cancel,
                )
                if run.returncode != 0:
                    raise EngineCrashed(
                        "git apply failed: " + _first_line(run.stderr)
                    )
            if cancel is not None and cancel.cancelled:
                raise EngineCancelled("the caller cancelled before the commit")
            head = self._git.commit(
                request.worktree,
                f"engine: apply patch for {request.work_item_id}",
                deadline=deadline,
                cancel=cancel,
            )
            report = (
                f"engine={self.engine_name}\nwork_item={request.work_item_id}\n"
                f"head={head}\n"
            )
            artifacts.append(
                EngineArtifact(
                    label="engine.report", kind="report", data=report.encode("utf-8")
                )
            )
            completed = True
            return EngineResult(
                outcome="succeeded",
                head_sha=head,
                artifacts=tuple(artifacts),
                detail="the patch was applied and committed",
            )
        finally:
            # After the first write every failure path -- classified or not, and
            # including cancellation -- must return to the verified base first.
            if not completed:
                exc = sys.exc_info()[1]
                if applied:
                    try:
                        self._restore(request)
                    except EngineError as restore_exc:
                        raise restore_exc from exc
                if isinstance(exc, EngineError) and not exc.artifacts:
                    exc.artifacts = tuple(artifacts)

    def _assert_clean_base(
        self,
        request: EngineRequest,
        deadline: _Deadline,
        cancel: CancelToken | None = None,
    ) -> None:
        """Refuse a worktree the run is not allowed to change from."""
        head = self._git.run(
            request.worktree, ("rev-parse", "HEAD"), deadline=deadline, cancel=cancel
        )
        if head.returncode != 0:
            raise EngineCrashed(
                "cannot read the worktree head: " + _first_line(head.stderr)
            )
        actual = head.stdout.strip()
        if actual != request.base_sha:
            raise EngineCrashed(
                f"the worktree is at {actual}, not the requested base SHA"
            )
        top = self._git.run(
            request.worktree,
            ("rev-parse", "--show-toplevel"),
            deadline=deadline,
            cancel=cancel,
        )
        if top.returncode != 0:
            raise EngineCrashed(
                "cannot read the worktree root: " + _first_line(top.stderr)
            )
        requested = Path(request.worktree).resolve()
        if Path(top.stdout.strip()).resolve() != requested:
            raise EngineCrashed(
                "the worktree is not the repository root: " + str(top.stdout.strip())
            )
        status = self._git.run(
            request.worktree,
            (
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
                "--ignored=matching",
            ),
            deadline=deadline,
            cancel=cancel,
        )
        if status.returncode != 0:
            raise EngineCrashed(
                "cannot read the worktree status: " + _first_line(status.stderr)
            )
        if status.stdout.strip():
            raise EngineCrashed(
                "the worktree already holds uncommitted or ignored files"
            )

    def _restore(self, request: EngineRequest) -> None:
        """Return an interrupted worktree to its verified base, or report a crash."""
        deadline = _Deadline.after(_RECONCILE_SECONDS)
        try:
            # A checked-out file can run a smudge filter. Refuse to reconcile
            # (and report the worktree as partial) if a driver appeared while
            # this execution was running; attributes alone cannot execute.
            self._git.assert_no_filter_drivers(
                request.worktree, deadline=deadline
            )
            reset = self._git.run(
                request.worktree, ("reset", "--hard", request.base_sha), deadline=deadline
            )
            clean = self._git.run(
                request.worktree, ("clean", "-fdxq"), deadline=deadline
            )
            head = self._git.run(
                request.worktree, ("rev-parse", "HEAD"), deadline=deadline
            )
            status = self._git.run(
                request.worktree,
                (
                    "status",
                    "--porcelain=v1",
                    "--untracked-files=all",
                    "--ignored=matching",
                ),
                deadline=deadline,
            )
        except EngineError as exc:
            raise EngineCrashed(
                "the interrupted execution could not restore the worktree to its"
                " verified base; treat the worktree as partial and reconcile it"
            ) from exc
        if any(
            result.returncode != 0 for result in (reset, clean, head, status)
        ):
            raise EngineCrashed(
                "the interrupted execution could not restore the worktree to its"
                " verified base; treat the worktree as partial and reconcile it"
            )
        if head.stdout.strip() != request.base_sha or status.stdout.strip():
            raise EngineCrashed(
                "the worktree is not at its verified base after reconciliation;"
                " treat it as partial and reconcile it"
            )
