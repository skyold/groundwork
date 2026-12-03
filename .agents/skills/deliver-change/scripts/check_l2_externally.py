#!/usr/bin/env python3
"""Verify the L2 policy with a checker taken from the base commit (Issue #77).

D-100 needs a verifier the candidate cannot vouch for. A candidate branch may
edit `check_l2_policy.py` together with the policy files, which would let it
redefine its own pass condition. This wrapper therefore never imports or runs
the working tree's checker: it reads the checker, and the policy bundle and
lock, out of the base commit, materialises the head commit's L2 files beside
that base checker in a temporary directory outside the checkout, and runs it
there.

The head bundle must still be accepted by the base lock (sealed digest or a
registered pending digest), so a change can only pass if the base commit
already accepted its digest. A change that touches the checker and any L2
content or policy file in the same range is refused as a self-sign.

Exit codes:
  0   verified: the base checker accepts the head L2 tree
  70  caller or environment error (missing git, unresolvable ref, bad flags)
  71  integrity failure: the base checker rejects the head tree, or a required
      file is missing or unreadable
  72  self-sign violation: checker co-changes with L2 content or policy files
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

CHECKER_REL = ".agents/skills/deliver-change/scripts/check_l2_policy.py"
MAIN_REF = "refs/remotes/origin/main"
BUNDLE_REL = ".agents/policy/l2-policy.bundle.json"
LOCK_REL = ".agents/policy/l2-policy.lock.json"
L2_PATHS = (
    "AGENTS.md",
    "doc/00_project_charter.md",
    "doc/01_personal_operating_model.md",
    "doc/03_risk_execution_ledger_and_operations.md",
    "doc/05_delivery_roadmap_and_gates.md",
    "doc/06_decision_register.md",
)

EXIT_OK = 0
EXIT_USAGE = 70
EXIT_INTEGRITY = 71
EXIT_SELF_SIGN = 72

SAFE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


class ExternalPolicyError(Exception):
    """A fail-closed error carrying the process exit code."""

    def __init__(self, message: str, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def fail(message: str, exit_code: int) -> None:
    raise ExternalPolicyError(message, exit_code)


def clean_environment(home: Path) -> dict[str, str]:
    """A fixed environment: no inherited policy override can reach the checker."""
    return {
        "PATH": SAFE_PATH,
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONHASHSEED": "0",
    }


def run_process(
    argv: list[str],
    timeout: int,
    environment: dict[str, str] | None = None,
    cwd: str | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run one subprocess; timeouts and missing programs keep the exit contract."""
    try:
        return subprocess.run(
            argv,
            check=False,
            capture_output=True,
            env=environment,
            cwd=cwd,
            timeout=timeout,
        )
    except OSError as exc:
        fail(f"a required program is unavailable: {exc}", EXIT_USAGE)
    except Exception as exc:  # classified by name: the scanner forbids the class
        if type(exc).__name__ != "TimeoutExpired":
            raise
        fail(f"a subprocess timed out: {' '.join(argv)}", EXIT_INTEGRITY)


def run_git(repo: Path, environment: dict[str, str], *arguments: str) -> bytes:
    argv = ["git", "-C", str(repo), *arguments]
    completed = run_process(argv, 300, environment)
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()
        fail(f"git {' '.join(arguments)} failed: {detail}", EXIT_INTEGRITY)
    return completed.stdout


def resolve_commit(repo: Path, environment: dict[str, str], ref: str) -> str:
    argv = ["git", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{commit}}"]
    completed = run_process(argv, 120, environment)
    if completed.returncode != 0:
        fail(f"cannot resolve {ref!r} to a commit", EXIT_USAGE)
    return completed.stdout.decode("utf-8").strip()


def published_main(repo: Path, environment: dict[str, str]) -> str:
    """Return the published main commit; the verifier never guesses one."""
    argv = [
        "git",
        "-C",
        str(repo),
        "rev-parse",
        "--verify",
        f"{MAIN_REF}^{{commit}}",
    ]
    completed = run_process(argv, 120, environment)
    if completed.returncode != 0:
        fail(
            f"cannot resolve {MAIN_REF}; the verifier refuses to derive a base from"
            " candidate history",
            EXIT_USAGE,
        )
    return completed.stdout.decode("utf-8").strip()


def default_base(repo: Path, environment: dict[str, str], main: str) -> str:
    argv = ["git", "-C", str(repo), "merge-base", main, "HEAD"]
    completed = run_process(argv, 120, environment)
    if completed.returncode != 0 or not completed.stdout.strip():
        fail("HEAD shares no history with origin/main", EXIT_USAGE)
    return completed.stdout.decode("utf-8").strip()


def require_published_base(
    repo: Path, environment: dict[str, str], main: str, base: str
) -> None:
    """Refuse a base that is not on the published main history."""
    argv = ["git", "-C", str(repo), "merge-base", "--is-ancestor", base, main]
    completed = run_process(argv, 120, environment)
    if completed.returncode != 0:
        fail(
            f"refusing base {base}: it is not an ancestor of origin/main, so a"
            " candidate could have chosen its own checker",
            EXIT_USAGE,
        )


def changed_files(
    repo: Path, environment: dict[str, str], base: str, head: str
) -> list[str]:
    output = run_git(repo, environment, "diff", "--name-only", base, head)
    return [line for line in output.decode("utf-8").splitlines() if line]


def check_self_sign(changed: list[str]) -> None:
    checker_touched = CHECKER_REL in changed
    policy_touched = BUNDLE_REL in changed
    lock_touched = LOCK_REL in changed
    l2_touched = bool(set(changed) & set(L2_PATHS))
    if checker_touched and (l2_touched or policy_touched or lock_touched):
        fail(
            "self-sign refused: this range changes the L2 checker together with"
            " L2 content or the policy bundle/lock",
            EXIT_SELF_SIGN,
        )
    if l2_touched and lock_touched:
        fail(
            "self-sign refused: this range changes L2 content together with the"
            " policy lock; registration, content and settlement are separate changes",
            EXIT_SELF_SIGN,
        )


