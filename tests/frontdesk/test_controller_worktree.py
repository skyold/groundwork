#!/usr/bin/env python3
"""The CLI keeps a claim whose worktree creation left a pending intent."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

from groundwork.control_plane import ClaimRecord, ControlPlaneError

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / ".agents" / "skills" / "deliver-change" / "scripts" / "frontdesk.py"


def load_cli():
    spec = importlib.util.spec_from_file_location("frontdesk_cli_under_test", CLI)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(module)
    return module


@dataclass
class Facts:
    path: str | None = None
    pending_create: bool = False


class FakeStore:
    def __init__(self, facts: Facts) -> None:
        self.facts = facts
        self.released: list[str] = []

    def worktree_facts(self, claim_id: str) -> Facts:
        return self.facts

    def release_claim(self, claim_id: str, *, run_id: str, reason: str) -> None:
        self.released.append(claim_id)


class Result:
    claim = ClaimRecord(
        id="c1",
        work_item_id="w",
        run_id="frontdesk:dsh:T-1",
        base_sha="a" * 40,
        branch="dsh/1-x",
        worktree="/tmp/wt/x",
        state="active",
        lease_expires_at="2999-01-01T00:00:00+00:00",
    )


class ControllerWorktreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cli = load_cli()

    def run_failure(self, facts: Facts) -> tuple[str | None, FakeStore]:
        store = FakeStore(facts)

        class Manager:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            def create(self, claim_id: str) -> None:
                facts.pending_create = pending_after
                raise ControlPlaneError("git worktree add failed")

        pending_after = facts.pending_create
        facts.pending_create = False
        with mock.patch.object(self.cli, "WorktreeManager", Manager):
            error = self.cli.ensure_controller_worktree(
                store, Result(), Path("/tmp"), Path("/tmp")
            )
        return error, store

    def test_clean_failure_releases_the_claim(self) -> None:
        error, store = self.run_failure(Facts())
        self.assertIn("released", error or "")
        self.assertEqual(store.released, ["c1"])

    def test_pending_creation_keeps_the_claim(self) -> None:
        error, store = self.run_failure(Facts(pending_create=True))
        self.assertIn("stays active", error or "")
        self.assertEqual(store.released, [])


if __name__ == "__main__":
    unittest.main()
