#!/usr/bin/env python3
"""Deterministic ready-for-agent admission report for a Change Issue.

Implements the eight admission conditions of doc/08 section 2 as read-only
checks.
The tool never writes to GitHub, never sets labels or comments, and never
turns an unconfirmed R2/R3 risk gate into a pass.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


ADMISSIBLE = "ADMISSIBLE"
NOT_ADMISSIBLE = "NOT_ADMISSIBLE"
NEEDS_HUMAN = "NEEDS_HUMAN"
UNAVAILABLE = "UNAVAILABLE"

PASS = "pass"
FAIL = "fail"
UNKNOWN = "unknown"

EXIT_ADMISSIBLE = 0
EXIT_NOT_ADMISSIBLE = 1
EXIT_UNAVAILABLE = 2

REQUIRED_SECTIONS = (
    "变更类型",
    "建议优先级",
    "问题与证据",
    "范围",
    "非目标",
    "风险等级",
    "影响范围",
    "依赖、阻断与重复检查",
    "数据、工具与权限边界",
    "验收标准与 oracle",
    "验证计划",
    "自动化预算与升级条件",
    "决策与 ADR 影响",
    "安全、回滚与停止条件",
    "Intake 完整性",
)
RISK_LEVELS = ("R0", "R1", "R2", "R3")
CLAIM_LABELS = ("claimed", "in-progress", "wip")
PRIVILEGED_TERMS = (
    "真实资金",
    "实盘",
    "生产部署",
    "真实凭证",
    "下单",
    "转账",
    "提币",
    "划转",
    "提现",
    "真实交易",
    "数据导出",
    "外部写入",
    "破坏性操作",
)
PRIVILEGED_SYNONYMS = {
    "真实资金": ("真实资金", "真实交易资金", "真实交易"),
    "实盘": ("实盘",),
    "生产部署": ("生产部署", "生产迁移", "部署"),
    "真实凭证": ("真实凭证", "真实交易密钥", "密钥", "凭证", "凭据", "令牌"),
    "下单": ("下单", "订单", "委托"),
    "转账": ("转账", "划转"),
    "提币": ("提币", "提现"),
    "划转": ("划转", "转账"),
    "提现": ("提现", "提币"),
    "真实交易": ("真实交易", "真实交易资金"),
    "数据导出": ("数据导出", "导出数据", "批量导出", "数据外发", "导出"),
    "外部写入": (
        "外部写入",
        "GitHub 写入",
        "GitHub写入",
        "GitHub 写操作",
        "GitHub写操作",
        "写入 GitHub",
        "远程写入",
        "跨仓库写入",
    ),
    "破坏性操作": (
        "破坏性",
        "强制推送",
        "重写历史",
        "删除仓库",
        "删除分支",
        "清空数据",
        "覆盖历史",
        "重置分支",
    ),
}
APPROVER_PLACEHOLDERS = (
    "",
    "-",
    "—",
    "n/a",
    "na",
    "none",
    "null",
    "tbd",
    "todo",
    "待定",
    "待确认",
    "待补",
    "未知",
    "无",
    "无确认人",
    "……",
)
APPROVER_NON_HUMAN_MARKERS = ("agent", "ai", "codex", "deepseek", "gpt", "dsh", "claude", "bot")
NONE_FIRST_CLAUSE = re.compile(
    r"^无(?:[ \t]*(?:阻塞依赖|阻断|待确认决定|待决事项|活动\s*Claim|重复|依赖项?))*[ \t]*$"
)
NONE_TAIL_MARKERS = re.compile(r"#|仍|但|另|还需|待|依赖\s*#")
PROHIBITION_RE = re.compile(
    r"不得|禁止|不允许|不能|严禁|不可|不涉及"
    r"|无[ \t]*(?=真实|实盘|生产|部署|凭证|密钥|下单|订单|资金)"
)
ALLOW_WORDS = ("允许", "可以", "可", "需要", "涉及")
ONLINE_ISSUE_FIELDS = "number,title,labels,body,state"
ONLINE_SNAPSHOT_LIMIT = 1000

SECTION_HEADING = re.compile(r"^###\s+(.+?)\s*$", re.MULTILINE)
CHECKBOX = re.compile(r"^\s*-\s*\[(?P<mark>[ xX])\]\s*(?P<text>.+?)\s*$", re.MULTILINE)
RISK_TOKEN = re.compile(r"\bR([0-3])\b")
RISK_CEILING = re.compile(r"risk_ceiling\s*[=:：]\s*(R[0-3])", re.IGNORECASE)
DEPENDS_LINE = re.compile(r"(?m)^\s*Depends on\s*[:：]\s*(.+)$")
CLAUSE_SPLIT = re.compile(r"[；;。\n]")
BUDGET_NUMERIC = re.compile(
    r"(?:最多|不超过|上限|至多|≤|<=)\s*\d+"
    r"|\d+\s*(?:个)?\s*(?:轮|次|分支|PR|分钟|小时|token|Tokens|元|调用)"
)
STOP_CONDITION = re.compile(r"停止|升级|中止|阻断|转人工|人工介入|上报")
PLACEHOLDER = "……"
BLOCKING_LINE = re.compile(r"(?m)^\s*Blocking decisions/gates\s*[:：]\s*(.+)$")
PARENT_LINE = re.compile(r"(?m)^\s*Parent requirement\s*[:：]\s*(.+)$")
ISSUE_REFERENCE = re.compile(r"#(\d+)\b")
ENVELOPE_LINE = re.compile(r"(?m)^\s*Delegation Envelope\s*[:：]\s*(.+)$")
STANDALONE_MARKERS = ("独立", "standalone")
VERIFY_ENTRY = ".agents/skills/deliver-change/scripts/verify_repo.py"


class Unavailable(Exception):
    """Input or read-only source could not be consulted."""


@dataclass(frozen=True)
class Check:
    id: str
    verdict: str
    statement: str
    evidence: str

    def as_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "verdict": self.verdict,
            "statement": self.statement,
            "evidence": self.evidence,
        }


def parse_sections(body: str) -> dict[str, str]:
    sections: dict[str, str] = {}
    matches = list(SECTION_HEADING.finditer(body))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        sections[match.group(1).strip()] = body[match.end() : end].strip()
    return sections


def is_empty(text: str) -> bool:
    stripped = text.strip()
    return not stripped or PLACEHOLDER in stripped


def check_contract(sections: dict[str, str]) -> Check:
    missing = [name for name in REQUIRED_SECTIONS if is_empty(sections.get(name, ""))]
    if missing:
        return Check(
            "contract-complete",
            FAIL,
            "合同段落不完整",
            "缺失或仍为占位文本: " + ", ".join(missing),
        )
    return Check(
        "contract-complete",
        PASS,
        "合同段落完整",
        f"{len(REQUIRED_SECTIONS)} 个模板段落均存在且非占位",
    )


def check_envelope(body: str, issue_risk: str | None) -> Check:
    parent = PARENT_LINE.search(body)
    envelope = ENVELOPE_LINE.search(body)
    missing = []
    if not parent:
        missing.append("Parent requirement")
    if not envelope:
        missing.append("Delegation Envelope")
    if missing:
        return Check(
            "envelope-declared",
            UNKNOWN,
            "父需求或 Delegation Envelope 未声明",
            "缺少: " + ", ".join(missing),
        )
    parent_value = parent.group(1).strip()
    envelope_value = envelope.group(1).strip()
    has_reference = bool(ISSUE_REFERENCE.search(parent_value)) or is_standalone_reference(
        parent_value
    )
    if not has_reference:
        return Check(
            "envelope-declared",
            UNKNOWN,
            "父需求缺少可核对引用",
            f"Parent requirement: {parent_value[:120]}",
        )
    envelope_risk = RISK_TOKEN.search(envelope_value)
    if not envelope_risk:
        return Check(
            "envelope-declared",
            UNKNOWN,
            "包络缺少风险上限",
            f"Delegation Envelope: {envelope_value[:120]}",
        )
    ceiling = RISK_CEILING.search(envelope_value)
    if not ceiling:
        return Check(
            "envelope-declared",
            UNKNOWN,
            "包络未声明 risk_ceiling",
            f"Delegation Envelope: {envelope_value[:120]}",
        )
    if issue_risk is None:
        return Check(
            "envelope-declared",
            UNKNOWN,
            "风险等级未定，无法核对包络上限",
            f"risk_ceiling={ceiling.group(1)}",
        )
    if int(issue_risk[1]) > int(ceiling.group(1)[1]):
        return Check(
            "envelope-declared",
            FAIL,
            "风险等级超出 Delegation Envelope 上限",
            f"issue={issue_risk} risk_ceiling={ceiling.group(1)}",
        )
    return Check(
        "envelope-declared",
        PASS,
        "父需求、包络与风险上限已声明",
        f"{parent_value[:80]} | {envelope_value[:80]}",
    )


def check_acceptance(sections: dict[str, str]) -> Check:
    text = sections.get("验收标准与 oracle", "")
    items = [m.group("text").strip() for m in CHECKBOX.finditer(text)]
    observable = [item for item in items if len(item) >= 8]
    if not observable:
        return Check(
            "acceptance-observable",
            FAIL,
            "缺少可观察的验收项",
            f"验收段落含 {len(items)} 个 checkbox，其中可观察项 {len(observable)} 个",
        )
    return Check(
        "acceptance-observable",
        PASS,
        "验收项可观察",
        f"{len(observable)} 个可观察项",
    )


def check_checklist(sections: dict[str, str]) -> Check:
    text = sections.get("Intake 完整性", "")
    boxes = list(CHECKBOX.finditer(text))
    if not boxes:
        return Check("intake-checklist", FAIL, "Intake 完整性未填写", "没有 checkbox")
    unchecked = [m.group("text") for m in boxes if m.group("mark") == " "]
    if unchecked:
        return Check(
            "intake-checklist",
            FAIL,
            "Intake 完整性存在未勾选项",
            "; ".join(unchecked),
        )
    return Check(
        "intake-checklist",
        PASS,
        "Intake 完整性已勾选",
        f"{len(boxes)} 项全部勾选",
    )


def is_none_declaration(value: str) -> bool:
    """A declaration is "none" only when 无 stands alone or qualifies a known none phrase.

    Trailing clauses must not reintroduce a dependency: "无；仍依赖 #12" is not none,
    while "无阻塞依赖；gh 已认证" is none because the tail only states context.
    """
    text = value.strip()
    if not text.startswith("无"):
        return False
    first_clause = re.split(r"[；;。]", text, maxsplit=1)[0].strip()
    if not NONE_FIRST_CLAUSE.match(first_clause):
        return False
    tail = text[len(first_clause) :]
    return not NONE_TAIL_MARKERS.search(tail)


def validate_approver(approved_by: str | None) -> str | None:
    """Return the named human approver, or None when the value is unusable."""
    if approved_by is None:
        return None
    candidate = re.sub(r"[\s。；;，,、]+", " ", approved_by).strip()
    lowered = candidate.lower()
    if lowered in APPROVER_PLACEHOLDERS or len(candidate) < 2:
        return None
    if re.search(
        r"(?:^|[^a-z])(?:" + "|".join(APPROVER_NON_HUMAN_MARKERS) + r")(?:[^a-z]|$)", lowered
    ):
        return None
    if not re.search(r"[A-Za-z一-龥]", candidate):
        return None
    return candidate


def check_dependencies(sections: dict[str, str]) -> Check:
    text = sections.get("依赖、阻断与重复检查", "")
    blocking = BLOCKING_LINE.search(text)
    depends = DEPENDS_LINE.search(text)
    missing = []
    if not blocking:
        missing.append("Blocking decisions/gates")
    if not depends:
        missing.append("Depends on")
    if missing:
        return Check(
            "dependencies-declared",
            UNKNOWN,
            "依赖或阻断决定未显式声明",
            "未找到: " + ", ".join(missing),
        )
    blocking_value = blocking.group(1).strip()
    depends_value = depends.group(1).strip()
    if not is_none_declaration(blocking_value):
        return Check(
            "dependencies-declared",
            UNKNOWN,
            "存在待确认的阻断决定",
            blocking_value,
        )
    if not is_none_declaration(depends_value):
        return Check(
            "dependencies-declared",
            UNKNOWN,
            "依赖项需要人工确认状态",
            depends_value,
        )
    return Check(
        "dependencies-declared",
        PASS,
        "依赖与阻断已声明",
        f"Depends on: {depends_value} | Blocking: {blocking_value}",
    )


def parse_risk(sections: dict[str, str]) -> str | None:
    found = sorted({f"R{match}" for match in RISK_TOKEN.findall(sections.get("风险等级", ""))})
    if len(found) != 1:
        return None
    return found[0]


def check_risk_classified(risk: str | None, sections: dict[str, str]) -> Check:
    if risk is None:
        raw = sections.get("风险等级", "").strip() or "(空)"
        return Check(
            "risk-classified",
            FAIL,
            "风险等级无法解析",
            f"风险等级段落: {raw}",
        )
    return Check("risk-classified", PASS, f"风险等级 {risk}", f"解析自风险等级段落")


def check_risk_confirmed(risk: str | None, approved_by: str | None) -> Check:
    if risk is None:
        return Check(
            "risk-confirmed",
            FAIL,
            "风险等级未定，无法确认",
            "风险等级缺失",
        )
    if risk in ("R0", "R1"):
        return Check(
            "risk-confirmed",
            PASS,
            f"{risk} 可由确定性准入放行",
            "doc/08 §四.4：R0/R1 通过确定性准入检查后可按包络进入",
        )
    approver = validate_approver(approved_by)
    if approver:
        return Check(
            "risk-confirmed",
            PASS,
            f"{risk} 已由人工确认",
            f"确认人: {approver}",
        )
    return Check(
        "risk-confirmed",
        UNKNOWN,
        f"{risk} 风险等级需要人工确认",
        "doc/08 §四.4：R2/R3 只能由 AI 提议就绪，必须取得具名人工确认",
    )


def check_baseline(repo_root: Path) -> Check:
    entry = repo_root / VERIFY_ENTRY
    if not entry.is_file():
        return Check(
            "baseline-available",
            FAIL,
            "仓库基线不可用",
            f"缺少验证入口 {VERIFY_ENTRY}",
        )
    probe = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        return Check(
            "baseline-available",
            FAIL,
            "仓库基线不可用",
            probe.stderr.strip() or "git rev-parse HEAD 失败",
        )
    return Check(
        "baseline-available",
        PASS,
        "仓库基线与验证入口可用",
        f"HEAD {probe.stdout.strip()[:12]}",
    )


def parent_reference(body: str) -> str:
    match = PARENT_LINE.search(body or "")
    return match.group(1).strip() if match else ""


def parent_issue_numbers(reference: str) -> set[int]:
    """Issue numbers referenced by a Parent requirement line ("#12" or "Issue #12")."""
    return {int(match.group(1)) for match in ISSUE_REFERENCE.finditer(reference or "")}


def is_standalone_reference(reference: str) -> bool:
    """A standalone declaration names no parent, so it can never match another one."""
    head = re.sub(r"^[\s\W_]+", "", (reference or "").lower())
    return any(head.startswith(marker) for marker in STANDALONE_MARKERS)


def is_related_claim(other: dict, issue: dict) -> bool:
    """Only a claim tied to this Issue's requirement may require a human decision."""
    other_body = other.get("body") or ""
    if re.search(rf"#{issue.get('number')}\b", other_body):
        return True
    own_parent = parent_reference(issue.get("body", ""))
    other_parent = parent_reference(other_body)
    if not own_parent or not other_parent:
        return False
    if is_standalone_reference(own_parent) or is_standalone_reference(other_parent):
        return False
    own_numbers = parent_issue_numbers(own_parent)
    other_numbers = parent_issue_numbers(other_parent)
    if own_numbers and other_numbers:
        return bool(own_numbers & other_numbers)
    return normalize_title(own_parent) == normalize_title(other_parent)


