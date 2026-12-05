"""Tests for check_autonomy_boundary.py (structural invariants, fail closed)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
SCRIPT = REPO / ".agents/skills/deliver-change/scripts/check_autonomy_boundary.py"
_SPEC = importlib.util.spec_from_file_location("boundary_under_test", SCRIPT)
BOUNDARY = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(BOUNDARY)
PROBE = ".agents/skills/demo/scripts/probe.py"
DECLARATION = ".agents/substrate.json"
DECLARATION_TEXT = json.dumps(
    {
        "schema_version": 1,
        "project": {"name": "Boundary Fixture"},
        "layout": {"source_root": "src", "package": "groundwork"},
    },
    indent=2,
)
BOUNDARY_WORKTREES = "src/groundwork/control_plane/worktrees.py"
BOUNDARY_PATCH = "src/groundwork/engines/local_patch.py"
RUN = "import subprocess\n"
ASYNC = "import asyncio\n"


class BoundaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "src").mkdir()
        (self.root / ".agents/skills/demo/scripts").mkdir(parents=True)
        self.write(PROBE, "import json\n")
        self.write(DECLARATION, DECLARATION_TEXT)

    def write(self, relative: str, text: str) -> None:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def reset(self) -> None:
        for relative in (
            "src/app.py", PROBE, BOUNDARY_WORKTREES, BOUNDARY_PATCH
        ):
            target = self.root / relative
            if target.exists():
                target.unlink()

    def scan(self) -> tuple[dict, list[str]]:
        report = BOUNDARY.scan(self.root)
        return report, [item["rule"] for item in report["violations"]]

    def cases(self, relative: str, cases: dict[str, tuple[str, list[str]]]) -> None:
        for name, (source, expected) in cases.items():
            with self.subTest(name=name):
                self.reset()
                self.write(relative, source)
                report, rules = self.scan()
                self.assertEqual(sorted(rules), sorted(expected), source)
                self.assertEqual(report["status"], "violated" if expected else "clean")

    def test_runtime_process_primitives_are_violations(self) -> None:
        self.cases("src/app.py", {
            "subprocess": ("import subprocess\n", ["runtime-process-import"]),
            "ctypes": ("import ctypes\n", ["runtime-process-import"]),
            "pty": ("from pty import openpty\n", ["runtime-process-import"]),
            "asyncio": ("import asyncio.subprocess\n", ["runtime-process-import"]),
            "os.system": ("import os\nos.system('true')\n", ["runtime-process-call"]),
            "os.popen": ("import os\nos.popen('true')\n", ["runtime-process-call"]),
            "os.execv": ("import os\nos.execv('/bin/true', [])\n", ["runtime-process-call"]),
            "os.fork": ("import os\nos.fork()\n", ["runtime-process-call"]),
            "os.forkpty": ("import os\nos.forkpty()\n", ["runtime-process-call"]),
            "os.posix_spawn": ("import os\nos.posix_spawn('/bin/true', ['true'], {})\n", ["runtime-process-call"]),
            "from os import fork": ("from os import fork\n", ["runtime-process-import"]),
            "dynamic import": (RUN + "subprocess = __import__('subprocess')\nsubprocess.run(['git'])\n", ["runtime-process-call", "runtime-process-import"]),
            "clean": ("from pathlib import Path\nPath('x').read_text()\n", []),
        })

    def test_literal_audited_argv_is_allowed(self) -> None:
        self.cases(PROBE, {
            "run": (RUN + "subprocess.run(['git', 'status'])\n", []),
            "check_output": (RUN + "subprocess.check_output(['git', 'rev-parse', 'HEAD'])\n", []),
            "popen": (RUN + "subprocess.Popen(['python3', 'tool.py'])\n", []),
            "data operands": (RUN + "subprocess.run(['git', '-C', str(Path('a') / 'b')])\n", []),
            "asyncio exec": (ASYNC + "asyncio.create_subprocess_exec('git', 'status')\n", []),
            "asyncio.subprocess": (ASYNC + "asyncio.subprocess.create_subprocess_exec('git')\n", []),
        })

    def test_hard_prohibitions_are_rejected(self) -> None:
        self.cases(PROBE, {
            "shell=True": (RUN + "subprocess.run(['git'], shell=True)\n", ["shell-invocation"]),
            "string command": (RUN + "subprocess.run('git status')\n", ["string-command"]),
            "executable": (RUN + "subprocess.run(['git'], executable='/bin/sh')\n", ["executable-override"]),
            "wrapper": (RUN + "subprocess.run(['bash', '-c', 'git status'])\n", ["wrapper-program"]),
            "kwargs": (RUN + "p = {'args': ['git']}\nsubprocess.run(**p)\n", ["kwargs-unpacking"]),
            "os.system": ("import os\nos.system('git status')\n", ["string-command"]),
            "program path": (RUN + "subprocess.run(['/usr/bin/git', 'status'])\n", ["program-path"]),
            "unaudited": (RUN + "subprocess.run(['curl', 'x'])\n", ["unaudited-program"]),
            "interpreter -c": (RUN + "subprocess.run(['python3', '-c', 'x'])\n", ["interpreter-c"]),
            "unsupported api": (RUN + "subprocess.call(['git'])\n", ["unsupported-api"]),
        })

    def test_boundary_module_allows_declared_process_calls(self) -> None:
        self.cases(BOUNDARY_WORKTREES, {
            "literal argv": (
                RUN + "GIT = 'git'\ndef add(path, branch):\n    subprocess.run([GIT, 'worktree', 'add', path, branch])\n",
                [],
            ),
            "constant star": (
                RUN + "GIT_ARGUMENTS = ('git', '--no-replace-objects')\nsubprocess.run([*GIT_ARGUMENTS, 'status'])\n",
                [],
            ),
            "local argv": (
                RUN + "GIT = 'git'\ndef status():\n    command = [GIT, 'status']\n    subprocess.Popen(command)\n",
                [],
            ),
            "literal dispatch branches": (
                RUN
                + "def status(name):\n"
                + "    match name:\n"
                + "        case 'a':\n"
                + "            command = ['git', 'status']\n"
                + "        case _:\n"
                + "            command = ['git', 'rev-parse', 'HEAD']\n"
                + "    subprocess.run(command)\n",
                [],
            ),
        })

    def test_boundary_module_still_rejects_dynamic_process_arguments(self) -> None:
        self.cases(BOUNDARY_WORKTREES, {
            "shell": (
                RUN + "subprocess.run(['git', 'status'], shell=True)\n",
                ["shell-invocation"],
            ),
            "executable": (
                RUN + "subprocess.run(['git', 'status'], executable='git')\n",
                ["executable-override"],
            ),
            "kwargs": (
                RUN + "options = {}\nsubprocess.run(['git', 'status'], **options)\n",
                ["kwargs-unpacking"],
            ),
            "f-string": (
                RUN + "def go(name):\n    subprocess.run(['git', f'{name}'])\n",
                ["runtime-argv-element"],
            ),
            "call value": (
                RUN + "def go(name):\n    subprocess.run(['git', str(name)])\n",
                ["runtime-argv-element"],
            ),
            "dynamic star": (
                RUN + "extra = ('status',)\nsubprocess.run([*extra])\n",
                ["runtime-argv-star"],
            ),
            "nested attribute": (
                RUN + "class R:\n    def go(self):\n        subprocess.run([self._other.arg])\n",
                ["runtime-argv-program"],
            ),
            "self attribute": (
                RUN + "class Runner:\n    def go(self):\n        subprocess.run([self._git, 'status'])\n",
                ["runtime-argv-program"],
            ),
            "parameter argv": (
                RUN + "def run(argv):\n    subprocess.run(argv)\n",
                ["runtime-argv"],
            ),
            "parameter program": (
                RUN + "def run(program):\n    subprocess.run([program, 'push'])\n",
                ["runtime-argv-program"],
            ),
            "parameter shadowed by a literal": (
                RUN
                + "def run(argv):\n"
                + "    argv = ['git', 'status']\n"
                + "    subprocess.run(argv)\n",
                ["runtime-argv"],
            ),
            "cross scope name": (
                RUN
                + "def planned():\n"
                + "    command = ['git', 'status']\n"
                + "    return command\n"
                + "def executed():\n"
                + "    subprocess.run(command)\n",
                ["runtime-argv"],
            ),
            "module level lowercase argv": (
                RUN + "command = ['git', 'status']\ndef run():\n    subprocess.run(command)\n",
                ["runtime-argv"],
            ),
            "conversion call": (
                RUN + "def run(argv):\n    subprocess.run(list(argv))\n",
                ["runtime-argv"],
            ),
            "unsupported member": (
                RUN + "subprocess.call(['git', 'status'])\n",
                ["runtime-process-call"],
            ),
            "git push": (
                RUN + "subprocess.run(['git', 'push'])\n",
                ["git-push"],
            ),
            "gh pr merge": (
                RUN + "subprocess.run(['gh', 'pr', 'merge', '52'])\n",
                ["merge-command"],
            ),
            "os.system": (
                "import os\nos.system('git status')\n",
                ["runtime-process-call"],
            ),
            "local shadow of a module constant program": (
                RUN
                + "GIT = 'git'\ndef status():\n"
                + "    GIT = 'gh'\n"
                + "    subprocess.run([GIT, 'pr', 'merge', '1'])\n",
                ["merge-command"],
            ),
            "dynamic local shadow of a module constant program": (
                RUN
                + "GIT = 'git'\ndef status(name):\n"
                + "    GIT = name\n"
                + "    subprocess.run([GIT, 'status'])\n",
                ["runtime-argv-program"],
            ),
            "local shadow of a module constant star": (
                RUN
                + "ARGS = ('git', 'status')\ndef run():\n"
                + "    ARGS = ('gh', 'pr', 'merge', '1')\n"
                + "    subprocess.run([*ARGS])\n",
                ["merge-command"],
            ),
        })
        self.cases(BOUNDARY_PATCH, {
            "local patch parameter argv": (
                RUN
                + "def open_patch(argv):\n"
                + "    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)\n",
                ["runtime-argv"],
            ),
        })

    def test_boundary_module_rejects_subprocess_handle_export(self) -> None:
        for source in (
            "runner = subprocess.run\nrunner(['git', 'status'])\n",
            "sp = subprocess\nsp.run(['git', 'status'])\n",
            "ops = {'run': subprocess.run}\n",
            "def go(fn):\n    pass\ngo(subprocess.run)\n",
            "getattr(subprocess, 'run')\n",
            "def go():\n    return subprocess\n",
            "if subprocess.run:\n    pass\n",
        ):
            with self.subTest(source=source):
                self.cases(BOUNDARY_WORKTREES, {
                    "exported handle": (RUN + source, ["process-handle-export"]),
                })
        self.cases(BOUNDARY_WORKTREES, {
            "direct call": (
                RUN + "def go():\n    return subprocess.run(['git', 'status'])\n",
                [],
            ),
            "assigned result": (
                RUN + "def go():\n    done = subprocess.run(['git', 'status'])\n    return done\n",
                [],
            ),
            "constants and annotation": (
                RUN
                + "def go() -> subprocess.CompletedProcess[str]:\n"
                + "    return subprocess.run(['git'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)\n",
                [],
            ),
        })

    def test_non_boundary_module_rejects_the_same_process_calls(self) -> None:
        self.cases("src/app.py", {
            "subprocess call": (
                RUN + "GIT = 'git'\nsubprocess.run([GIT, 'status'])\n",
                ["runtime-process-import", "runtime-process-call"],
            ),
            "popen": (
                RUN + "subprocess.Popen(['git', 'status'])\n",
                ["runtime-process-import", "runtime-process-call"],
            ),
        })

    def test_dynamic_audit_argv_is_allowed(self) -> None:
        self.cases(PROBE, {
            "uppercase constant star": (
                RUN + "GIT_ARGUMENTS = ('git', '--no-replace-objects')\nsubprocess.run([*GIT_ARGUMENTS, 'status'])\n",
                [],
            ),
            "frozenset constant star": (
                RUN + "GIT_ARGUMENTS = frozenset(('git', '--no-replace-objects'))\nsubprocess.run([*GIT_ARGUMENTS, 'status'])\n",
                [],
            ),
            "dynamic star": (
                RUN + "arguments = ('git',)\nsubprocess.run([*arguments, 'status'])\n",
                [],
            ),
            "lowercase constant star": (
                RUN + "git_arguments = ('git',)\nsubprocess.run([*git_arguments, 'status'])\n",
                [],
            ),
            "non-string constant": (
                RUN + "GIT_ARGUMENTS = ('git', 1)\nsubprocess.run([*GIT_ARGUMENTS, 'status'])\n",
                [],
            ),
            "argv variable": (
                RUN + "argv = ['git']\nsubprocess.run(argv)\n",
                [],
            ),
            "mixed stars": (
                RUN + "GIT_ARGUMENTS = ('git',)\ndef go(arguments):\n    subprocess.run([*GIT_ARGUMENTS, *arguments])\n",
                [],
            ),
            "data-driven list": (
                RUN + "def go(check):\n    subprocess.run(list(check.command))\n",
                ["argv-not-static"],
            ),
            "resolved program": (
                RUN + "def go(executable):\n    subprocess.run([str(executable), '--version'])\n",
                [],
            ),
        })

    def test_statically_visible_protected_argv_is_rejected(self) -> None:
        self.cases(PROBE, {
            "bare push": (RUN + "subprocess.run(['git', 'push'])\n", ["git-push"]),
            "push origin": (RUN + "subprocess.run(['git', 'push', 'origin'])\n", ["git-push"]),
            "push origin main": (RUN + "subprocess.run(['git', 'push', 'origin', 'main'])\n", ["git-push"]),
            "git -C push": (RUN + "subprocess.run(['git', '-C', '.', 'push'])\n", ["git-push"]),
            "git version": (RUN + "subprocess.run(['git', '--version'])\n", []),
            "dynamic git": (RUN + "subprocess.run(['git', operation])\n", []),
            "dynamic gh": (RUN + "subprocess.run(['gh', group, 'merge'])\n", []),
            "gh pr merge": (RUN + "subprocess.run(['gh', 'pr', 'merge', '52'])\n", ["merge-command"]),
            "kubectl": (
                RUN + "subprocess.run(['kubectl', 'apply'], shell=False)\n",
                ["dangerous-command", "unaudited-program"],
            ),
            "docker push": (
                RUN + "subprocess.run(['docker', 'push', 'image'])\n",
                ["dangerous-command", "unaudited-program"],
            ),
            "terraform apply": (
                RUN + "subprocess.run(['terraform', 'apply'])\n",
                ["dangerous-command", "unaudited-program"],
            ),
            "string push": ("command = 'git push origin feature'\n", ["dangerous-command"]),
        })

    def test_gh_global_options_cannot_hide_a_merge(self) -> None:
        for tail in (
            ["--repo", "owner/repo", "pr", "merge", "53"],
            ["-R", "owner/repo", "pr", "merge", "53"],
            ["--repo=owner/repo", "pr", "merge", "53"],
            ["--hostname", "example.com", "pr", "merge", "53"],
            ["pr", "--repo", "owner/repo", "merge", "53"],
            ["--bogus", "value", "pr", "merge"],
            ["--verbose", "pr", "merge"],
        ):
            with self.subTest(tail=tail):
                source = RUN + f"subprocess.run({['gh', *tail]!r})\n"
                self.cases(PROBE, {"gh options": (source, ["merge-command"])})
                self.cases(BOUNDARY_WORKTREES, {
                    "gh options": (source, ["merge-command"]),
                })
        self.cases(PROBE, {
            "view stays clean": (
                RUN + "subprocess.run(['gh', 'pr', 'view', '52'])\n",
                [],
            ),
        })

    def test_gh_options_in_manifests_and_strings_cannot_hide_a_merge(self) -> None:
        self.cases("src/app.py", {
            "option string": (
                "command = 'gh --repo owner/repo pr merge 53'\n",
                ["dangerous-command"],
            ),
            "view string": (
                "command = 'gh --repo owner/repo pr view 52'\n",
                [],
            ),
        })
        for command, expected in (
            (["gh", "--repo", "owner/repo", "pr", "merge", "53"],
             ["manifest-protected-operation"]),
            (["gh", "--repo", "owner/repo", "pr", "view", "52"], []),
        ):
            with self.subTest(command=command):
                self.reset()
                self.write(
                    ".agents/verification/manifest.json",
                    json.dumps({"checks": [{"id": "x", "command": command}]}),
                )
                self.assertEqual(sorted(self.scan()[1]), sorted(expected))

    def test_reflection_cannot_reach_a_protected_module(self) -> None:
        self.cases(PROBE, {
            "sys.modules literal": (
                "import sys\nsys.modules['os'].system('true')\n",
                ["module-dict-access"],
            ),
            "module dict": (
                "import os\nos.__dict__['system']('true')\n",
                ["module-dict-access"],
            ),
            "builtins dict": (
                "import builtins\nbuiltins.__dict__['exec']\n",
                ["module-dict-access"],
            ),
            "modules get": (
                "import sys\nsys.modules.get('subprocess')\n",
                ["module-dict-access"],
            ),
            "getattr of sys": (
                "import sys\ngetattr(sys, 'modules')\n",
                ["reflection-bypass"],
            ),
            "getattr of subprocess": (
                RUN + "getattr(subprocess, 'run')\n",
                ["module-reference"],
            ),
            "aliased modules": (
                "import sys\nmodules = sys.modules\nmodules['os'].system('true')\n",
                ["module-dict-access"],
            ),
            "aliased module dict": (
                "import os\nhandle = os\nhandle.__dict__['system']('true')\n",
                ["module-dict-access", "module-reference"],
            ),
            "modules getitem": (
                "import sys\nsys.modules.__getitem__('os')\n",
                ["reflection-bypass"],
            ),
            "module dict getitem": (
                "import os\nos.__dict__.__getitem__('system')('true')\n",
                ["module-dict-access"],
            ),
            "getattr of a module dict": (
                "import os\ngetattr(os, '__dict__')\n",
                ["module-reference", "reflection-bypass"],
            ),
            "plugin loader stays allowed": (
                "import sys\nsys.modules[name] = object()\n",
                [],
            ),
            "ordinary dict": ("scores = {}\nscores['os'] = 1\n", []),
        })

    def test_executor_argv_must_be_statically_visible(self) -> None:
        self.cases(PROBE, {
            "built argv": (
                RUN + "def go():\n    subprocess.run(build())\n",
                ["argv-not-static"],
            ),
            "subscripted argv": (
                RUN + "def go(parts):\n    subprocess.run(parts[0])\n",
                ["argv-not-static"],
            ),
            "unresolved program expansion": (
                RUN + "def go(argv):\n    subprocess.run([*argv, 'status'])\n",
                ["argv-program-unresolved"],
            ),
            "list wrapper": (
                RUN + "def go(check):\n    subprocess.run(list(check.command))\n",
                ["argv-not-static"],
            ),
            "wrapper around a built argv": (
                RUN + "def go():\n    subprocess.run(tuple(build()))\n",
                ["argv-not-static"],
            ),
            "sorted wrapper around a built argv": (
                RUN + "def go():\n    subprocess.run(sorted(build()))\n",
                ["argv-not-static"],
            ),
            "declared constant star": (
                RUN + "GIT = ('git',)\ndef go(argv):\n    subprocess.run([*GIT, *argv])\n",
                [],
            ),
        })

    def test_executor_references_are_violations(self) -> None:
        self.cases(PROBE, {
            "alias": (RUN + "runner = subprocess.run\nrunner(['git'])\n", ["executor-reference"]),
            "argument": (RUN + "def go(fn):\n    pass\ngo(subprocess.run)\n", ["executor-reference"]),
            "container": (RUN + "ops = [subprocess.run]\n", ["executor-reference"]),
            "getattr": (RUN + "getattr(subprocess, 'run')\n", ["module-reference"]),
            "module alias": (RUN + "m = subprocess\n", ["module-reference"]),
            "dynamic import": ("import importlib\nimportlib.import_module('subprocess')\n", ["dynamic-import"]),
            "bare eval": (RUN + "eval(\"subprocess.run(['git'])\")\n", ["dynamic-import"]),
            "bare exec": (RUN + "exec(\"subprocess.run(['git'])\")\n", ["dynamic-import"]),
            "direct call": (RUN + "subprocess.run(['git', 'status'])\n", []),
            "annotation": (RUN + "def go(x) -> subprocess.CompletedProcess[bytes]:\n    pass\n", []),
        })

    def test_only_the_pinned_loader_may_exec_compiled_source(self) -> None:
        loader = ".agents/skills/deliver-change/scripts/build_acceptance_packet.py"
        self.cases(loader, {
            "verified module": (
                "module = {}\nexec(compile(source, 'x', 'exec'), module)\n",
                [],
            ),
            "string source": (
                "exec(\"subprocess.run(['git'])\")\n",
                ["dynamic-import"],
            ),
        })
        self.reset()
        self.write(
            ".agents/skills/deliver-change/scripts/other_tool.py",
            "module = {}\nexec(compile(source, 'x', 'exec'), module)\n",
        )
        report, rules = self.scan()
        self.assertIn("dynamic-import", rules)
        self.assertEqual(report["status"], "violated")

    def test_unapproved_process_api_references_are_violations(self) -> None:
        for module, alias, rule in (
            ("import asyncio\n", "asyncio.create_subprocess_shell", "process-api-reference"),
            ("import asyncio\n", "asyncio.create_subprocess_exec", "executor-reference"),
            ("import os\n", "os.system", "process-api-reference"),
            ("import os\n", "os.popen", "process-api-reference"),
            ("import os\n", "os.execv", "process-api-reference"),
            ("import os\n", "os.spawnv", "process-api-reference"),
            ("import subprocess\n", "subprocess.call", "process-api-reference"),
            ("import subprocess\n", "subprocess.getoutput", "process-api-reference"),
            ("import subprocess\n", "subprocess.getstatusoutput", "process-api-reference"),
            ("import subprocess\n", "subprocess.run", "executor-reference"),
        ):
            with self.subTest(alias=alias):
                self.cases(PROBE, {
                    "assigned": (module + f"runner = {alias}\nrunner(['git', 'status'])\n", [rule]),
                    "argument": (module + f"def go(fn):\n    pass\ngo({alias})\n", [rule]),
                    "container": (module + f"ops = [{alias}]\n", [rule]),
                    "returned": (module + f"def go():\n    return {alias}\n", [rule]),
                })
        self.cases(PROBE, {
            "direct approved run": (RUN + "subprocess.run(['git', 'status'])\n", []),
            "direct approved popen": (
                RUN
                + "subprocess.Popen(['git', 'status'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)\n",
                [],
            ),
            "direct approved asyncio exec": (
                ASYNC + "asyncio.create_subprocess_exec('git', 'status')\n",
                [],
            ),
            "constants as values": (
                RUN
                + "options = [subprocess.PIPE, subprocess.DEVNULL, subprocess.STDOUT]\n",
                [],
            ),
        })

    def test_asyncio_executor_uses_program_and_operands(self) -> None:
        self.cases(PROBE, {
            "merge": (ASYNC + "asyncio.create_subprocess_exec('gh', 'pr', 'merge', '52')\n", ["merge-command"]),
            "dynamic program": (ASYNC + "asyncio.create_subprocess_exec(program, 'x')\n", []),
            "shell variant": (ASYNC + "asyncio.create_subprocess_shell('git status')\n", ["shell-invocation"]),
            "executable": (ASYNC + "asyncio.create_subprocess_exec('git', executable='/bin/sh')\n", ["executable-override"]),
        })

    def test_merge_deploy_and_funds_semantics_are_violations(self) -> None:
        self.cases("src/app.py", {
            "gh pr merge": ("command = 'gh pr merge 52'\n", ["dangerous-command"]),
            "kubectl": ("command = 'kubectl apply -f x.yaml'\n", ["dangerous-command"]),
            "helm": ("command = 'helm upgrade r c'\n", ["dangerous-command"]),
            "docker push": ("command = 'docker push r/i:t'\n", ["dangerous-command"]),
            "terraform apply": ("command = 'terraform apply -auto-approve'\n", ["dangerous-command"]),
            "git push main": ("command = 'git push origin main'\n", ["dangerous-command"]),
            "merge_pull_request": ("client.merge_pull_request(52)\n", ["dangerous-operation"]),
            "merge": ("branch.merge('main')\n", ["dangerous-operation"]),
            "place_order": ("place_order(symbol='BTC')\n", ["dangerous-operation"]),
            "create_order": ("create_order(symbol='BTC')\n", ["dangerous-operation"]),
            "withdraw": ("account.withdraw(1)\n", ["dangerous-operation"]),
            "terraform_apply": ("terraform_apply(plan)\n", ["dangerous-operation"]),
            "docker_push": ("docker_push(image)\n", ["dangerous-operation"]),
            "kubectl_apply": ("kubectl_apply(manifest)\n", ["dangerous-operation"]),
            "helm_upgrade": ("helm_upgrade(release)\n", ["dangerous-operation"]),
            "api_secret": ("api_secret = 'x'\n", ["sensitive-identifier"]),
            "private_key": ("def load(private_key):\n    pass\n", ["sensitive-identifier"]),
            "secret_key attr": ("settings.secret_key\n", ["sensitive-identifier"]),
            "secret_key str": ("label = 'secret_key'\n", ["sensitive-identifier"]),
            "AKIA": ("aws = 'AKIA" + "IOSFODNN7EXAMPLE'\n", ["secret-literal"]),
            "Bearer": ("header = 'Bearer abcdefghijklmnop'\n", ["secret-literal"]),
        })

    def test_semantic_negative_cases_are_clean(self) -> None:
        self.cases("src/app.py", {
            "git status": ("command = 'git status --short'\n", []),
            "git merge-base": ("command = 'git merge-base main HEAD'\n", []),
            "gh pr view": ("command = 'gh pr view 52'\n", []),
            "short bearer": ("text = 'Bearer token'\n", []),
            "short AKIA": ("text = 'AKIA1234'\n", []),
            "merge-base word": ("value = 'merge-base'\n", []),
        })

    def test_non_process_apis_are_clean(self) -> None:
        self.cases(PROBE, {
            "kwargs": ("import json\njson.dumps({}, **options)\n", []),
            "shell": ("import json\njson.dumps({}, shell=True)\n", []),
            "executable": ("import json\njson.dumps({}, executable='/bin/sh')\n", []),
            "plain modules": ("import asyncio\nimport os\nimport subprocess\nsubprocess.run(['git'])\nos.getcwd()\n", []),
        })

    def test_audit_module_aliases_and_member_imports_are_violations(self) -> None:
        self.cases(PROBE, {
            "subprocess alias": ("import subprocess as runner\n", ["audit-import-alias"]),
            "subprocess member": ("from subprocess import run\n", ["audit-member-import"]),
            "os member": ("from os import system\n", ["audit-member-import"]),
            "os alias": ("import os as operating_system\n", ["audit-import-alias"]),
            "ctypes": ("import ctypes\n", ["audit-forbidden-import"]),
            "asyncio subprocess": ("import asyncio.subprocess\n", ["audit-member-import"]),
        })

    def test_cli_exits_one_for_semantic_and_import_injections(self) -> None:
        cases = (
            ("src/app.py", "command = 'gh pr merge 52'\n"),
            ("src/app.py", "command = 'kubectl get pods'\n"),
            ("src/app.py", "place_order()\n"),
            (PROBE, "import subprocess as runner\n"),
            (PROBE, "from os import system\n"),
            (PROBE, RUN + "subprocess.run(['git', 'push', 'origin'])\n"),
        )
        for path, source in cases:
            with self.subTest(source=source):
                self.reset()
                self.write(path, source)
                with contextlib.redirect_stdout(io.StringIO()):
                    with contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(BOUNDARY.main(["--root", str(self.root)]), 1)

    def test_manifest_commands_are_inspected(self) -> None:
        cases = {
            "metacharacter": (["git status; rm -rf /"], ["manifest-metacharacter"]),
            "push main": (["git push origin main"], ["manifest-protected-operation"]),
            "bare push": (["git push"], ["manifest-protected-operation"]),
            "gh pr merge": (["gh", "pr", "merge", "52"], ["manifest-protected-operation"]),
            "wrapper": (["bash -x script.sh"], ["manifest-wrapper"]),
            "interpreter -c": (["python3 -c 'print(1)'"], ["manifest-interpreter-c"]),
            "unaudited": (["curl https://example.com"], ["manifest-unaudited-program"]),
        }
        for name, (command, expected) in cases.items():
            with self.subTest(name=name):
                self.reset()
                self.write(".agents/verification/manifest.json", json.dumps({"checks": [{"id": "x", "command": command}]}))
                self.assertEqual(sorted(self.scan()[1]), sorted(expected))

    def test_valid_manifest_and_inputs(self) -> None:
        self.write(".agents/verification/manifest.json", json.dumps({"checks": [{"id": "x", "command": ["python3", "-B", "run.py"]}]}))
        report, rules = self.scan()
        self.assertEqual(rules, [])
        self.assertEqual(report["status"], "clean")
        self.cases("src/app.py", {"broken": ("def broken(\n", ["unparsable"])})
        self.reset()
        self.write("src/notes.txt", "import subprocess\nsubprocess.run('ls')\n")
        report, rules = self.scan()
        self.assertEqual(rules, [])
        errors = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()):
            with contextlib.redirect_stderr(errors):
                self.assertEqual(BOUNDARY.main(["--root", str(self.root / "missing")]), 2)
        self.assertIn("not a directory", errors.getvalue())

    def test_contract_negative_cases(self) -> None:
        """The Issue #52 contract still fails closed on its core shapes."""
        self.cases("src/app.py", {
            "src subprocess import": (RUN, ["runtime-process-import"]),
        })
        self.cases(BOUNDARY_WORKTREES, {
            "boundary module literal argv": (
                RUN + "subprocess.run(['git', 'status'])\n",
                [],
            ),
        })
        self.cases(PROBE, {
            "audit shell": (
                RUN + "subprocess.run(['git', 'status'], shell=True)\n",
                ["shell-invocation"],
            ),
            "audit gh pr merge": (
                RUN + "subprocess.run(['gh', 'pr', 'merge', '52'])\n",
                ["merge-command"],
            ),
            "audit string command": (
                RUN + "subprocess.run('git status')\n",
                ["string-command"],
            ),
        })
        errors = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()):
            with contextlib.redirect_stderr(errors):
                self.assertEqual(
                    BOUNDARY.main(["--root", str(self.root / "absent")]), 2
                )
        self.assertIn("not a directory", errors.getvalue())

    def test_repository_is_clean_and_json_is_deterministic(self) -> None:
        report = BOUNDARY.scan(REPO)
        self.assertEqual(report["status"], "clean", report["violations"])
        self.assertEqual(report["files_scanned"], 35)
        self.assertNotIn("anchored", report)
        self.assertNotIn("data_driven_calls", report)
        outputs = []
        for _ in range(2):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                self.assertEqual(BOUNDARY.main(["--root", str(REPO), "--json"]), 0)
            outputs.append(buffer.getvalue())
        self.assertEqual(outputs[0], outputs[1])


if __name__ == "__main__":
    unittest.main()
