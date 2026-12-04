"""Shared fixtures for the front desk tests: canned intake reports."""

from __future__ import annotations

import json

INTAKE_EXIT = {"ADMISSIBLE": 0, "NOT_ADMISSIBLE": 1, "NEEDS_HUMAN": 1, "UNAVAILABLE": 2}


def intake_payload(
    verdict: str = "ADMISSIBLE",
    *,
    number: int = 12,
    state: str = "OPEN",
    risk: str | None = "R1",
    title: str = "Fix the README typo",
    decision: str | None = None,
) -> dict:
    if verdict == "UNAVAILABLE":
        return {
            "schema_version": 1,
            "verdict": "UNAVAILABLE",
            "exit_code": 2,
            "issue": None,
            "decision_needed": "恢复输入可用性后重新运行准入评估（未产生准入结论）",
            "checks": [],
            "error": "gh 调用失败: offline",
        }
    checks = [
        {
            "id": "contract-complete",
            "verdict": "pass" if verdict != "NOT_ADMISSIBLE" else "fail",
            "statement": "合同段落完整" if verdict != "NOT_ADMISSIBLE" else "合同段落不完整",
            "evidence": "fixture",
        }
    ]
    if risk is not None:
        checks.append(
            {
                "id": "risk-classified",
                "verdict": "pass",
                "statement": f"风险等级 {risk}",
                "evidence": "解析自风险等级段落",
            }
        )
    if verdict == "NEEDS_HUMAN":
        checks.append(
            {
                "id": "risk-confirmed",
                "verdict": "unknown",
                "statement": "R2 风险等级需要人工确认",
                "evidence": "fixture",
            }
        )
    return {
        "schema_version": 1,
        "verdict": verdict,
        "exit_code": INTAKE_EXIT[verdict],
        "issue": {
            "number": number,
            "state": state,
            "title": title,
            "url": f"https://github.invalid/example/repo/issues/{number}",
        },
        "decision_needed": decision,
        "checks": checks,
    }


def intake_text(verdict: str = "ADMISSIBLE", **kwargs: object) -> tuple[str, int]:
    payload = intake_payload(verdict, **kwargs)  # type: ignore[arg-type]
    return json.dumps(payload, ensure_ascii=False), int(payload["exit_code"])