def claim_branch_pattern(number: object) -> "re.Pattern[str]":
    """Match a head branch `<agent-id>/<number>-<slug>` for any development Agent.

    The prefix names the Agent that owns the branch and grants no authority, so the
    check is vendor-neutral on purpose: an unknown or newly added Agent (codex, claude,
    dsh, ...) must still be detected as an active Claim. Missing a Claim would let a
    duplicate start; matching too much only blocks admission for a human to resolve.
    """
    return re.compile(rf"^[A-Za-z0-9._-]+/{re.escape(str(number))}-")


def check_duplicates(issue: dict, refs: dict | None) -> Check:
    if refs is None:
        return Check(
            "no-duplicate-or-claim",
            UNKNOWN,
            "重复项与 Claim 未核对",
            "未提供 PR/Claim 快照（离线模式需要 --refs-json）",
        )
    number = issue["number"]
    claim_branch = claim_branch_pattern(number)
    claims = [
        pull
        for pull in refs.get("pulls", [])
        if claim_branch.match(str(pull.get("headRefName", "")))
    ]
    title = normalize_title(issue.get("title", ""))
    duplicates = [
        other
        for other in refs.get("issues", [])
        if other.get("number") != number and normalize_title(other.get("title", "")) == title
    ]
    other_labelled = [
        other
        for other in refs.get("issues", [])
        if other.get("number") != number
        and any(str(label).lower() in CLAIM_LABELS for label in other.get("labels", []))
    ]
    related = [other for other in other_labelled if is_related_claim(other, issue)]
    ignored = [other for other in other_labelled if other not in related]
    blockers = [
        f"开放 PR #{pull.get('number')} 分支 {pull.get('headRefName')}" for pull in claims
    ]
    blockers += [f"标题重复的开放 Issue #{other.get('number')}" for other in duplicates]
    own_claims = [
        str(label).lower()
        for label in issue.get("labels", [])
        if str(label).lower() in CLAIM_LABELS
    ]
    if own_claims:
        blockers.append(f"被评估 Issue 自身带活动 Claim 标签: {', '.join(own_claims)}")
    if blockers:
        return Check(
            "no-duplicate-or-claim",
            FAIL,
            "存在重复项或活动 Claim",
            "; ".join(blockers),
        )
    if related:
        return Check(
            "no-duplicate-or-claim",
            UNKNOWN,
            "同一需求下其他 Issue 带活动 Claim，需人工确认是否重叠",
            "; ".join(f"Issue #{other.get('number')}" for other in related),
        )
    ignored_note = ""
    if ignored:
        ignored_note = "；无关 Claim 已忽略: " + ", ".join(
            f"#{other.get('number')}" for other in ignored
        )
    return Check(
        "no-duplicate-or-claim",
        PASS,
        "无重复项与自身活动 Claim",
        (
            f"核对 {len(refs.get('pulls', []))} 个开放 PR、"
            f"{len(refs.get('issues', []))} 个开放 Issue" + ignored_note
        ),
    )


