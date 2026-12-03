#!/usr/bin/env python3
"""Unit tests for the deterministic ready-for-agent admission report."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPT = REPO_ROOT / ".agents/skills/deliver-change/scripts/intake_readiness.py"

CHECK_IDS = (
    "contract-complete",
    "envelope-declared",
    "acceptance-observable",
    "intake-checklist",
    "dependencies-declared",
    "risk-classified",
    "risk-confirmed",
    "baseline-available",
    "no-duplicate-or-claim",
    "budget-and-stops",
    "no-privileged-side-effects",
)

DEFAULT_SECTIONS: tuple[tuple[str, str], ...] = (
    ("变更类型", "开发工具、CI 或运维"),
    ("建议优先级", "P2 - 计划内正常工作"),
    ("问题与证据", "当前缺少确定性准入入口，人工比对 Issue 与 PR 状态。"),
    ("范围", "新增只读准入评估器与单元测试。"),
    ("非目标", "不实现状态库、Claim 写入、worktree 编排或调度器。"),
    ("风险等级", "R1 - 常规"),
    ("影响范围", "- [x] 构建、CI、运维或部署"),
    (
        "依赖、阻断与重复检查",
        "Parent requirement: 独立 Change Issue（无父 Requirement）\n"
        "Delegation Envelope: v1 内联；risk_ceiling=R1；writes=本仓库脚本与 manifest\n"
        "Depends on: 无\nDuplicate search: 无\nBlocking decisions/gates: 无",
    ),
    ("数据、工具与权限边界", "只读读取仓库与 gh；禁止任何 GitHub 写操作。"),
    (
        "验收标准与 oracle",
        "- [ ] 缺字段时退出码为 1 并列出缺失段落。\n"
        "- [ ] R2 未确认时判为 NEEDS_HUMAN 并指出所需决定。",
    ),
    ("验证计划", "运行单元测试与本地 R1 回执。"),
    ("自动化预算与升级条件", "最多 2 个修复轮次；超预算升级给工程师。"),
    ("决策与 ADR 影响", "无新增决策与 ADR。"),
    ("安全、回滚与停止条件", "只读；单提交可回滚；本地验证不可用时停止。"),
    (
        "Intake 完整性",
        "- [x] 原始需求、期望结果、范围和非目标已保留并区分。\n"
        "- [x] 验收 oracle 不依赖拟采用的实现自证。\n"
        "- [x] 已搜索重复 Issue、活动分支和开放 PR。\n"
        "- [x] 所有推断、开放决定和需人工批准事项已显式标出。",
    ),
)


DEPENDENCIES_R3 = (
    "Parent requirement: 独立 Change Issue（无父 Requirement）\n"
    "Delegation Envelope: v1 内联；risk_ceiling=R3；writes=本仓库脚本与 manifest\n"
    "Depends on: 无\nDuplicate search: 无\nBlocking decisions/gates: 无"
)

DEPENDENCIES_R2 = (
    "Parent requirement: 独立 Change Issue（无父 Requirement）\n"
    "Delegation Envelope: v1 内联；risk_ceiling=R2；writes=本仓库脚本与 manifest\n"
    "Depends on: 无\nDuplicate search: 无\nBlocking decisions/gates: 无"
)


def make_body(**overrides: str | None) -> str:
    sections = dict(DEFAULT_SECTIONS)
    for name, value in overrides.items():
        if value is None:
            sections.pop(name, None)
        else:
            sections[name] = value
    parts = [f"### {name}\n\n{value}\n" for name, value in sections.items()]
    return "\n".join(parts)


def make_issue(**overrides) -> dict:
    issue = {
        "number": 101,
        "title": "示例变更",
        "state": "OPEN",
        "body": make_body(),
        "labels": [],
        "url": "https://example.invalid/issues/101",
    }
    issue.update(overrides)
    return issue


class AdmissionReportTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def write_json(self, name: str, payload) -> str:
        path = self.directory / name
        if isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return str(path)

    def run_report(self, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPT),
                *arguments,
                "--repo-root",
                str(REPO_ROOT),
            ],
            check=False,
            capture_output=True,
            text=True,
        )

    def run_json(self, *arguments: str) -> tuple[int, dict]:
        completed = self.run_report(*arguments, "--json")
        self.assertIn(completed.stdout.strip()[:1], "{", completed.stderr)
        return completed.returncode, json.loads(completed.stdout)

    def test_complete_r1_issue_is_admissible(self) -> None:
        issue = self.write_json("issue.json", make_issue())
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 0)
        self.assertEqual(payload["verdict"], "ADMISSIBLE")
        self.assertIsNone(payload["decision_needed"])
        self.assertEqual([check["id"] for check in payload["checks"]], list(CHECK_IDS))
        self.assertTrue(all(check["verdict"] == "pass" for check in payload["checks"]))

    def test_missing_section_fails_closed(self) -> None:
        issue = self.write_json(
            "issue.json", make_issue(body=make_body(**{"验收标准与 oracle": None}))
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NOT_ADMISSIBLE")
        contract = self.find(payload, "contract-complete")
        self.assertEqual(contract["verdict"], "fail")
        self.assertIn("验收标准与 oracle", contract["evidence"])

    def test_placeholder_text_counts_as_missing(self) -> None:
        issue = self.write_json(
            "issue.json", make_issue(body=make_body(**{"范围": "范围内……"}))
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NOT_ADMISSIBLE")
        self.assertIn("范围", self.find(payload, "contract-complete")["evidence"])

    def test_r2_without_confirmation_needs_human(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(body=make_body(**{"风险等级": "R2 - 敏感", "依赖、阻断与重复检查": DEPENDENCIES_R2})),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        self.assertIn("风险等级需要人工确认", payload["decision_needed"])
        self.assertEqual(self.find(payload, "risk-confirmed")["verdict"], "unknown")

    def test_r2_with_named_confirmation_is_admissible(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(body=make_body(**{"风险等级": "R2 - 敏感", "依赖、阻断与重复检查": DEPENDENCIES_R2})),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json(
            "--issue-json", issue, "--refs-json", refs,
            "--risk-approved-by", "engineer",
        )
        self.assertEqual(code, 0)
        self.assertEqual(payload["verdict"], "ADMISSIBLE")

    def test_unparsable_risk_fails_closed(self) -> None:
        issue = self.write_json(
            "issue.json", make_issue(body=make_body(**{"风险等级": "严重"}))
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NOT_ADMISSIBLE")
        self.assertEqual(self.find(payload, "risk-classified")["verdict"], "fail")

    def test_open_pull_claim_blocks_admission(self) -> None:
        issue = self.write_json("issue.json", make_issue())
        refs = self.write_json(
            "refs.json",
            {
                "pulls": [{"number": 9, "headRefName": "codex/101-intake", "title": "x"}],
                "issues": [],
            },
        )
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NOT_ADMISSIBLE")
        claim = self.find(payload, "no-duplicate-or-claim")
        self.assertEqual(claim["verdict"], "fail")
        self.assertIn("codex/101-intake", claim["evidence"])

    def test_open_pull_claim_is_agent_neutral(self) -> None:
        issue = self.write_json("issue.json", make_issue())
        for branch in ("claude/101-intake", "dsh/101-intake", "some-new-agent/101-x"):
            with self.subTest(branch=branch):
                refs = self.write_json(
                    "refs.json",
                    {
                        "pulls": [{"number": 9, "headRefName": branch, "title": "x"}],
                        "issues": [],
                    },
                )
                code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
                self.assertEqual(code, 1)
                claim = self.find(payload, "no-duplicate-or-claim")
                self.assertEqual(claim["verdict"], "fail")
                self.assertIn(branch, claim["evidence"])

    def test_other_issue_branches_are_not_claims(self) -> None:
        issue = self.write_json("issue.json", make_issue())
        for branch in (
            "claude/1010-other",
            "claude/10-other",
            "claude/101",
            "101-intake",
            "claude/x/101-nested",
        ):
            with self.subTest(branch=branch):
                refs = self.write_json(
                    "refs.json",
                    {
                        "pulls": [{"number": 9, "headRefName": branch, "title": "x"}],
                        "issues": [],
                    },
                )
                _, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
                claim = self.find(payload, "no-duplicate-or-claim")
                self.assertNotEqual(claim["verdict"], "fail")

    def test_duplicate_open_issue_blocks_admission(self) -> None:
        issue = self.write_json("issue.json", make_issue())
        refs = self.write_json(
            "refs.json",
            {
                "pulls": [],
                "issues": [{"number": 77, "title": " 示例变更 ", "labels": [], "body": ""}],
            },
        )
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NOT_ADMISSIBLE")
        self.assertIn("77", self.find(payload, "no-duplicate-or-claim")["evidence"])

    def test_missing_refs_snapshot_is_unknown(self) -> None:
        issue = self.write_json("issue.json", make_issue())
        code, payload = self.run_json("--issue-json", issue)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        self.assertEqual(self.find(payload, "no-duplicate-or-claim")["verdict"], "unknown")

    def test_placeholder_approver_does_not_confirm_risk(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(body=make_body(**{"风险等级": "R2 - 敏感", "依赖、阻断与重复检查": DEPENDENCIES_R2})),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        for approver in ("待定", "   ", "codex", "dsh-agent"):
            code, payload = self.run_json(
                "--issue-json", issue, "--refs-json", refs,
                "--risk-approved-by", approver,
            )
            self.assertEqual(code, 1, approver)
            self.assertEqual(payload["verdict"], "NEEDS_HUMAN", approver)
            self.assertEqual(self.find(payload, "risk-confirmed")["verdict"], "unknown", approver)

    def test_negated_blocking_line_is_not_absence(self) -> None:
        section = DEPENDENCIES_R2.replace(
            "Blocking decisions/gates: 无", "Blocking decisions/gates: 无法依赖 #12"
        )
        issue = self.write_json(
            "issue.json",
            make_issue(body=make_body(**{"风险等级": "R2 - 敏感", "依赖、阻断与重复检查": section})),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json(
            "--issue-json", issue, "--refs-json", refs,
            "--risk-approved-by", "engineer",
        )
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        self.assertEqual(self.find(payload, "dependencies-declared")["verdict"], "unknown")

    def test_incomplete_refs_snapshot_is_unavailable(self) -> None:
        issue = self.write_json("issue.json", make_issue())
        for payload in (
            {"pulls": []},
            {"pulls": [], "issues": {}},
            {"pulls": [], "issues": [1]},
        ):
            refs = self.write_json("refs.json", payload)
            code, result = self.run_json("--issue-json", issue, "--refs-json", refs)
            self.assertEqual(code, 2)
            self.assertEqual(result["verdict"], "UNAVAILABLE")
            self.assertIn("refs.json", result["error"])

    def test_unrelated_claim_label_does_not_block_admission(self) -> None:
        issue = self.write_json("issue.json", make_issue())
        refs = self.write_json(
            "refs.json",
            {"pulls": [], "issues": [{"number": 55, "title": "无关变更", "labels": ["claimed"], "body": ""}]},
        )
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["verdict"], "ADMISSIBLE")
        check = self.find(payload, "no-duplicate-or-claim")
        self.assertEqual(check["verdict"], "pass")
        self.assertIn("#55", check["evidence"])

    def test_claim_labelled_issue_referencing_this_issue_needs_human(self) -> None:
        issue = self.write_json("issue.json", make_issue())
        refs = self.write_json(
            "refs.json",
            {
                "pulls": [],
                "issues": [
                    {"number": 55, "title": "相关变更", "labels": ["wip"], "body": "依赖 #101"}
                ],
            },
        )
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        check = self.find(payload, "no-duplicate-or-claim")
        self.assertEqual(check["verdict"], "unknown")
        self.assertIn("#55", check["evidence"])

    def test_standalone_claims_with_identical_parent_text_are_not_related(self) -> None:
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        import intake_readiness

        issue = make_issue()
        self.assertEqual(
            intake_readiness.parent_reference(issue["body"]),
            "独立 Change Issue（无父 Requirement）",
        )
        self.assertFalse(
            intake_readiness.is_related_claim({"number": 55, "body": make_body()}, issue)
        )
        other = {"number": 55, "body": "Parent requirement: 独立治理 Change Issue（用户直接指示）"}
        self.assertFalse(intake_readiness.is_related_claim(other, issue))

    def test_parent_issue_references_match_across_writing_styles(self) -> None:
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        import intake_readiness

        issue = make_issue(body=make_body(**{"依赖、阻断与重复检查": self.parent_section("#12 G1 只读切片")}))
        other = {
            "number": 55,
            "body": make_body(**{"依赖、阻断与重复检查": self.parent_section("Requirement #12（G1 只读切片）")}),
        }
        self.assertTrue(intake_readiness.is_related_claim(other, issue))
        different = {
            "number": 56,
            "body": make_body(**{"依赖、阻断与重复检查": self.parent_section("#14 其他需求")}),
        }
        self.assertFalse(intake_readiness.is_related_claim(different, issue))

    def test_related_parent_claim_needs_human(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(body=make_body(**{"依赖、阻断与重复检查": self.parent_section("#12 G1 只读切片")})),
        )
        refs = self.write_json(
            "refs.json",
            {
                "pulls": [],
                "issues": [
                    {
                        "number": 55,
                        "title": "同父需求变更",
                        "labels": ["in-progress"],
                        "body": make_body(**{"依赖、阻断与重复检查": self.parent_section("Requirement #12（G1 只读切片）")}),
                    }
                ],
            },
        )
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        check = self.find(payload, "no-duplicate-or-claim")
        self.assertEqual(check["verdict"], "unknown")
        self.assertIn("#55", check["evidence"])

    def test_privileged_synonym_mentioned_but_uncovered_needs_human(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(body=make_body(**{"范围": "需要调用提币接口做只读核对。"})),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        check = self.find(payload, "no-privileged-side-effects")
        self.assertEqual(check["verdict"], "unknown")
        self.assertIn("提币", check["evidence"])

    def test_privileged_synonym_forbidden_in_boundary_passes(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(
                body=make_body(
                    **{
                        "范围": "需要调用提币接口做只读核对。",
                        "数据、工具与权限边界": "只读；禁止提币、转账与真实资金操作。",
                    }
                )
            ),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 0)
        self.assertEqual(payload["verdict"], "ADMISSIBLE")

    def test_missing_envelope_needs_human(self) -> None:
        body = make_body().replace(
            "Delegation Envelope: v1 内联；risk_ceiling=R1；writes=本仓库脚本与 manifest\n",
            "",
        )
        issue = self.write_json("issue.json", make_issue(body=body))
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        self.assertEqual(self.find(payload, "envelope-declared")["verdict"], "unknown")
        self.assertIn("Delegation Envelope", self.find(payload, "envelope-declared")["evidence"])

    def test_parent_requirement_without_reference_needs_human(self) -> None:
        body = make_body().replace(
            "Parent requirement: 独立 Change Issue（无父 Requirement）",
            "Parent requirement: 见路线图",
        )
        issue = self.write_json("issue.json", make_issue(body=body))
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        self.assertEqual(self.find(payload, "envelope-declared")["verdict"], "unknown")

    def test_unchecked_intake_box_fails(self) -> None:
        checklist = "- [x] 原始需求、期望结果、范围和非目标已保留并区分。\n- [ ] 其他项。"
        issue = self.write_json(
            "issue.json", make_issue(body=make_body(**{"Intake 完整性": checklist}))
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(self.find(payload, "intake-checklist")["verdict"], "fail")

    def test_privileged_terms_without_boundary_needs_human(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(
                body=make_body(
                    **{
                        "问题与证据": "需要一个可处理真实资金的入口，人工比对状态。",
                        "数据、工具与权限边界": "允许读取仓库。",
                    }
                )
            ),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        self.assertEqual(
            self.find(payload, "no-privileged-side-effects")["verdict"], "unknown"
        )

    def test_envelope_risk_ceiling_is_enforced(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(
                body=make_body(
                    **{
                        "风险等级": "R2 - 敏感",
                        "依赖、阻断与重复检查": DEFAULT_SECTIONS[7][1],
                    }
                )
            ),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json(
            "--issue-json", issue, "--refs-json", refs,
            "--risk-approved-by", "engineer",
        )
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NOT_ADMISSIBLE")
        envelope = self.find(payload, "envelope-declared")
        self.assertEqual(envelope["verdict"], "fail")
        self.assertIn("risk_ceiling=R1", envelope["evidence"])

    def test_boundary_that_allows_privileged_term_fails(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(
                body=make_body(
                    **{
                        "问题与证据": "需要一个可处理真实资金、可用于生产部署的入口。",
                        "数据、工具与权限边界": "禁止读取真实凭证；允许生产部署。",
                    }
                )
            ),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NOT_ADMISSIBLE")
        check = self.find(payload, "no-privileged-side-effects")
        self.assertEqual(check["verdict"], "fail")
        self.assertIn("生产部署", check["evidence"])

    def test_own_claim_label_blocks_admission(self) -> None:
        issue = self.write_json("issue.json", make_issue(labels=["claimed"]))
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(self.find(payload, "no-duplicate-or-claim")["verdict"], "fail")

    def test_missing_depends_line_needs_human(self) -> None:
        section = DEFAULT_SECTIONS[7][1].replace("Depends on: 无\n", "")
        issue = self.write_json(
            "issue.json", make_issue(body=make_body(**{"依赖、阻断与重复检查": section}))
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        self.assertEqual(
            self.find(payload, "dependencies-declared")["verdict"], "unknown"
        )

    def test_unavailable_payload_has_stable_keys(self) -> None:
        missing = str(self.directory / "absent.json")
        code, payload = self.run_json("--issue-json", missing)
        self.assertEqual(code, 2)
        self.assertEqual(
            sorted(payload),
            [
                "checks",
                "decision_needed",
                "error",
                "exit_code",
                "issue",
                "schema_version",
                "verdict",
            ],
        )
        self.assertEqual(payload["checks"], [])
        self.assertIsNone(payload["issue"])

    def test_missing_input_file_is_unavailable(self) -> None:
        missing = str(self.directory / "absent.json")
        code, payload = self.run_json("--issue-json", missing)
        self.assertEqual(code, 2)
        self.assertEqual(payload["verdict"], "UNAVAILABLE")
        self.assertEqual(payload["exit_code"], 2)

    def test_corrupt_json_is_unavailable(self) -> None:
        path = self.write_json("broken.json", "{ not json")
        completed = self.run_report("--issue-json", path)
        self.assertEqual(completed.returncode, 2)
        self.assertIn("UNAVAILABLE", completed.stderr)
        self.assertNotIn("ADMISSIBLE", completed.stdout)

    def test_human_output_names_the_single_decision(self) -> None:
        issue = self.write_json(
            "issue.json", make_issue(body=make_body(**{"风险等级": "R3 - 实盘关键", "依赖、阻断与重复检查": DEPENDENCIES_R3}))
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        completed = self.run_report("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(completed.returncode, 1)
        self.assertIn("verdict: NEEDS_HUMAN", completed.stdout)
        self.assertIn("需要的人工决定:", completed.stdout)
        self.assertNotIn("verdict: ADMISSIBLE", completed.stdout)

    def test_check_ids_and_fields_are_stable(self) -> None:
        issue = self.write_json("issue.json", make_issue())
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        _, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(
            sorted(payload),
            ["checks", "decision_needed", "exit_code", "issue", "schema_version", "verdict"],
        )
        for check in payload["checks"]:
            self.assertEqual(sorted(check), ["evidence", "id", "statement", "verdict"])
            self.assertIn(check["verdict"], ("pass", "fail", "unknown"))

    def test_conflicting_boundary_clauses_fail(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(
                body=make_body(
                    **{
                        "问题与证据": "本变更涉及生产部署能力的评估。",
                        "数据、工具与权限边界": "禁止生产部署；允许生产部署。",
                    }
                )
            ),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NOT_ADMISSIBLE")
        check = self.find(payload, "no-privileged-side-effects")
        self.assertEqual(check["verdict"], "fail")
        self.assertIn("并存", check["evidence"])

    def parent_section(self, parent: str) -> str:
        return DEFAULT_SECTIONS[7][1].replace(
            "Parent requirement: 独立 Change Issue（无父 Requirement）",
            "Parent requirement: " + parent,
        )

    def depends_section(self, depends: str) -> str:
        return DEFAULT_SECTIONS[7][1].replace("Depends on: 无", f"Depends on: {depends}")

    def test_depends_on_none_phrase_with_context_passes(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(body=make_body(**{"依赖、阻断与重复检查": self.depends_section("无阻塞依赖；gh 已认证")})),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 0, payload)
        self.assertEqual(self.find(payload, "dependencies-declared")["verdict"], "pass")

    def test_depends_on_none_with_trailing_dependency_needs_human(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(body=make_body(**{"依赖、阻断与重复检查": self.depends_section("无；仍依赖 #12")})),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(
            self.find(payload, "dependencies-declared")["verdict"], "unknown"
        )

    def test_online_issue_snapshot_keeps_body_for_claim_matching(self) -> None:
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        import intake_readiness

        self.assertIn("body", intake_readiness.ONLINE_ISSUE_FIELDS.split(","))
        online = intake_readiness.normalize_issue(
            {"number": 55, "title": "相关变更", "labels": ["wip"], "body": "依赖 #101"}
        )
        self.assertEqual(online["body"], "依赖 #101")
        issue = {"number": 101, "body": make_body()}
        self.assertTrue(intake_readiness.is_related_claim(online, issue))

    def test_privileged_categories_require_boundary_coverage(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(body=make_body(**{"范围": "评估导出数据与 GitHub 写入的影响。"})),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        check = self.find(payload, "no-privileged-side-effects")
        self.assertEqual(check["verdict"], "unknown")
        self.assertIn("数据导出", check["evidence"])
        self.assertIn("外部写入", check["evidence"])

    def test_privileged_categories_forbidden_in_boundary_pass(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(
                body=make_body(
                    **{
                        "范围": "评估导出数据、GitHub 写入与强制推送风险。",
                        "数据、工具与权限边界": "只读；禁止数据导出、GitHub 写入与强制推送。",
                    }
                )
            ),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["verdict"], "ADMISSIBLE")
        self.assertEqual(
            self.find(payload, "no-privileged-side-effects")["verdict"], "pass"
        )

    def test_privileged_category_allowed_in_boundary_fails(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(
                body=make_body(
                    **{
                        "范围": "需要导出数据供外部核对。",
                        "数据、工具与权限边界": "允许数据导出。",
                    }
                )
            ),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload["verdict"], "NOT_ADMISSIBLE")
        check = self.find(payload, "no-privileged-side-effects")
        self.assertEqual(check["verdict"], "fail")
        self.assertIn("数据导出", check["evidence"])

    def test_missing_issue_number_is_unavailable(self) -> None:
        issue = self.write_json("issue.json", make_issue(number=None))
        code, payload = self.run_json("--issue-json", issue)
        self.assertEqual(code, 2)
        self.assertEqual(payload["verdict"], "UNAVAILABLE")
        self.assertIn("number", payload["error"])
        self.assertEqual(payload["checks"], [])

    def test_malformed_issue_labels_is_unavailable(self) -> None:
        issue = self.write_json("issue.json", make_issue(labels="claimed"))
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 2)
        self.assertEqual(payload["verdict"], "UNAVAILABLE")
        self.assertIn("labels", payload["error"])

    def test_unresolved_standalone_parent_needs_human(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(body=make_body(**{"依赖、阻断与重复检查": self.parent_section("尚未确认是否独立")})),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        check = self.find(payload, "envelope-declared")
        self.assertEqual(check["verdict"], "unknown")
        self.assertIn("缺少可核对引用", check["statement"])

    def test_standalone_parent_still_satisfies_envelope(self) -> None:
        issue = self.write_json("issue.json", make_issue())
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 0, payload)
        self.assertEqual(self.find(payload, "envelope-declared")["verdict"], "pass")

    def test_claim_snapshot_without_body_is_unavailable(self) -> None:
        issue = self.write_json("issue.json", make_issue())
        refs = self.write_json(
            "refs.json",
            {"pulls": [], "issues": [{"number": 55, "title": "相关变更", "labels": ["claimed"]}]},
        )
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 2)
        self.assertEqual(payload["verdict"], "UNAVAILABLE")
        self.assertIn("body", payload["error"])

    def test_online_snapshot_truncation_is_unavailable(self) -> None:
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        import types

        import intake_readiness

        limit = intake_readiness.ONLINE_SNAPSHOT_LIMIT
        self.assertGreater(limit, 200)
        original = intake_readiness.gh_json
        intake_readiness.gh_json = lambda command, repo: [
            {"number": index, "headRefName": "codex/1-x", "title": "t"}
            for index in range(limit)
        ]
        self.addCleanup(setattr, intake_readiness, "gh_json", original)
        args = types.SimpleNamespace(refs_json=None, issue_json=None, repo=None)
        with self.assertRaises(intake_readiness.Unavailable) as raised:
            intake_readiness.load_refs(args)
        self.assertIn("上限", str(raised.exception))

    def test_malformed_refs_issue_is_unavailable(self) -> None:
        issue = self.write_json("issue.json", make_issue())
        refs = self.write_json(
            "refs.json",
            {
                "pulls": [],
                "issues": [
                    {"number": 55, "title": "相关变更", "labels": ["wip"], "body": 42}
                ],
            },
        )
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 2)
        self.assertEqual(payload["verdict"], "UNAVAILABLE")
        self.assertIn("body", payload["error"])

    def test_budget_without_numeric_cap_needs_human(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(
                body=make_body(**{"自动化预算与升级条件": "由工程师负责预算，超支时停止。"})
            ),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        check = self.find(payload, "budget-and-stops")
        self.assertEqual(check["verdict"], "unknown")
        self.assertIn("数值型上限", check["evidence"])

    def test_budget_without_stop_condition_needs_human(self) -> None:
        issue = self.write_json(
            "issue.json",
            make_issue(body=make_body(**{"自动化预算与升级条件": "最多 2 个修复轮次。"})),
        )
        refs = self.write_json("refs.json", {"pulls": [], "issues": []})
        code, payload = self.run_json("--issue-json", issue, "--refs-json", refs)
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload["verdict"], "NEEDS_HUMAN")
        check = self.find(payload, "budget-and-stops")
        self.assertEqual(check["verdict"], "unknown")
        self.assertIn("停止或升级条件", check["evidence"])

    @staticmethod
    def find(payload: dict, check_id: str) -> dict:
        for check in payload["checks"]:
            if check["id"] == check_id:
                return check
        raise AssertionError(f"missing check {check_id}")


if __name__ == "__main__":
    unittest.main()