def blob(repo: Path, environment: dict[str, str], revision: str, path: str) -> bytes:
    try:
        return run_git(repo, environment, "cat-file", "blob", f"{revision}:{path}")
    except ExternalPolicyError as exc:
        fail(f"{path} is missing at {revision}: {exc}", EXIT_INTEGRITY)


def materialise(
    repo: Path, environment: dict[str, str], base: str, head: str, root: Path
) -> bytes:
    """Write the base checker plus the head policy tree and return the checker bytes."""
    checker_bytes = blob(repo, environment, base, CHECKER_REL)
    destination = root / CHECKER_REL
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(checker_bytes)
    for path in (*L2_PATHS, BUNDLE_REL):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob(repo, environment, head, path))
    # The lock comes from the base: a head that mints its own pending digest
    # would be approving its own change, which is exactly what this gate stops.
    lock = root / LOCK_REL
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_bytes(blob(repo, environment, base, LOCK_REL))
    return checker_bytes


def run_checker(
    root: Path, environment: dict[str, str], checker: Path
) -> dict[str, object]:
    argv = [sys.executable, "-B", str(checker), "--json"]
    completed = run_process(argv, 300, environment, str(root))
    stdout = completed.stdout.decode("utf-8", "replace").strip()
    stderr = completed.stderr.decode("utf-8", "replace").strip()
    try:
        document = json.loads(stdout) if stdout else {}
    except json.JSONDecodeError:
        fail(f"the base checker emitted no JSON: {stdout or stderr}", EXIT_INTEGRITY)
    if not isinstance(document, dict):
        fail("the base checker emitted a non-object result", EXIT_INTEGRITY)
    if completed.returncode != 0 or document.get("overall") != "passed":
        reason = document.get("error") or stderr or f"exit {completed.returncode}"
        fail(f"the base checker rejected the head L2 tree: {reason}", EXIT_INTEGRITY)
    return document


class UsageParser(argparse.ArgumentParser):
    """An argument parser whose errors honour the verifier exit-code contract."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise ExternalPolicyError(f"invalid arguments: {message}", EXIT_USAGE)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = UsageParser(
        description="Verify the L2 policy with a checker read from the base commit"
    )
    parser.add_argument("--repo", default=".", help="repository checkout to inspect")
    parser.add_argument(
        "--base", default=None, help="base revision (default: merge-base with origin/main)"
    )
    parser.add_argument("--head", default="HEAD", help="head revision")
    parser.add_argument("--json", action="store_true", help="emit a machine-readable result")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        fail(f"not a directory: {repo}", EXIT_USAGE)
    with tempfile.TemporaryDirectory(prefix="l2-external-") as temporary:
        workspace = Path(temporary)
        checkout = workspace / "checkout"
        scratch = workspace / "home"
        checkout.mkdir()
        scratch.mkdir()
        environment = clean_environment(scratch)
        head = resolve_commit(repo, environment, args.head)
        main = published_main(repo, environment)
        if args.base:
            base = resolve_commit(repo, environment, args.base)
            require_published_base(repo, environment, main, base)
            base_source = "explicit-ancestor-of-origin-main"
        else:
            base = default_base(repo, environment, main)
            base_source = "merge-base-with-origin-main"
        base_tree = run_git(repo, environment, "rev-parse", "--verify", f"{base}^{{tree}}")
        head_tree = run_git(repo, environment, "rev-parse", "--verify", f"{head}^{{tree}}")
        changed = changed_files(repo, environment, base, head)
        check_self_sign(changed)
        checker_bytes = materialise(repo, environment, base, head, checkout)
        document = run_checker(checkout, environment, checkout / CHECKER_REL)
        digest = document.get("l2_policy_digest")
        if not isinstance(digest, str):
            fail("the base checker reported no L2 policy digest", EXIT_INTEGRITY)
        summary = {
            "overall": "passed",
            "base_sha": base,
            "base_source": base_source,
            "head_sha": head,
            "base_tree": base_tree.decode("utf-8").strip(),
            "head_tree": head_tree.decode("utf-8").strip(),
            "checker": CHECKER_REL,
            "checker_source": f"{base}:{CHECKER_REL}",
            "checker_sha256": hashlib.sha256(checker_bytes).hexdigest(),
            "l2_policy_digest": digest,
            "mode": document.get("mode"),
            "changed_files": len(changed),
            "workspace": str(workspace),
        }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    else:
        print(
            "L2 external policy check: OK\n"
            f"  base: {summary['base_sha']} ({summary['base_source']},"
            f" checker {summary['checker_sha256']})\n"
            f"  head: {summary['head_sha']}\n"
            f"  l2_policy_digest: {summary['l2_policy_digest']}"
        )
    return EXIT_OK


def report(error: ExternalPolicyError, json_requested: bool) -> int:
    """Print a failure in the requested shape; every path keeps the exit contract."""
    if json_requested:
        print(
            json.dumps(
                {"overall": "failed", "exit_code": error.exit_code, "error": str(error)},
                ensure_ascii=False,
                sort_keys=True,
            )
        )
    else:
        print(f"L2 external policy check: FAILED ({error.exit_code}): {error}", file=sys.stderr)
    return error.exit_code


def main(argv: list[str]) -> int:
    json_requested = "--json" in argv
    try:
        return run(parse_args(argv))
    except ExternalPolicyError as exc:
        return report(exc, json_requested)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