def check_budget(sections: dict[str, str]) -> Check:
    """A budget needs both a numeric cap and a stop or escalation clause.

    A named owner alone is not a budget: the round-3 review showed a single
    keyword match let an Issue without any cap pass admission.
    """
    text = sections.get("自动化预算与升级条件", "")
    if is_empty(text):
        return Check("budget-and-stops", FAIL, "缺少预算与停止条件", "段落为空或占位")
    numeric = BUDGET_NUMERIC.search(text)
    stop = STOP_CONDITION.search(text)
    if not numeric or not stop:
        missing = []
        if not numeric:
            missing.append("数值型上限（轮次、尝试、分支、时间、调用或成本）")
        if not stop:
            missing.append("停止或升级条件")
        return Check(
            "budget-and-stops",
            UNKNOWN,
            "预算或停止条件不完整",
            "缺少: " + "、".join(missing) + f"；原文片段: {text[:160]}",
        )
    return Check(
        "budget-and-stops",
        PASS,
        "预算与停止条件存在",
        f"限额: {numeric.group(0)}；停止: {stop.group(0)}",
    )


def classify_clauses(text: str) -> list[tuple[str, str | None]]:
    """Return (clause, mode) pairs; a leading 禁止/允许 governs the rest of its line."""
    classified: list[tuple[str, str | None]] = []
    for line in text.splitlines():
        mode: str | None = None
        for clause in CLAUSE_SPLIT.split(line):
            stripped = clause.strip()
            if not stripped:
                continue
            prohibits = bool(PROHIBITION_RE.search(stripped))
            allows = any(word in stripped for word in ALLOW_WORDS)
            if prohibits:
                mode = "forbid"
            elif allows:
                mode = "allow"
            classified.append((stripped, mode))
    return classified


