#!/usr/bin/env python3
"""Behavioural tests for the explainable tracking and finding dedupe module."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from groundwork.control_plane import (  # noqa: E402
    FINDING_SEVERITIES,
    LOCAL_WORK_ITEM,
    PERSISTENT_ISSUE,
    TRACKING_POLICY_VERSION,
    TRACKING_RULES,
    Finding,
    FindingEvidence,
    InvalidFinding,
    InvalidPlanningInput,
    TrackingRequest,
    dedupe_findings,
    finding_dedupe_key,
    plan_tracking,
)

DIGEST = "a" * 64
# The immutable commit every candidate Finding binds. A real git SHA is 40
# lowercase hex characters; tests reuse one target unless a case exercises two.
TARGET_SHA = "b" * 40
OTHER_TARGET_SHA = "c" * 40


def evidence(reference: str = "tests/control_plane/test_planning.py::test_rule") -> FindingEvidence:
    return FindingEvidence(kind="test", reference=reference, sha256=DIGEST)


def finding(message: str = "the guard runs after the write", path: str = "src/app.py") -> Finding:
    return Finding(rule_id="late-guard", path=path, message=message, target_sha=TARGET_SHA, evidence=(evidence(),))


class TrackingDecisionTests(unittest.TestCase):
    def test_requirement_level_wins_over_other_rules(self) -> None:
        plan = plan_tracking(
            TrackingRequest(
                "wi-1",
                "agent-implementation",
                planned_runs=4,
                requires_human_acceptance=True,
                is_requirement_level=True,
                external_traceability_required=True,
            )
        )
        self.assertEqual(plan.mode, PERSISTENT_ISSUE)
        self.assertEqual(plan.rule_id, "requirement-level")
        self.assertEqual(plan.policy_version, TRACKING_POLICY_VERSION)
        self.assertEqual(len(plan.inputs_digest), 64)

    def test_each_rule_is_reachable(self) -> None:
        cases = {
            "human-acceptance": TrackingRequest(
                "wi-2", "agent-implementation", requires_human_acceptance=True
            ),
            "multi-run": TrackingRequest("wi-3", "agent-implementation", planned_runs=2),
            "external-traceability": TrackingRequest(
                "wi-4", "agent-implementation", external_traceability_required=True
            ),
        }
        for expected_rule, request in cases.items():
            plan = plan_tracking(request)
            self.assertEqual(plan.mode, PERSISTENT_ISSUE)
            self.assertEqual(plan.rule_id, expected_rule)

    def test_each_governance_condition_forces_a_persistent_issue(self) -> None:
        cases = {
            "independent-scheduling": {"independent_scheduling_required": True},
            "multi-agent-collaboration": {"multi_agent_collaboration": True},
            "long-term-tracking": {"long_term_tracking": True},
            "external-decision": {"external_decision_required": True},
            "fix-outside-parent-pr": {"fix_outside_parent_pr": True},
        }
        for expected_rule, flags in cases.items():
            plan = plan_tracking(
                TrackingRequest("wi-11", "agent-implementation", **flags)
            )
            self.assertEqual(plan.mode, PERSISTENT_ISSUE)
            self.assertEqual(plan.rule_id, expected_rule)
            self.assertTrue(plan.rationale)

    def test_rule_order_is_fixed_and_matches_the_table(self) -> None:
        order = [
            "requirement-level",
            "human-acceptance",
            "multi-run",
            "independent-scheduling",
            "multi-agent-collaboration",
            "long-term-tracking",
            "external-decision",
            "fix-outside-parent-pr",
            "external-traceability",
        ]
        self.assertEqual([rule.rule_id for rule in TRACKING_RULES], order)
        rule_fields = {
            "requirement-level": "is_requirement_level",
            "human-acceptance": "requires_human_acceptance",
            "multi-run": "planned_runs",
            "independent-scheduling": "independent_scheduling_required",
            "multi-agent-collaboration": "multi_agent_collaboration",
            "long-term-tracking": "long_term_tracking",
            "external-decision": "external_decision_required",
            "fix-outside-parent-pr": "fix_outside_parent_pr",
            "external-traceability": "external_traceability_required",
        }
        all_flags: dict[str, object] = {
            field: (2 if field == "planned_runs" else True)
            for field in rule_fields.values()
        }
        for index, expected_rule in enumerate(order):
            remaining = dict(all_flags)
            for earlier in order[:index]:
                field = rule_fields[earlier]
                remaining[field] = 1 if field == "planned_runs" else False
            plan = plan_tracking(
                TrackingRequest("wi-12", "agent-implementation", **remaining)
            )
            self.assertEqual(plan.mode, PERSISTENT_ISSUE)
            self.assertEqual(plan.rule_id, expected_rule)

    def test_all_conditions_false_falls_back_to_local(self) -> None:
        plan = plan_tracking(
            TrackingRequest(
                "wi-13",
                "agent-implementation",
                planned_runs=1,
                requires_human_acceptance=False,
                is_requirement_level=False,
                external_traceability_required=False,
                independent_scheduling_required=False,
                multi_agent_collaboration=False,
                long_term_tracking=False,
                external_decision_required=False,
                fix_outside_parent_pr=False,
            )
        )
        self.assertEqual(plan.mode, LOCAL_WORK_ITEM)
        self.assertEqual(plan.rule_id, "single-run-local")
        self.assertIn("no persistent-issue condition holds", plan.rationale)

    def test_inputs_digest_covers_every_governance_condition(self) -> None:
        base = plan_tracking(TrackingRequest("wi-14", "agent-implementation"))
        self.assertEqual(len(base.inputs_digest), 64)
        for flag in (
            "independent_scheduling_required",
            "multi_agent_collaboration",
            "long_term_tracking",
            "external_decision_required",
            "fix_outside_parent_pr",
        ):
            changed = plan_tracking(
                TrackingRequest("wi-14", "agent-implementation", **{flag: True})
            )
            self.assertEqual(changed.mode, PERSISTENT_ISSUE)
            self.assertNotEqual(base.inputs_digest, changed.inputs_digest)
            self.assertNotEqual(base.rule_id, changed.rule_id)

    def test_governance_flags_reject_non_boolean(self) -> None:
        flags = (
            "independent_scheduling_required",
            "multi_agent_collaboration",
            "long_term_tracking",
            "external_decision_required",
            "fix_outside_parent_pr",
        )
        for flag in flags:
            for value in (1, "yes", None, object()):
                with self.assertRaises(InvalidPlanningInput):
                    plan_tracking(
                        TrackingRequest(
                            "wi-15", "agent-implementation", **{flag: value}
                        )
                    )

    def test_local_work_item_default_is_explainable(self) -> None:
        plan = plan_tracking(TrackingRequest("wi-5", "agent-implementation"))
        self.assertEqual(plan.mode, LOCAL_WORK_ITEM)
        self.assertEqual(plan.rule_id, "single-run-local")
        self.assertTrue(plan.rationale)
        self.assertIn(plan.mode, (PERSISTENT_ISSUE, LOCAL_WORK_ITEM))

    def test_plan_is_deterministic(self) -> None:
        request = TrackingRequest("wi-6", "agent-implementation", planned_runs=3)
        first = plan_tracking(request)
        second = plan_tracking(request)
        self.assertEqual(first, second)
        self.assertEqual(first.inputs_digest, second.inputs_digest)

    def test_rule_table_ids_are_unique(self) -> None:
        ids = [rule.rule_id for rule in TRACKING_RULES]
        self.assertEqual(len(ids), len(set(ids)))

    def test_malformed_requests_are_rejected(self) -> None:
        with self.assertRaises(InvalidPlanningInput):
            plan_tracking(TrackingRequest("", "agent-implementation"))
        with self.assertRaises(InvalidPlanningInput):
            plan_tracking(TrackingRequest("wi-7", ""))
        with self.assertRaises(InvalidPlanningInput):
            plan_tracking(TrackingRequest("wi-8", "agent-implementation", planned_runs=0))
        with self.assertRaises(InvalidPlanningInput):
            plan_tracking(TrackingRequest("wi-9", "agent-implementation", planned_runs=True))
        with self.assertRaises(InvalidPlanningInput):
            plan_tracking("wi-10")  # type: ignore[arg-type]


class FindingTests(unittest.TestCase):
    def test_finding_requires_evidence(self) -> None:
        with self.assertRaises(InvalidFinding):
            Finding(rule_id="r", path="src/app.py", message="m", target_sha=TARGET_SHA, evidence=())
        with self.assertRaises(InvalidFinding):
            Finding(rule_id="r", path="src/app.py", message="m", target_sha=TARGET_SHA, evidence=(object(),))

    def test_evidence_requires_known_kind_and_sha_format(self) -> None:
        with self.assertRaises(InvalidFinding):
            FindingEvidence(kind="telepathy", reference="somewhere")
        with self.assertRaises(InvalidFinding):
            FindingEvidence(kind="test", reference="somewhere", sha256="not-a-digest")
        with self.assertRaises(InvalidFinding):
            FindingEvidence(kind="test", reference="")

    def test_evidence_sha256_is_typed_before_the_regex_runs(self) -> None:
        # Untrusted structured input can carry a non-string digest. re.match()
        # would raise TypeError for int/bytes, so the domain error must come
        # from the type check instead.
        for value in (7, 0, b"a" * 64):
            with self.assertRaises(InvalidFinding):
                FindingEvidence(
                    kind="issue", reference="#28", sha256=value  # type: ignore[arg-type]
                )
        with self.assertRaises(InvalidFinding):
            FindingEvidence(kind="issue", reference="#28", sha256="")
        with self.assertRaises(InvalidFinding):
            FindingEvidence(
                kind="test", reference="artifacts/output.txt", sha256=None
            )

    def test_evidence_kinds_require_matching_references(self) -> None:
        for kind in ("test", "log", "document", "report"):
            with self.assertRaises(InvalidFinding):
                FindingEvidence(kind=kind, reference="artifacts/output.txt")
            FindingEvidence(kind=kind, reference="artifacts/output.txt", sha256=DIGEST)
        for reference in ("123", "issue-28", "http://example.com/issues/1"):
            with self.assertRaises(InvalidFinding):
                FindingEvidence(kind="issue", reference=reference)
        for reference in ("#28", "https://github.com/skyold/groundwork/issues/28",
                          "https://github.com/skyold/groundwork/pull/37"):
            FindingEvidence(kind="issue", reference=reference)
        for reference in ("abc", "not-a-receipt.txt"):
            with self.assertRaises(InvalidFinding):
                FindingEvidence(kind="receipt", reference=reference)
        for reference in (DIGEST, "receipts/e1-ev8-r2.json"):
            FindingEvidence(kind="receipt", reference=reference)

    def test_issue_numbers_are_positive_integers(self) -> None:
        # "#0" and "/issues/0" are not addresses any Issue or Pull can hold,
        # and a leading zero ("#01") is not a GitHub form either.
        for reference in (
            "#0",
            "https://github.com/skyold/groundwork/issues/0",
            "https://github.com/skyold/groundwork/pull/0",
            "#01",
            "https://github.com/skyold/groundwork/issues/01",
        ):
            with self.assertRaises(InvalidFinding):
                FindingEvidence(kind="issue", reference=reference)
        for reference in (
            "#1",
            "#10",
            "https://github.com/skyold/groundwork/issues/12",
            "https://github.com/skyold/groundwork/pull/12",
        ):
            FindingEvidence(kind="issue", reference=reference)

    def test_evidence_digests_reject_trailing_newline_and_surrounding_space(self) -> None:
        # "$" also matches just before a trailing newline, and re.match() only
        # anchors the start, so these mutated digests used to validate as the
        # same evidence as DIGEST.
        for sha256 in (
            DIGEST + "\n",
            DIGEST + "\r\n",
            DIGEST + " ",
            " " + DIGEST,
            "\n" + DIGEST,
        ):
            with self.assertRaises(InvalidFinding):
                FindingEvidence(
                    kind="test", reference="artifacts/output.txt", sha256=sha256
                )

    def test_issue_references_reject_trailing_newline_and_surrounding_space(self) -> None:
        for reference in ("#28\n", "#28\r\n", " #28", "#28 ", "\n#28"):
            with self.assertRaises(InvalidFinding):
                FindingEvidence(kind="issue", reference=reference)

    def test_issue_references_cover_every_line(self) -> None:
        # One reference per line is allowed, but every line must be a complete
        # token: an empty line, a leading newline, or a trailing newline is not
        # a reference and must not be absorbed by the pattern.
        for reference in (
            "#28\n#29\n",
            "\n#28",
            "#28\n\n#29",
            "#28 \n#29",
            "#28,#29",
        ):
            with self.assertRaises(InvalidFinding):
                FindingEvidence(kind="issue", reference=reference)
        multi = FindingEvidence(kind="issue", reference="#28\n#29")
        self.assertEqual(multi.reference, "#28\n#29")

    def test_receipt_references_reject_trailing_newline_and_surrounding_space(self) -> None:
        for reference in (
            DIGEST + "\n",
            " " + DIGEST,
            DIGEST + " ",
            "receipts/e1-ev8-r2.json\n",
            " receipts/e1-ev8-r2.json",
            "receipts/e1-ev8-r2.json ",
        ):
            with self.assertRaises(InvalidFinding):
                FindingEvidence(kind="receipt", reference=reference)

    def test_free_form_evidence_references_reject_surrounding_whitespace(self) -> None:
        for reference in (
            "tests/app_test.py\n",
            " tests/app_test.py",
            "tests/app_test.py ",
        ):
            with self.assertRaises(InvalidFinding):
                FindingEvidence(kind="test", reference=reference, sha256=DIGEST)

    def test_severity_must_be_known(self) -> None:
        for severity in FINDING_SEVERITIES:
            self.assertEqual(finding().severity, "medium")
            Finding(
                rule_id="r",
                path="src/app.py",
                message="m",
                target_sha=TARGET_SHA,
                evidence=(evidence(),),
                severity=severity,
            )
        with self.assertRaises(InvalidFinding):
            Finding(
                rule_id="r",
                path="src/app.py",
                message="m",
                target_sha=TARGET_SHA,
                evidence=(evidence(),),
                severity="catastrophic",
            )

    def test_absolute_or_escaping_paths_are_rejected(self) -> None:
        base = finding()
        for path in ("/etc/passwd", "../outside.py", "src/../outside.py",
                     "C:\\tmp\\x.py", "\\\\server\\share\\x.py"):
            with self.assertRaises(InvalidFinding):
                finding_dedupe_key(Finding(
                    rule_id=base.rule_id,
                    path=path,
                    message=base.message,
                    target_sha=TARGET_SHA,
                    evidence=base.evidence,
                ))

    def test_redundant_segments_are_normalized(self) -> None:
        base = finding()
        first = finding_dedupe_key(Finding(
            rule_id=base.rule_id,
            path="./src//./app.py",
            message=base.message,
            target_sha=TARGET_SHA,
            evidence=base.evidence,
        ))
        second = finding_dedupe_key(Finding(
            rule_id=base.rule_id,
            path="src/app.py",
            message=base.message,
            target_sha=TARGET_SHA,
            evidence=base.evidence,
        ))
        self.assertEqual(first, second)

    def test_dedupe_key_ignores_whitespace_and_evidence(self) -> None:
        first = finding("the guard runs after the write")
        second = Finding(
            rule_id="late-guard",
            path="./src//app.py",
            message="  the guard runs\n after   the write ",
            target_sha=TARGET_SHA,
            evidence=(evidence("a/different/reference.py"),),
        )
        self.assertEqual(finding_dedupe_key(first), finding_dedupe_key(second))
        self.assertEqual(len(finding_dedupe_key(first)), 64)

    def test_dedupe_key_distinguishes_rule_and_path(self) -> None:
        base = finding_dedupe_key(finding())
        self.assertNotEqual(
            base,
            finding_dedupe_key(Finding(
                rule_id="other-rule",
                path="src/app.py",
                message="the guard runs after the write",
                target_sha=TARGET_SHA,
                evidence=(evidence(),),
            )),
        )
        self.assertNotEqual(
            base,
            finding_dedupe_key(Finding(
                rule_id="late-guard",
                path="src/other.py",
                message="the guard runs after the write",
                target_sha=TARGET_SHA,
                evidence=(evidence(),),
            )),
        )

    def test_dedupe_findings_keeps_first_and_order(self) -> None:
        first = finding("the guard runs after the write")
        duplicate = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=TARGET_SHA,
            evidence=(evidence("second-source"),),
            severity="high",
        )
        other = finding("a different defect", path="src/other.py")
        unique = dedupe_findings([first, other, duplicate])
        self.assertEqual(len(unique), 2)
        self.assertIs(unique[1], other)
        self.assertEqual(finding_dedupe_key(unique[0]), finding_dedupe_key(first))
        self.assertEqual(unique[0].rule_id, "late-guard")
        self.assertEqual(unique[0].severity, "high")
        # A merge materializes each record's commit binding, so the retained
        # evidence is the same proof pinned to the finding's own target.
        self.assertEqual(
            [(item.reference, item.target_sha) for item in unique[0].evidence],
            [
                ("tests/control_plane/test_planning.py::test_rule", TARGET_SHA),
                ("second-source", TARGET_SHA),
            ],
        )

    def test_dedupe_merges_new_evidence_and_escalation_across_runs(self) -> None:
        low = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=TARGET_SHA,
            evidence=(evidence(),),
            severity="low",
        )
        later = Finding(
            rule_id="late-guard",
            path="./src/app.py",
            message="the  guard   runs after the write",
            target_sha=TARGET_SHA,
            evidence=(
                evidence("second-source"),
                FindingEvidence(kind="log", reference="run-2", sha256="b" * 64),
            ),
            severity="critical",
        )
        unique = dedupe_findings([low, later, low])
        self.assertEqual(len(unique), 1)
        self.assertEqual(unique[0].severity, "critical")
        self.assertEqual(
            [item.reference for item in unique[0].evidence],
            [
                "tests/control_plane/test_planning.py::test_rule",
                "second-source",
                "run-2",
            ],
        )
        self.assertEqual(finding_dedupe_key(unique[0]), finding_dedupe_key(low))

    def test_dedupe_key_ignores_line_observed_at_and_run(self) -> None:
        first = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=TARGET_SHA,
            evidence=(evidence(),),
            line=10,
            observed_at="2026-11-11T10:00:00Z",
            run_id="run-1",
        )
        second = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=TARGET_SHA,
            evidence=(evidence("second-source"),),
            line=20,
            observed_at="2026-11-12T11:30:00+08:00",
            run_id="run-2",
        )
        self.assertEqual(finding_dedupe_key(first), finding_dedupe_key(second))
        merged = dedupe_findings([first, second])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].line, 10)
        self.assertEqual(merged[0].observed_at, "2026-11-11T10:00:00Z")
        self.assertEqual(merged[0].run_id, "run-1")
        self.assertEqual(len(merged[0].evidence), 2)

    def test_dedupe_key_normalizes_message_timestamps(self) -> None:
        early = finding(
            "the guard failed at 2026-11-11T10:00:00Z during the replay"
        )
        late = finding(
            "the guard failed at 2026-11-12 11:30:00.250+08:00 during the replay"
        )
        self.assertEqual(finding_dedupe_key(early), finding_dedupe_key(late))
        other = finding(
            "the guard failed at 2026-11-11T10:00:00Z before the write"
        )
        self.assertNotEqual(finding_dedupe_key(early), finding_dedupe_key(other))

    def test_path_with_embedded_line_number_is_rejected(self) -> None:
        # A line number belongs in the explicit field. An embedded suffix is
        # rejected rather than hashed, so it can never split the identity.
        for raw in ("src/app.py:10", "src/app.py:20", "src/app.py:10:20"):
            with self.assertRaises(InvalidFinding):
                finding_dedupe_key(
                    Finding(
                        rule_id="late-guard",
                        path=raw,
                        message="the guard runs after the write",
                        target_sha=TARGET_SHA,
                        evidence=(evidence(),),
                    )
                )
        at_ten = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=TARGET_SHA,
            evidence=(evidence(),),
            line=10,
        )
        at_twenty = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=TARGET_SHA,
            evidence=(evidence(),),
            line=20,
        )
        self.assertEqual(finding_dedupe_key(at_ten), finding_dedupe_key(at_twenty))

    def test_finding_metadata_fields_are_validated(self) -> None:
        for line in (0, -1, True, "10", 1.5):
            with self.assertRaises(InvalidFinding):
                Finding(
                    rule_id="r",
                    path="src/app.py",
                    message="m",
                    target_sha=TARGET_SHA,
                    evidence=(evidence(),),
                    line=line,  # type: ignore[arg-type]
                )
        for observed_at in ("yesterday", "", "2026/11/11", "11-11-2026", 20261111):
            with self.assertRaises(InvalidFinding):
                Finding(
                    rule_id="r",
                    path="src/app.py",
                    message="m",
                    target_sha=TARGET_SHA,
                    evidence=(evidence(),),
                    observed_at=observed_at,  # type: ignore[arg-type]
                )
        for run_id in ("", "   ", 7):
            with self.assertRaises(InvalidFinding):
                Finding(
                    rule_id="r",
                    path="src/app.py",
                    message="m",
                    target_sha=TARGET_SHA,
                    evidence=(evidence(),),
                    run_id=run_id,  # type: ignore[arg-type]
                )
        Finding(
            rule_id="r",
            path="src/app.py",
            message="m",
            target_sha=TARGET_SHA,
            evidence=(evidence(),),
            line=1,
            observed_at="2026-11-11",
            run_id="run-1",
        )

    def test_finding_observed_at_is_calendar_validated(self) -> None:
        # A shape-only check accepts impossible instants, so every field must
        # be a real calendar/clock value and a time must name its zone.
        invalid = (
            "2026-13-45T99:99:99Z",
            "2026-02-29T10:00:00Z",  # 2026 is not a leap year
            "2028-04-31T10:00:00Z",  # April has 30 days
            "2026-11-11T24:00:00Z",  # hour must be 0-23
            "2026-11-11T10:60:00Z",  # minute must be 0-59
            "2026-11-11T10:00:00+99:00",  # no such UTC offset
            "2026-11-11T10:00:00",  # a zone-less time cannot be ordered
            " 2026-11-11T10:00:00Z",  # surrounding whitespace is not a zone
        )
        for observed_at in invalid:
            with self.subTest(observed_at=observed_at):
                with self.assertRaises(InvalidFinding):
                    Finding(
                        rule_id="r",
                        path="src/app.py",
                        message="m",
                        target_sha=TARGET_SHA,
                        evidence=(evidence(),),
                        observed_at=observed_at,
                    )
        valid = (
            "2028-02-29",  # a real leap day is allowed
            "2028-02-29T23:59:59Z",
            "2026-12-31T23:59:59+08:00",
            "2026-11-11T10:00:00.123456-05:30",
        )
        for observed_at in valid:
            with self.subTest(observed_at=observed_at):
                finding = Finding(
                    rule_id="r",
                    path="src/app.py",
                    message="m",
                    target_sha=TARGET_SHA,
                    evidence=(evidence(),),
                    observed_at=observed_at,
                )
                self.assertEqual(finding.observed_at, observed_at)

    def test_evidence_kind_and_digest_changes_stay_distinct(self) -> None:
        # The dedupe key deliberately ignores evidence, but a merge must keep
        # the changed evidence kind and digest instead of dropping them.
        test_evidence = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=TARGET_SHA,
            evidence=(evidence(),),
        )
        log_evidence = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=TARGET_SHA,
            evidence=(
                FindingEvidence(kind="log", reference="run-2.log", sha256="b" * 64),
            ),
        )
        self.assertEqual(
            finding_dedupe_key(test_evidence), finding_dedupe_key(log_evidence)
        )
        merged = dedupe_findings([test_evidence, log_evidence])
        self.assertEqual(len(merged), 1)
        self.assertEqual(
            [(item.kind, item.sha256) for item in merged[0].evidence],
            [("test", DIGEST), ("log", "b" * 64)],
        )

    def test_finding_requires_a_target_sha(self) -> None:
        # A candidate finding without the inspected commit cannot be traced to
        # immutable code, so it must fail closed instead of being created.
        with self.assertRaises(InvalidFinding):
            Finding(
                rule_id="r",
                path="src/app.py",
                message="m",
                evidence=(evidence(),),
            )

    def test_target_sha_must_be_a_full_lowercase_hex_sha(self) -> None:
        base = dict(
            rule_id="r",
            path="src/app.py",
            message="m",
            evidence=(evidence(),),
        )
        # Missing, abbreviated, overlong, uppercase, non-hex, whitespace, and
        # non-string values all name an ambiguous or nonexistent commit.
        invalid = (
            None,
            "",
            "a" * 39,
            "a" * 41,
            "A" * 40,
            "a" * 39 + "G",
            "g" * 40,
            "a" * 40 + "\n",
            " " + "a" * 40,
            "a" * 40 + " ",
            "0x" + "a" * 38,
            7,
            b"a" * 40,
        )
        for target_sha in invalid:
            with self.subTest(target_sha=target_sha):
                with self.assertRaises(InvalidFinding):
                    Finding(target_sha=target_sha, **base)  # type: ignore[arg-type]
        # The canonical spelling is accepted and preserved verbatim.
        bound = Finding(target_sha=TARGET_SHA, **base)
        self.assertEqual(bound.target_sha, TARGET_SHA)

    def test_evidence_target_sha_is_validated(self) -> None:
        for target_sha in ("A" * 40, "a" * 39, "a" * 41, "g" * 40, "", 7):
            with self.subTest(target_sha=target_sha):
                with self.assertRaises(InvalidFinding):
                    FindingEvidence(
                        kind="test",
                        reference="artifacts/output.txt",
                        sha256=DIGEST,
                        target_sha=target_sha,  # type: ignore[arg-type]
                    )
        pinned = FindingEvidence(
            kind="test",
            reference="artifacts/output.txt",
            sha256=DIGEST,
            target_sha=OTHER_TARGET_SHA,
        )
        self.assertEqual(pinned.target_sha, OTHER_TARGET_SHA)
        self.assertEqual(pinned.payload()["target_sha"], OTHER_TARGET_SHA)

    def test_dedupe_keeps_every_target_sha_binding(self) -> None:
        # One defect reproduced on two commits is still one finding, but the
        # merged record must not lose which commit produced which evidence.
        at_a = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=TARGET_SHA,
            evidence=(evidence("tests/a.py::test_rule"),),
        )
        at_b = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=OTHER_TARGET_SHA,
            evidence=(evidence("tests/b.py::test_rule"),),
        )
        self.assertEqual(finding_dedupe_key(at_a), finding_dedupe_key(at_b))
        merged = dedupe_findings([at_a, at_b])
        self.assertEqual(len(merged), 1)
        # The first report owns the finding itself; both records keep their
        # own commit, and the target SHA never enters the dedupe key.
        self.assertEqual(merged[0].target_sha, TARGET_SHA)
        self.assertEqual(
            [(item.reference, item.target_sha) for item in merged[0].evidence],
            [
                ("tests/a.py::test_rule", TARGET_SHA),
                ("tests/b.py::test_rule", OTHER_TARGET_SHA),
            ],
        )

    def test_identical_evidence_on_two_targets_stays_two_records(self) -> None:
        # The same artifact observed on two commits is two bindings, not one
        # duplicate: folding it would silently drop a target.
        at_a = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=TARGET_SHA,
            evidence=(evidence("receipts/r2.json"),),
        )
        at_b = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=OTHER_TARGET_SHA,
            evidence=(evidence("receipts/r2.json"),),
        )
        merged = dedupe_findings([at_a, at_b])
        self.assertEqual(len(merged), 1)
        self.assertEqual(
            [(item.reference, item.target_sha) for item in merged[0].evidence],
            [
                ("receipts/r2.json", TARGET_SHA),
                ("receipts/r2.json", OTHER_TARGET_SHA),
            ],
        )

    def test_dedupe_single_target_still_collapses_identical_evidence(self) -> None:
        # With one target there is nothing to disambiguate, so identical proof
        # from two runs still collapses to one evidence record.
        first = finding("the guard runs after the write")
        duplicate = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=TARGET_SHA,
            evidence=(evidence(),),
        )
        merged = dedupe_findings([first, duplicate])
        self.assertEqual(len(merged), 1)
        self.assertEqual(len(merged[0].evidence), 1)
        self.assertEqual(merged[0].evidence[0].target_sha, TARGET_SHA)
        self.assertEqual(finding_dedupe_key(merged[0]), finding_dedupe_key(first))

    def test_dedupe_after_a_mixed_commit_merge_does_not_duplicate_proof(self) -> None:
        # A merge from another commit can sit between two reports of the same
        # commit. Binding is materialized before comparison, so the repeated
        # proof still collapses instead of surviving as a third record.
        at_a = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=TARGET_SHA,
            evidence=(evidence("tests/a.py::test_rule"),),
        )
        at_b = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=OTHER_TARGET_SHA,
            evidence=(evidence("tests/b.py::test_rule"),),
        )
        again_at_a = Finding(
            rule_id="late-guard",
            path="src/app.py",
            message="the guard runs after the write",
            target_sha=TARGET_SHA,
            evidence=(evidence("tests/a.py::test_rule"),),
        )
        merged = dedupe_findings([at_a, at_b, again_at_a])
        self.assertEqual(len(merged), 1)
        self.assertEqual(
            [(item.reference, item.target_sha) for item in merged[0].evidence],
            [
                ("tests/a.py::test_rule", TARGET_SHA),
                ("tests/b.py::test_rule", OTHER_TARGET_SHA),
            ],
        )


if __name__ == "__main__":
    unittest.main()
