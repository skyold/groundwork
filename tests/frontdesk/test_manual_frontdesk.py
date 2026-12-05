#!/usr/bin/env python3
"""Runs the shell reference front desk against the gate fixture (W3b).

`manual_frontdesk.sh` is the smallest dispatcher that uses the generic
interface; this test proves admit -> work -> gate -> settle needs nothing from
any particular front desk.
"""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import sys
import unittest
from pathlib import Path

from tests.frontdesk.gate_support import CLI, PR_NUMBER, GateCliFixture

SCRIPT = Path(__file__).resolve().parent / "manual_frontdesk.sh"

FAKEHUB = '''#!{python}
"""Stands in for the hosting side: open a Draft PR, or merge it as the human."""
import json, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path
origin, fakegh, number = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
action = sys.argv[4]
state = fakegh / "pr.json"
if action == "open":
    branch, head = sys.argv[5], sys.argv[6]
    subprocess.run(["git", "-C", str(origin), "update-ref", "refs/pull/%s/head" % number, head],
                   check=True)
    state.write_text(json.dumps({{
        "number": int(number),
        "url": "https://github.invalid/example/repo/pull/%s" % number,
        "state": "OPEN", "isDraft": True, "headRefName": branch, "headRefOid": head,
        "body": "Manual front desk delivery.\\n\\nRefs #12\\n",
        "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "isCrossRepository": False}}), encoding="utf-8")
elif action == "merge":
    data = json.loads(state.read_text(encoding="utf-8"))
    data["state"] = "MERGED"
    state.write_text(json.dumps(data), encoding="utf-8")
'''


@unittest.skipIf(shutil.which("sh") is None, "POSIX sh is required")
class ManualFrontdeskTests(GateCliFixture):
    def test_reference_flow(self) -> None:
        hub = self.root / "fakehub.py"
        hub.write_text(FAKEHUB.format(python=sys.executable), encoding="utf-8")
        hub.chmod(hub.stat().st_mode | stat.S_IXUSR)
        prefix = f"{hub} {self.origin} {self.fakegh} {PR_NUMBER}"
        environment = self.environment()
        environment.update(
            FRONTDESK_CLI=str(CLI),
            TARGET_REPO=str(self.target),
            WORK_REPO=str(self.origin),
            ISSUE="12",
            TICKET="M-1",
            PR=str(PR_NUMBER),
            GH_REPO="example/repo",
            OPEN_DRAFT_PR=f"{prefix} open",
            HUMAN_MERGE=f"{prefix} merge",
        )
        # The script runs python3 from PATH; make that the interpreter running
        # these tests so the groundwork package's Python version applies.
        shim = self.bin / "python3"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
        process = subprocess.run(
            ["sh", str(SCRIPT)],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
            env=environment,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(
            process.stdout.splitlines(),
            ["admit 0 ADMITTED", "gate 0 PASSED", "settle 0 SETTLED"],
        )
        self.assertEqual(len(self.comments()), 1)
        self.assertEqual(
            [(line["command"], line["decision"], line["frontdesk"]) for line in self.northstar()],
            [("gate", "PASSED", "manual"), ("settle", "SETTLED", "manual")],
        )
        _, status = self.cli("status", "--active")
        self.assertEqual(status["admissions"], [])
        branch = json.loads((self.fakegh / "pr.json").read_text("utf-8"))["headRefName"]
        self.assertEqual(branch, "manual/12-fix-the-readme-typo")


if __name__ == "__main__":
    unittest.main()
