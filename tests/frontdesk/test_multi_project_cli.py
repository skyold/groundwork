#!/usr/bin/env python3
"""End-to-end tests of `frontdesk.py projects`, `board` and `plan` (ADR-017).

`board` is exercised against a real admission in a throwaway target repository
whose committed `intake_readiness.py` is a stub, exactly as the admit tests do.
Nothing touches the network or GitHub.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.frontdesk.support import intake_payload
from tests.frontdesk.test_frontdesk_cli import CLI, IDENTITY, INTAKE_REL, STUB


class MultiProjectCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="frontdesk-multi-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir()
        self.fixture = self.root / "intake.json"
        self.fixture.write_text(json.dumps(intake_payload()), encoding="utf-8")

    def run_cli(self, *arguments: str, stdin: str | None = None) -> tuple[int, dict]:
        environment = dict(os.environ)
        environment.update(
            GROUNDWORK_STATE_DIR=str(self.state),
            FRONTDESK_FAKE_INTAKE=str(self.fixture),
            PYTHONDONTWRITEBYTECODE="1",
        )
        process = subprocess.run(
            [sys.executable, "-B", str(CLI), *arguments],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env=environment,
        )
        try:
            payload = json.loads(process.stdout)
        except json.JSONDecodeError:
            self.fail(f"not JSON (exit {process.returncode}): {process.stdout}{process.stderr}")
        return process.returncode, payload

    def make_controller(self, name: str) -> Path:
        repo = self.root / f"{name}-controller"
        repo.mkdir()

        def git(*arguments: str) -> str:
            process = subprocess.run(
                ["git", *IDENTITY, *arguments],
                cwd=str(repo),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            return process.stdout.strip()

        git("init", "-q", "-b", "main")
        stub = repo / INTAKE_REL
        stub.parent.mkdir(parents=True)
        stub.write_text(STUB, encoding="utf-8")
        (repo / "README.md").write_text("target\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-q", "-m", "base")
        git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD"))
        return repo

    def add(self, name: str, repo: str | None = None, **extra: str) -> tuple[int, dict]:
        arguments = [
            "projects",
            "add",
            "--name",
            name,
            "--gh-repo",
            repo or f"acme/{name}",
            "--work-clone",
            str(self.root / name),
        ]
        for key, value in extra.items():
            arguments += [f"--{key.replace('_', '-')}", value]
        return self.run_cli(*arguments)

    # -- projects ----------------------------------------------------------

    def test_register_list_show_replace_remove(self) -> None:
        code, payload = self.run_cli("projects", "list")
        self.assertEqual((code, payload["projects"]), (0, []))
        code, payload = self.add("alpha", max_parallel="2")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["project"]["controller_clone"], str(self.root / "alpha-controller"))
        registry = self.state / "projects.json"
        self.assertTrue(registry.exists())

        code, payload = self.add("alpha")
        self.assertEqual(code, 2, payload)
        self.assertIn("already registered", payload["reason"])
        code, payload = self.run_cli(
            "projects", "add", "--name", "alpha", "--gh-repo", "acme/alpha",
            "--work-clone", str(self.root / "alpha"), "--max-parallel", "3", "--replace",
        )
        self.assertEqual(code, 0, payload)
        code, payload = self.run_cli("projects", "show", "alpha")
        self.assertEqual(payload["project"]["max_parallel"], 3)
        code, payload = self.run_cli("projects", "remove", "alpha")
        self.assertEqual((code, payload["projects"]), (0, []))
        code, payload = self.run_cli("projects", "show", "alpha")
        self.assertEqual(code, 2)

    def test_invalid_registration_leaves_the_registry_untouched(self) -> None:
        self.assertEqual(self.add("alpha")[0], 0)
        registry = self.state / "projects.json"
        before = registry.read_text(encoding="utf-8")
        for bad in (
            self.add("Bad Name"),
            self.add("beta", repo="not-a-slug"),
            self.add("beta", max_parallel="9"),
            self.add("beta", repo="acme/alpha"),
        ):
            self.assertEqual(bad[0], 2, bad)
        self.assertEqual(registry.read_text(encoding="utf-8"), before)
        leftovers = [p.name for p in self.state.iterdir() if p.name.startswith(".projects-")]
        self.assertEqual(leftovers, [])

    def test_a_corrupt_registry_is_reported_not_overwritten(self) -> None:
        registry = self.state / "projects.json"
        registry.write_text("{ not json", encoding="utf-8")
        for arguments in (("projects", "list"), ("board",)):
            code, payload = self.run_cli(*arguments)
            self.assertEqual(code, 2, payload)
            self.assertIn("invalid", payload["reason"])
        code, payload = self.add("alpha")
        self.assertEqual(code, 2, payload)
        self.assertEqual(registry.read_text(encoding="utf-8"), "{ not json")

    def test_remove_does_not_touch_clones_or_state(self) -> None:
        repo = self.make_controller("alpha")
        self.assertEqual(self.add("alpha")[0], 0)
        code, _ = self.run_cli(
            "admit", "--repo-root", str(repo), "--issue", "12", "--frontdesk", "desktop",
            "--external-ref", "T-1", "--requested-by", "owner",
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.run_cli("projects", "remove", "alpha")[0], 0)
        self.assertTrue((repo / "README.md").exists())
        code, status = self.run_cli("status", "--repo-root", str(repo), "--active")
        self.assertEqual(len(status["admissions"]), 1)

    # -- board -------------------------------------------------------------

    def test_board_shows_active_admissions_and_free_slots_per_project(self) -> None:
        alpha = self.make_controller("alpha")
        self.add("alpha", max_parallel="2")
        self.add("beta", max_parallel="1")  # controller clone not created yet
        code, _ = self.run_cli(
            "admit", "--repo-root", str(alpha), "--issue", "12", "--frontdesk", "desktop",
            "--external-ref", "T-1", "--requested-by", "owner",
        )
        self.assertEqual(code, 0)

        code, payload = self.run_cli("board")
        self.assertEqual(code, 0, payload)
        by_name = {entry["name"]: entry for entry in payload["projects"]}
        self.assertEqual(by_name["alpha"]["active"], 1)
        self.assertEqual(by_name["alpha"]["free_slots"], 1)
        self.assertEqual(by_name["alpha"]["admissions"][0]["issue"], 12)
        self.assertFalse(by_name["beta"]["controller_present"])
        self.assertEqual((by_name["beta"]["active"], by_name["beta"]["free_slots"]), (0, 1))

        code, only = self.run_cli("board", "--project", "beta")
        self.assertEqual([entry["name"] for entry in only["projects"]], ["beta"])
        code, missing = self.run_cli("board", "--project", "nope")
        self.assertEqual(code, 2)

    def test_one_unreadable_project_does_not_hide_the_others(self) -> None:
        alpha = self.make_controller("alpha")
        beta = self.make_controller("beta")
        self.add("alpha")
        self.add("beta")
        for repo in (alpha, beta):
            code, _ = self.run_cli(
                "admit", "--repo-root", str(repo), "--issue", "12", "--frontdesk", "desktop",
                "--external-ref", "T-1", "--requested-by", "owner",
            )
            self.assertEqual(code, 0)
        _, status = self.run_cli("status", "--repo-root", str(beta))
        Path(status["database"]).write_bytes(b"this is not a sqlite database" * 64)

        code, payload = self.run_cli("board")
        self.assertEqual(code, 2, payload)
        by_name = {entry["name"]: entry for entry in payload["projects"]}
        self.assertIn("control store error", by_name["beta"]["error"])
        self.assertEqual(by_name["alpha"]["active"], 1)
        self.assertNotIn("error", by_name["alpha"])

    def test_two_projects_with_the_same_issue_number_do_not_collide(self) -> None:
        alpha = self.make_controller("alpha")
        beta = self.make_controller("beta")
        self.add("alpha")
        self.add("beta")
        for repo in (alpha, beta):
            code, payload = self.run_cli(
                "admit", "--repo-root", str(repo), "--issue", "12", "--frontdesk", "desktop",
                "--external-ref", "T-1", "--requested-by", "owner",
            )
            self.assertEqual((code, payload["decision"]), (0, "ADMITTED"), payload)
        _, payload = self.run_cli("board")
        self.assertEqual([entry["active"] for entry in payload["projects"]], [1, 1])

    # -- plan --------------------------------------------------------------

    def test_plan_from_stdin_and_file_with_a_project_limit(self) -> None:
        self.add("alpha", max_parallel="2")
        items = [{"id": n, "paths": [f"d{n}"]} for n in range(1, 4)]
        code, payload = self.run_cli("plan", "--items", "-", "--project", "alpha", stdin=json.dumps(items))
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["waves"], [["1", "2"], ["3"]])
        self.assertEqual(payload["max_parallel"], 2)

        path = self.root / "items.json"
        path.write_text(json.dumps(items), encoding="utf-8")
        code, payload = self.run_cli("plan", "--items", str(path), "--max-parallel", "3")
        self.assertEqual(payload["waves"], [["1", "2", "3"]])
        code, payload = self.run_cli("plan", "--items", str(path))
        self.assertEqual(payload["max_parallel"], 1)

    def test_plan_exit_codes(self) -> None:
        human = [{"id": 1, "paths": ["a"], "risk": "R2"}, {"id": 2, "paths": ["b"]}]
        code, payload = self.run_cli("plan", "--items", "-", stdin=json.dumps(human))
        self.assertEqual((code, payload["decision"]), (3, "NEEDS_HUMAN"))
        self.assertEqual(payload["waves"], [["2"]])
        code, payload = self.run_cli(
            "plan", "--items", "-", stdin=json.dumps([{"id": 1, "depends_on": [1]}])
        )
        self.assertEqual((code, payload["decision"]), (2, "UNAVAILABLE"))
        code, payload = self.run_cli("plan", "--items", "-", stdin="not json")
        self.assertEqual(code, 2)
        code, payload = self.run_cli("plan", "--items", str(self.root / "missing.json"))
        self.assertEqual(code, 2)
        code, payload = self.run_cli(
            "plan", "--items", "-", "--project", "nope", stdin=json.dumps([{"id": 1, "paths": ["a"]}])
        )
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