def check_privileged(body: str, sections: dict[str, str]) -> Check:
    hits = [
        term
        for term in PRIVILEGED_TERMS
        if term in body
        or any(
            synonym in body for synonym in PRIVILEGED_SYNONYMS.get(term, ()) if len(synonym) >= 3
        )
    ]
    if not hits:
        return Check(
            "no-privileged-side-effects",
            PASS,
            "未提及特权副作用",
            "正文未出现资金、实盘、部署、凭证、下单、数据导出、外部写入或破坏性操作类词",
        )
    boundary = sections.get("数据、工具与权限边界", "")
    clauses = classify_clauses(boundary)
    allowed: list[str] = []
    forbidden: list[str] = []
    conflicting: list[str] = []
    uncovered: list[str] = []
    for term in hits:
        synonyms = PRIVILEGED_SYNONYMS.get(term, (term,))
        matching = [
            (clause, mode)
            for clause, mode in clauses
            if any(synonym in clause for synonym in synonyms)
        ]
        if not matching:
            uncovered.append(term)
            continue
        has_forbid = any(mode == "forbid" for _, mode in matching)
        has_allow = any(mode == "allow" for _, mode in matching)
        if has_forbid and has_allow:
            conflicting.append(term)
        elif has_allow:
            allowed.append(term)
        elif has_forbid:
            forbidden.append(term)
        else:
            uncovered.append(term)
    if allowed or conflicting:
        parts = []
        if allowed:
            parts.append("允许: " + ", ".join(allowed))
        if conflicting:
            parts.append("禁止与允许并存: " + ", ".join(conflicting))
        parts.append("提及: " + ", ".join(hits))
        return Check(
            "no-privileged-side-effects",
            FAIL,
            "权限边界显式允许或自相矛盾地放行特权副作用",
            "；".join(parts),
        )
    if uncovered:
        return Check(
            "no-privileged-side-effects",
            UNKNOWN,
            "特权副作用未在同一权限边界子句内被禁止",
            f"未覆盖: {', '.join(uncovered)}；禁止: {', '.join(forbidden) or '无'}",
        )
    return Check(
        "no-privileged-side-effects",
        PASS,
        "特权副作用已在权限边界内逐项禁止",
        f"提及并禁止: {', '.join(forbidden)}",
    )


