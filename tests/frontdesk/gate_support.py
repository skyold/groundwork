"""Fixture for end-to-end gate and settle tests.

Layout under one temporary directory:

- `origin/`: the "GitHub" repository. Its main branch holds a sealed synthetic
  L2 policy, the stub intake, this checkout's real verify_repo.py, a one-check
  manifest and `tests/check_feature.py` (fails when `src/feature.txt` contains
  "broken"). A front desk works directly in it on its own branch, and a pull
  request is published as `refs/pull/<N>/head`.
- `target/`: the controller clone that admit, gate and settle manage.
- `bin/gh`: a fake gh serving `pr view` from `fakegh/pr.json` and storing
  comments in `fakegh/comments.json`; every call is logged.
- `state/`: GROUNDWORK_STATE_DIR.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tests.frontdesk.support import intake_payload
from tests.policy_support import write_policy_fixture

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / ".agents" / "skills" / "deliver-change" / "scripts"
CLI = SCRIPTS / "frontdesk.py"
INTAKE_REL = Path(".agents/skills/deliver-change/scripts/intake_readiness.py")
VERIFY_REL = Path(".agents/skills/deliver-change/scripts/verify_repo.py")
IDENTITY = ("-c", "user.name=Front Desk Test", "-c", "user.email=frontdesk@groundwork.invalid")
BRANCH = "dsh/12-fix-the-readme-typo"
PR_NUMBER = 7

INTAKE_STUB = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
fixture = Path(os.environ["FRONTDESK_FAKE_INTAKE"])
data = json.loads(fixture.read_text(encoding="utf-8"))
print(json.dumps(data, ensure_ascii=False))
raise SystemExit(data["exit_code"])
'''

# The check stands in for the pull request's own code running during gate:
# it records the environment it saw and can merge the pull request mid-run.
CHECK_FEATURE = '''import json, os, sys
from pathlib import Path
probe = Path({probe!r})
(probe / "environment.json").write_text(json.dumps(sorted(os.environ)), encoding="utf-8")
if Path("src/merge-during-gate").exists():
    state = probe / "pr.json"
    data = json.loads(state.read_text(encoding="utf-8"))
    data["state"] = "MERGED"
    state.write_text(json.dumps(data), encoding="utf-8")
text = Path("src/feature.txt").read_text(encoding="utf-8")
print("feature:", text.strip())
sys.exit(1 if "broken" in text else 0)
'''

MANIFEST = {
    "schema_version": 2,
    "checks": [
        {
            "id": "feature-check",
            "description": "The feature file is not broken.",
            "command": ["python3", "-B", "tests/check_feature.py"],
            "timeout_seconds": 60,
            "max_output_bytes": 4096,
            "required_for": ["R0", "R1", "R2", "R3"],
        }
    ],
}

FAKE_GH = '''#!{python}
import json, os, sys
from pathlib import Path
home = Path(os.environ["FAKE_GH_DIR"])
args = sys.argv[1:]
with (home / "calls.log").open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
if args and args[0] == "api" and "user" in args:
    print("groundwork-bot")
    raise SystemExit(0)
if args[:2] == ["pr", "view"]:
    print((home / "pr.json").read_text(encoding="utf-8"))
    raise SystemExit(0)
if args and args[0] == "api":
    rest = args[1:]
    if "--hostname" in rest:
        index = rest.index("--hostname")
        del rest[index:index + 2]
    if (home / "api-down").exists():
        sys.stderr.write("HTTP 502\\n")
        raise SystemExit(1)
    store = home / "comments.json"
    comments = json.loads(store.read_text(encoding="utf-8")) if store.exists() else []
    if rest[:2] == ["--method", "POST"]:
        body = json.loads(sys.stdin.read())["body"]
        number = len(comments) + 1
        item = {{"id": number, "html_url": "https://github.invalid/c/%d" % number,
                 "body": body, "endpoint": rest[2], "author": "groundwork-bot"}}
        comments.append(item)
        store.write_text(json.dumps(comments), encoding="utf-8")
        if (home / "lose-response").exists():
            sys.stderr.write("connection reset\\n")
            raise SystemExit(1)
        print(json.dumps(item))
        raise SystemExit(0)
    if rest[:1] == ["--paginate"]:
        for item in comments:
            print(json.dumps({{"id": item["id"], "url": item["html_url"], "body": item["body"],
                              "author": item["author"]}}))
        raise SystemExit(0)
sys.stderr.write("unsupported fake gh call\\n")
raise SystemExit(2)
'''


class GateCliFixture(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="frontdesk-gate-cli-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.origin = self.root / "origin"
        self.target = self.root / "target"
        self.state = self.root / "state"
        self.fakegh = self.root / "fakegh"
        self.bin = self.root / "bin"
        for directory in (self.origin, self.state, self.fakegh, self.bin):
            directory.mkdir()
        self.intake = self.root / "intake.json"
        self.intake.write_text(json.dumps(intake_payload()), encoding="utf-8")
        gh = self.bin / "gh"
        gh.write_text(FAKE_GH.format(python=sys.executable), encoding="utf-8")
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)

        self.git(self.origin, "init", "-q", "-b", "main")
        write_policy_fixture(self.origin)
        self.write(self.origin / INTAKE_REL, INTAKE_STUB)
        self.write(self.origin / VERIFY_REL, (SCRIPTS / "verify_repo.py").read_text("utf-8"))
        self.write(
            self.origin / ".agents/verification/manifest.json",
            json.dumps(MANIFEST, indent=2) + "\n",
        )
        self.write(self.origin / "tests/check_feature.py", CHECK_FEATURE.format(probe=str(self.fakegh)))
        self.write(self.origin / "src/feature.txt", "fine\n")
        self.git(self.origin, "add", ".")
        self.git(self.origin, "commit", "-q", "-m", "base")
        self.base = self.git(self.origin, "rev-parse", "HEAD")
        subprocess.run(
            ["git", "clone", "-q", str(self.origin), str(self.target)],
            check=True,
            capture_output=True,
            timeout=60,
        )

    # -- helpers ---------------------------------------------------------------

    def write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def git(self, cwd: Path, *arguments: str) -> str:
        process = subprocess.run(
            ["git", *IDENTITY, *arguments],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        return process.stdout.strip()

    def environment(self) -> dict[str, str]:
        environment = dict(os.environ)
        environment.update(
            GROUNDWORK_STATE_DIR=str(self.state),
            FRONTDESK_FAKE_INTAKE=str(self.intake),
            FAKE_GH_DIR=str(self.fakegh),
            PATH=f"{self.bin}{os.pathsep}{environment.get('PATH', '')}",
            PYTHONDONTWRITEBYTECODE="1",
        )
        return environment

    def cli(self, *arguments: str) -> tuple[int, dict]:
        process = subprocess.run(
            [sys.executable, "-B", str(CLI), *arguments, "--repo-root", str(self.target),
             *(("--gh-repo", "example/repo") if arguments[0] in ("gate", "settle") else ())],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
            env=self.environment(),
        )
        try:
            payload = json.loads(process.stdout)
        except json.JSONDecodeError:
            self.fail(f"not JSON (exit {process.returncode}): {process.stdout}{process.stderr}")
        return process.returncode, payload

    def admit(self, ticket: str = "T-1") -> dict:
        code, payload = self.cli(
            "admit", "--issue", "12", "--frontdesk", "dsh", "--external-ref", ticket
        )
        self.assertEqual(code, 0, payload)
        return payload

    def deliver(self, text: str, *, path: str = "src/feature.txt", branch: str = BRANCH) -> str:
        """The front desk commits on its branch in origin and returns the head."""
        current = self.git(self.origin, "branch", "--show-current")
        if current != branch:
            if self.git(self.origin, "branch", "--list", branch):
                self.git(self.origin, "switch", "-q", branch)
            else:
                self.git(self.origin, "switch", "-q", "-c", branch, self.base)
        self.write(self.origin / path, text)
        self.git(self.origin, "add", path)
        self.git(self.origin, "commit", "-q", "-m", f"change {path}")
        head = self.git(self.origin, "rev-parse", "HEAD")
        self.git(self.origin, "switch", "-q", "main")
        return head

    def open_pr(self, head: str, *, publish: bool = True, **overrides: object) -> None:
        if publish:
            self.git(self.origin, "update-ref", f"refs/pull/{PR_NUMBER}/head", head)
        data = {
            "number": PR_NUMBER,
            "url": f"https://github.invalid/example/repo/pull/{PR_NUMBER}",
            "state": "OPEN",
            "isDraft": True,
            "headRefName": BRANCH,
            "headRefOid": head,
            "body": "Fix the typo.\n\nRefs #12\n",
            "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "isCrossRepository": False,
        }
        data.update(overrides)
        (self.fakegh / "pr.json").write_text(json.dumps(data), encoding="utf-8")

    def set_pr_state(self, state: str) -> None:
        path = self.fakegh / "pr.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["state"] = state
        path.write_text(json.dumps(data), encoding="utf-8")

    def add_foreign_comment(self, body: str) -> None:
        comments = self.comments()
        comments.append(
            {"id": len(comments) + 1, "html_url": "https://github.invalid/x", "body": body,
             "endpoint": "", "author": "frontdesk-bot"}
        )
        (self.fakegh / "comments.json").write_text(json.dumps(comments), encoding="utf-8")

    def comments(self) -> list[dict]:
        path = self.fakegh / "comments.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def gh_calls(self) -> list[list[str]]:
        path = self.fakegh / "calls.log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def state_dir(self) -> Path:
        (directory,) = list((self.state / "frontdesk").iterdir())
        return directory

    def northstar(self) -> list[dict]:
        path = self.state_dir() / "northstar.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def verification_leftovers(self) -> list[str]:
        root = self.state / "frontdesk-worktrees" / self.state_dir().name
        if not root.exists():
            return []
        return sorted(
            str(path.relative_to(root)) for path in root.rglob("*") if path.is_dir()
        )

    def tool(self, name: str) -> str | None:
        return shutil.which(name)