def normalize_title(title: str) -> str:
    return re.sub(r"\s+", " ", title).strip().lower()


def build_checks(
    issue: dict, refs: dict | None, approved_by: str | None, repo_root: Path
) -> list[Check]:
    sections = parse_sections(issue.get("body", ""))
    risk = parse_risk(sections)
    return [
        check_contract(sections),
        check_envelope(issue.get("body", ""), risk),
        check_acceptance(sections),
        check_checklist(sections),
        check_dependencies(sections),
        check_risk_classified(risk, sections),
        check_risk_confirmed(risk, approved_by),
        check_baseline(repo_root),
        check_duplicates(issue, refs),
        check_budget(sections),
        check_privileged(issue.get("body", ""), sections),
    ]


def summarize(checks: list[Check]) -> tuple[str, int, str | None]:
    if any(check.verdict == FAIL for check in checks):
        decision = None
        failing = [check for check in checks if check.verdict == FAIL]
        if failing:
            decision = f"修复不满足项：{failing[0].statement}"
        return NOT_ADMISSIBLE, EXIT_NOT_ADMISSIBLE, decision
    unknowns = [check for check in checks if check.verdict == UNKNOWN]
    if unknowns:
        return NEEDS_HUMAN, EXIT_NOT_ADMISSIBLE, unknowns[0].statement
    return ADMISSIBLE, EXIT_ADMISSIBLE, None


def load_issue(args: argparse.Namespace) -> dict:
    if args.issue_json:
        path = Path(args.issue_json)
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise Unavailable(f"无法读取 {path}: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise Unavailable(f"{path} 不是合法 JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise Unavailable(f"{path} 顶层不是对象")
        return normalize_issue(data)
    if not args.issue:
        raise Unavailable("需要 --issue <N> 或 --issue-json <path>")
    payload = gh_json(
        ["issue", "view", str(args.issue), "--json", "number,title,state,body,labels,url"],
        args.repo,
    )
    return normalize_issue(payload)


def load_refs(args: argparse.Namespace) -> dict | None:
    if args.refs_json:
        path = Path(args.refs_json)
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise Unavailable(f"无法读取 {path}: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise Unavailable(f"{path} 不是合法 JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise Unavailable(f"{path} 顶层不是对象")
        for key in ("pulls", "issues"):
            if key not in data:
                raise Unavailable(f"{path} 缺少 {key} 快照")
            if not isinstance(data[key], list):
                raise Unavailable(f"{path} 的 {key} 不是数组")
            if not all(isinstance(item, dict) for item in data[key]):
                raise Unavailable(f"{path} 的 {key} 含非对象条目")
        for pull in data["pulls"]:
            if isinstance(pull.get("number"), bool) or not isinstance(pull.get("number"), int):
                raise Unavailable(f"{path} 的 pulls 条目缺少整数 number")
            if not isinstance(pull.get("headRefName"), str):
                raise Unavailable(f"{path} 的 pulls 条目缺少字符串 headRefName")
        return {
            "pulls": list(data["pulls"]),
            "issues": [
                normalize_issue(item, require_shape=True) for item in data["issues"]
            ],
        }
    if args.issue_json:
        return None
    pulls = gh_json(
        [
            "pr",
            "list",
            "--state",
            "open",
            "--json",
            "number,headRefName,title",
            "--limit",
            str(ONLINE_SNAPSHOT_LIMIT),
        ],
        args.repo,
    )
    issues = gh_json(
        [
            "issue",
            "list",
            "--state",
            "open",
            "--json",
            ONLINE_ISSUE_FIELDS,
            "--limit",
            str(ONLINE_SNAPSHOT_LIMIT),
        ],
        args.repo,
    )
    if len(pulls) >= ONLINE_SNAPSHOT_LIMIT or len(issues) >= ONLINE_SNAPSHOT_LIMIT:
        raise Unavailable(
            f"在线快照达到 {ONLINE_SNAPSHOT_LIMIT} 条上限，无法证明完整性"
        )
    return {
        "pulls": list(pulls),
        "issues": [normalize_issue(item, require_shape=True) for item in issues],
    }


def normalize_issue(data: dict, *, require_shape: bool = False) -> dict:
    """Validate the Issue snapshot shape before any check reads it.

    A malformed snapshot must fail closed as UNAVAILABLE: treating a missing
    number or a non-string body as usable data could otherwise admit an Issue
    on unread evidence, and untyped labels could raise an uncaught exception.
    """
    if not isinstance(data, dict):
        raise Unavailable("Issue 快照不是 JSON 对象")
    if require_shape:
        missing_fields = [
            key for key in ("number", "title", "body", "labels") if key not in data
        ]
        if missing_fields:
            raise Unavailable(
                "Issue 快照缺少字段: " + ", ".join(missing_fields)
            )
    number = data.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise Unavailable(f"Issue 快照缺少正整数 number: {number!r}")
    title = data.get("title")
    if title is None:
        title = ""
    if not isinstance(title, str):
        raise Unavailable(f"Issue #{number} 的 title 不是字符串")
    body = data.get("body")
    if body is None:
        body = ""
    if not isinstance(body, str):
        raise Unavailable(f"Issue #{number} 的 body 不是字符串")
    state = data.get("state")
    if state is None:
        state = ""
    if not isinstance(state, str):
        raise Unavailable(f"Issue #{number} 的 state 不是字符串")
    url = data.get("url")
    if url is None:
        url = ""
    if not isinstance(url, str):
        raise Unavailable(f"Issue #{number} 的 url 不是字符串")
    labels = data.get("labels")
    if labels is None:
        labels = []
    if not isinstance(labels, list):
        raise Unavailable(f"Issue #{number} 的 labels 不是数组")
    names: list[str] = []
    for label in labels:
        if isinstance(label, dict):
            name = label.get("name")
            if not isinstance(name, str):
                raise Unavailable(f"Issue #{number} 的 label 名称不是字符串")
        elif isinstance(label, str):
            name = label
        else:
            raise Unavailable(f"Issue #{number} 的 labels 含非字符串且非对象的条目")
        if name:
            names.append(name)
    return {
        "number": number,
        "title": title,
        "state": state.upper(),
        "body": body,
        "labels": names,
        "url": url,
    }


def gh_json(path: list[str], repo: str | None) -> list | dict:
    command = ["gh", *path]
    if repo:
        command += ["--repo", repo]
    try:
        completed = subprocess.run(command, check=False, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unavailable(f"gh 调用失败: {exc}") from exc
    if completed.returncode != 0:
        raise Unavailable(
            f"gh {' '.join(path)} 退出码 {completed.returncode}: {completed.stderr.strip()[:200]}"
        )
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise Unavailable(f"gh 输出不是 JSON: {exc}") from exc


def render_text(issue: dict, checks: list[Check], verdict: str, decision: str | None) -> str:
    lines = [
        f"Issue #{issue.get('number')} {issue.get('title')}",
        f"状态: {issue.get('state') or 'UNKNOWN'}  verdict: {verdict}",
    ]
    for check in checks:
        lines.append(f"  {check.verdict:<7} {check.id:<28} {check.statement}")
        if check.verdict != PASS:
            lines.append(f"          {check.evidence}")
    if decision:
        lines.append(f"需要的人工决定: {decision}")
    return "\n".join(lines)


def unavailable_payload(error: str) -> dict:
    return {
        "schema_version": 1,
        "verdict": UNAVAILABLE,
        "exit_code": EXIT_UNAVAILABLE,
        "issue": None,
        "decision_needed": "恢复输入可用性后重新运行准入评估（未产生准入结论）",
        "checks": [],
        "error": error,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic ready-for-agent admission report (read-only)."
    )
    parser.add_argument("--issue", type=int, help="Issue 编号，经 gh 只读获取")
    parser.add_argument("--issue-json", help="离线 Issue JSON fixture")
    parser.add_argument("--refs-json", help="离线 PR/Issue 快照，用于重复项与 Claim 核对")
    parser.add_argument("--repo", help="OWNER/NAME，默认使用当前仓库远端")
    parser.add_argument("--repo-root", default=".", help="本地仓库根，用于基线与验证入口检查")
    parser.add_argument("--risk-approved-by", help="R2/R3 风险等级的人工确认人（必须具名）")
    parser.add_argument("--json", action="store_true", help="输出稳定 JSON")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    try:
        issue = load_issue(args)
        refs = load_refs(args)
    except Unavailable as exc:
        if args.json:
            print(json.dumps(unavailable_payload(str(exc)), ensure_ascii=False, indent=2))
        else:
            print(f"verdict: {UNAVAILABLE} (exit {EXIT_UNAVAILABLE})", file=sys.stderr)
            print(str(exc), file=sys.stderr)
        return EXIT_UNAVAILABLE

    checks = build_checks(issue, refs, args.risk_approved_by, repo_root)
    verdict, exit_code, decision = summarize(checks)

    if args.json:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "verdict": verdict,
                    "exit_code": exit_code,
                    "issue": {
                        "number": issue.get("number"),
                        "state": issue.get("state"),
                        "title": issue.get("title"),
                        "url": issue.get("url"),
                    },
                    "decision_needed": decision,
                    "checks": [check.as_dict() for check in checks],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(render_text(issue, checks, verdict, decision))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
