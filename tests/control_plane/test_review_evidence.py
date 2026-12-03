#!/usr/bin/env python3
"""Behavioural tests for deriving review evidence from sealed artifacts."""

from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from groundwork.control_plane import (  # noqa: E402
    InvalidReviewInput,
    REVIEW_EVIDENCE_VERSION,
    ReviewEvidence,
    derive_human_evidence,
    derive_sealed_evidence,
    finding_identity,
    normalize_text,
    verify_evidence,
)

HEAD = "a" * 40
BASE = "b" * 40
AUTHOR_RUN = "run-author-1"
REVIEWER_RUN = "run-review-1"
CONTRACT = json.loads(
    (ROOT / ".agents" / "review" / "dsh" / "composition_contract.json").read_text(
        encoding="utf-8"
    )
)
CANONICAL = CONTRACT["canonical_composition_sha256"]
REPORT_DIGEST = "c" * 64


def report(verdict: str = "no_findings", findings=(), *, schema_version: int = 1) -> bytes:
    return json.dumps(
        {
            "schema_version": schema_version,
            "verdict": verdict,
            "findings": list(findings),
        }
    ).encode("utf-8")


def finding(file: str = "src/app.py", line: int = 10, title: str = "Unused import"):
    return {"file": file, "line": line, "title": title}


def verdict_of(payload: bytes) -> str:
    try:
        return json.loads(payload)["verdict"]
    except (ValueError, KeyError, TypeError):
        return "no_findings"


def receipt(report_bytes: bytes = b"", **overrides):
    payload = report_bytes or report()
    values = {
        "schema_version": 1,
        "run_id": REVIEWER_RUN,
        "status": "completed",
        "adapter": {
            "name": "dsh",
            "composition_lock_sha256": CANONICAL,
            "canonical_composition_sha256": CANONICAL,
            "provider": CONTRACT["provider"],
            "model": CONTRACT["model"],
            "reasoning_effort": CONTRACT["reasoning_effort"],
            "tool_version": CONTRACT["dsh_version"],
            "executable_sha256": CONTRACT["dsh_sha256"],
        },
        "boundaries": {
            "sandbox": "read-only",
            "approval_policy": "never",
            "observed_tool_calls": 0,
        },
        "target": {
            "head_sha": HEAD,
            "base_sha": BASE,
            "merge_base_sha": BASE,
            "complete_comparison": True,
            "changed_files": ["src/app.py"],
        },
        "result": {
            "verdict": verdict_of(payload),
            "report_written": True,
            "report_sha256": hashlib.sha256(payload).hexdigest(),
            "report_bytes": len(payload),
            "diagnostic_code": "completed",
        },
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(values.get(key), dict):
            values[key] = {**values[key], **value}
        else:
            values[key] = value
    return values


class SealedEvidenceTests(unittest.TestCase):
    def derive(self, report_bytes: bytes, **kwargs):
        payload = report_bytes
        arguments = {
            "composition": CONTRACT,
            "head_sha": HEAD,
            "base_sha": BASE,
            "author_run_id": AUTHOR_RUN,
        }
        arguments.update(kwargs)
        return derive_sealed_evidence(receipt(payload), payload, **arguments)

    def test_derives_i2a_evidence_from_a_clean_sealed_run(self):
        payload = report()
        evidence = self.derive(payload)
        self.assertIsInstance(evidence, ReviewEvidence)
        self.assertEqual(evidence.tier, "I2a")
        self.assertEqual(evidence.verdict, "no_findings")
        self.assertTrue(evidence.approved)
        self.assertEqual(evidence.version, REVIEW_EVIDENCE_VERSION)
        self.assertEqual(evidence.head_sha, HEAD)
        self.assertEqual(evidence.base_sha, BASE)
        self.assertEqual(evidence.author_run_id, AUTHOR_RUN)
        self.assertEqual(evidence.reviewer_id, REVIEWER_RUN)
        self.assertEqual(evidence.report_digest, hashlib.sha256(payload).hexdigest())
        self.assertEqual(evidence.composition_digest, CANONICAL)
        self.assertEqual(len(evidence.receipt_digest), 64)

    def test_rejects_a_receipt_from_an_unpinned_build(self):
        payload = report()
        record = receipt(payload, adapter={"executable_sha256": "0" * 64})
        with self.assertRaises(InvalidReviewInput) as caught:
            derive_sealed_evidence(
                record,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )
        self.assertIn("not the pinned DSH build", str(caught.exception))

    def test_findings_are_normalized_sorted_and_not_approved(self):
        payload = report(
            "findings",
            [
                finding(title="Unused  Import"),
                finding(file="src/Other.py", line=4, title="Unreachable branch"),
            ],
        )
        evidence = self.derive(payload)
        self.assertFalse(evidence.approved)
        self.assertEqual(
            evidence.findings,
            ("src/app.py:10:unused import", "src/other.py:4:unreachable branch"),
        )

    def test_normalizes_full_width_finding_text(self):
        payload = report("findings", [finding(title="Ｕｎｕｓｅｄ　ｉｍｐｏｒｔ")])
        evidence = self.derive(payload)
        self.assertEqual(evidence.findings, ("src/app.py:10:unused import",))

    def test_rejects_a_receipt_that_is_not_completed(self):
        payload = report()
        bad = receipt(payload, status="failed")
        with self.assertRaisesRegex(InvalidReviewInput, "not completed"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_an_unknown_receipt_schema(self):
        payload = report()
        bad = receipt(payload, schema_version=2)
        with self.assertRaisesRegex(InvalidReviewInput, "schema version"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_cross_vendor_adapter(self):
        payload = report()
        bad = receipt(payload, adapter={"name": "codex"})
        with self.assertRaisesRegex(InvalidReviewInput, "sealed DSH composition"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_composition_lock_outside_the_pinned_digest(self):
        payload = report()
        bad = receipt(payload, adapter={"composition_lock_sha256": "d" * 64})
        with self.assertRaisesRegex(InvalidReviewInput, "not the pinned canonical"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_an_adapter_model_outside_the_pinned_composition(self):
        payload = report()
        bad = receipt(payload, adapter={"model": "deepseek-pro"})
        with self.assertRaisesRegex(InvalidReviewInput, "model does not match"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_writable_sandbox(self):
        payload = report()
        bad = receipt(payload, boundaries={"sandbox": "workspace-write"})
        with self.assertRaisesRegex(InvalidReviewInput, "read-only sandbox"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_an_interactive_approval_policy(self):
        payload = report()
        bad = receipt(payload, boundaries={"approval_policy": "on-request"})
        with self.assertRaisesRegex(InvalidReviewInput, "approval policy"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_receipt_that_records_no_tool_call_observation(self):
        payload = report()
        bad = receipt(payload)
        del bad["boundaries"]["observed_tool_calls"]
        with self.assertRaisesRegex(InvalidReviewInput, "no tool-call observation"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_receipt_that_observed_tool_calls(self):
        payload = report()
        bad = receipt(payload, boundaries={"observed_tool_calls": 1})
        with self.assertRaisesRegex(InvalidReviewInput, "observed tool calls"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_non_integer_tool_call_observation(self):
        payload = report()
        bad = receipt(payload, boundaries={"observed_tool_calls": False})
        with self.assertRaisesRegex(InvalidReviewInput, "observed tool calls"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_boolean_receipt_schema(self):
        payload = report()
        with self.assertRaisesRegex(InvalidReviewInput, "unknown schema version"):
            derive_sealed_evidence(
                receipt(payload, schema_version=True),
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_float_report_schema(self):
        payload = report("no_findings")
        payload = json.loads(payload)
        payload["schema_version"] = 1.0
        report_bytes = json.dumps(payload).encode("utf-8")
        with self.assertRaisesRegex(InvalidReviewInput, "unknown schema version"):
            derive_sealed_evidence(
                receipt(report_bytes),
                report_bytes,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_accepts_a_merge_base_that_is_not_the_base(self):
        payload = report()
        merge_base = "c" * 40
        record = receipt(payload, target={"merge_base_sha": merge_base})
        evidence = derive_sealed_evidence(
            record,
            payload,
            composition=CONTRACT,
            head_sha=HEAD,
            base_sha=BASE,
            merge_base_sha=merge_base,
            author_run_id=AUTHOR_RUN,
        )
        self.assertEqual(evidence.base_sha, BASE)

    def test_rejects_a_merge_base_outside_the_declared_one(self):
        payload = report()
        with self.assertRaisesRegex(InvalidReviewInput, "merge base differs"):
            self.derive(payload, merge_base_sha="c" * 40)

    def test_rejects_a_target_head_that_differs_from_the_reviewed_sha(self):
        payload = report()
        bad = receipt(payload, target={"head_sha": "e" * 40})
        with self.assertRaisesRegex(InvalidReviewInput, "head differs"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_an_incomplete_comparison(self):
        payload = report()
        bad = receipt(payload, target={"complete_comparison": False})
        with self.assertRaisesRegex(InvalidReviewInput, "complete target diff"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_an_empty_changed_files_list(self):
        payload = report()
        bad = receipt(payload, target={"changed_files": []})
        with self.assertRaisesRegex(InvalidReviewInput, "changed-files"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_the_authoring_run_as_the_reviewer(self):
        payload = report()
        bad = receipt(payload, run_id=AUTHOR_RUN)
        with self.assertRaisesRegex(InvalidReviewInput, "authoring run"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_whitespace_padded_authoring_run_as_the_reviewer(self):
        payload = report()
        bad = receipt(payload, run_id=AUTHOR_RUN)
        with self.assertRaisesRegex(InvalidReviewInput, "authoring run"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id="  " + AUTHOR_RUN + "\t",
            )

    def test_rejects_a_report_digest_that_differs_from_the_bytes(self):
        payload = report()
        bad = receipt(payload, result={"report_sha256": "d" * 64})
        with self.assertRaisesRegex(InvalidReviewInput, "digest does not match"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_report_byte_count_that_differs(self):
        payload = report()
        bad = receipt(payload, result={"report_bytes": len(payload) + 1})
        with self.assertRaisesRegex(InvalidReviewInput, "byte count"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_receipt_without_a_written_report(self):
        payload = report()
        bad = receipt(payload, result={"report_written": False})
        with self.assertRaisesRegex(InvalidReviewInput, "no delivered report"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_failure_diagnostic(self):
        payload = report()
        bad = receipt(payload, result={"diagnostic_code": "provider_timeout"})
        with self.assertRaisesRegex(InvalidReviewInput, "failure diagnostic"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_an_unavailable_verdict(self):
        payload = report()
        bad = receipt(payload, result={"verdict": "unavailable"})
        with self.assertRaisesRegex(InvalidReviewInput, "usable verdict"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_report_that_is_not_json(self):
        payload = b"not json"
        bad = receipt(payload, result={"verdict": "no_findings"})
        with self.assertRaisesRegex(InvalidReviewInput, "not valid UTF-8 JSON"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_report_verdict_that_differs_from_the_receipt(self):
        payload = report()
        bad = receipt(payload, result={"verdict": "findings"})
        with self.assertRaisesRegex(InvalidReviewInput, "verdict differs from the report"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_no_findings_with_a_listed_finding(self):
        payload = report("no_findings", [finding()])
        bad = receipt(payload)
        with self.assertRaisesRegex(InvalidReviewInput, "declares no_findings but lists"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_findings_verdict_with_an_empty_list(self):
        payload = report("findings", [])
        bad = receipt(payload)
        with self.assertRaisesRegex(InvalidReviewInput, "declares findings but lists none"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_more_than_five_findings(self):
        findings = [finding(file=f"src/f{index}.py") for index in range(6)]
        payload = report("findings", findings)
        bad = receipt(payload)
        with self.assertRaisesRegex(InvalidReviewInput, "more than 5"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_repeated_finding_identity_after_normalization(self):
        payload = report(
            "findings",
            [finding(title="Unused import"), finding(title="Ｕｎｕｓｅｄ　Ｉｍｐｏｒｔ")],
        )
        bad = receipt(payload)
        with self.assertRaisesRegex(InvalidReviewInput, "repeats a finding identity"):
            derive_sealed_evidence(
                bad,
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
            )

    def test_rejects_a_report_that_changes_while_it_is_read(self):
        payload = report()
        with self.assertRaisesRegex(InvalidReviewInput, "changed while it was being read"):
            derive_sealed_evidence(
                receipt(payload),
                payload,
                composition=CONTRACT,
                head_sha=HEAD,
                base_sha=BASE,
                author_run_id=AUTHOR_RUN,
                reread=lambda: report("findings", [finding()]),
            )

    def test_accepts_a_report_that_is_stable_on_reread(self):
        payload = report()
        evidence = derive_sealed_evidence(
            receipt(payload),
            payload,
            composition=CONTRACT,
            head_sha=HEAD,
            base_sha=BASE,
            author_run_id=AUTHOR_RUN,
            reread=lambda: payload,
        )
        self.assertTrue(evidence.approved)


class HumanEvidenceTests(unittest.TestCase):
    def approval(self, **overrides):
        values = {
            "tier": "I3",
            "decision": "approved",
            "head_sha": HEAD,
            "base_sha": BASE,
            "author_run_id": AUTHOR_RUN,
            "reviewer": "skyold",
            "approval_ref": "issuecomment-1",
            "approved_at": "2026-11-23T10:00:00+08:00",
            "report_digest": REPORT_DIGEST,
        }
        values.update(overrides)
        return values

    def derive(self, **overrides):
        return derive_human_evidence(
            self.approval(**overrides),
            head_sha=HEAD,
            base_sha=BASE,
            author_run_id=AUTHOR_RUN,
        )

    def test_derives_i3_evidence_from_an_approval(self):
        evidence = self.derive()
        self.assertEqual(evidence.tier, "I3")
        self.assertEqual(evidence.verdict, "approved")
        self.assertTrue(evidence.approved)
        self.assertEqual(evidence.approved_by, "skyold")
        self.assertEqual(evidence.report_digest, REPORT_DIGEST)
        self.assertIsNone(evidence.receipt_digest)

    def test_rejects_a_sealed_tier_as_a_human_approval(self):
        with self.assertRaisesRegex(InvalidReviewInput, "is I3 evidence"):
            self.derive(tier="I2a")

    def test_rejects_a_rejection_decision(self):
        with self.assertRaisesRegex(InvalidReviewInput, "not an approval"):
            self.derive(decision="rejected")

    def test_rejects_a_different_head_sha(self):
        with self.assertRaisesRegex(InvalidReviewInput, "different head SHA"):
            self.derive(head_sha="e" * 40)

    def test_rejects_a_different_authoring_run(self):
        with self.assertRaisesRegex(InvalidReviewInput, "different authoring run"):
            self.derive(author_run_id="run-other")

    def test_rejects_a_missing_approval_reference(self):
        with self.assertRaisesRegex(InvalidReviewInput, "approval reference"):
            self.derive(approval_ref="  ")

    def test_rejects_a_malformed_report_digest(self):
        with self.assertRaisesRegex(InvalidReviewInput, "64-hex"):
            self.derive(report_digest="short")

    def test_rejects_a_head_that_is_not_a_sha(self):
        with self.assertRaisesRegex(InvalidReviewInput, "40-hex"):
            self.derive(head_sha="HEAD-1")

    def test_rejects_a_base_that_is_not_a_sha(self):
        with self.assertRaisesRegex(InvalidReviewInput, "40-hex"):
            self.derive(base_sha="b" * 39)

    def test_rejects_the_authoring_run_as_the_reviewer(self):
        with self.assertRaisesRegex(InvalidReviewInput, "authoring run"):
            self.derive(reviewer=AUTHOR_RUN)


class VerifyEvidenceTests(unittest.TestCase):
    def evidence(self, tier: str) -> ReviewEvidence:
        return ReviewEvidence(
            tier=tier,
            verdict="no_findings" if tier == "I2a" else "approved",
            head_sha=HEAD,
            base_sha=BASE,
            author_run_id=AUTHOR_RUN,
            reviewer_id="reviewer-1",
            report_digest=REPORT_DIGEST,
        )

    def verify(self, tier: str, risk: str, **overrides):
        arguments = {
            "risk": risk,
            "head_sha": HEAD,
            "base_sha": BASE,
            "author_run_id": AUTHOR_RUN,
        }
        arguments.update(overrides)
        return verify_evidence(self.evidence(tier), **arguments)

    def test_accepts_i2a_for_r2(self):
        self.verify("I2a", "R2")

    def test_accepts_i3_for_r3(self):
        self.verify("I3", "R3")

    def test_accepts_i3_where_r2_is_enough(self):
        self.verify("I3", "R2")

    def test_rejects_i2a_for_r3(self):
        with self.assertRaisesRegex(InvalidReviewInput, "weaker than the required I3"):
            self.verify("I2a", "R3")

    def test_rejects_evidence_bound_to_another_head(self):
        with self.assertRaisesRegex(InvalidReviewInput, "different head SHA"):
            self.verify("I2a", "R2", head_sha="e" * 40)

    def test_rejects_evidence_bound_to_another_authoring_run(self):
        with self.assertRaisesRegex(InvalidReviewInput, "different authoring run"):
            self.verify("I2a", "R2", author_run_id="run-other")

    def test_rejects_an_unknown_risk_level(self):
        with self.assertRaisesRegex(InvalidReviewInput, "unknown risk level"):
            self.verify("I2a", "R4")


class NormalizationTests(unittest.TestCase):
    def test_normalize_text_folds_width_case_and_whitespace(self):
        self.assertEqual(normalize_text("  Ｕｎｕｓｅｄ\n\t Import  "), "unused import")

    def test_finding_identity_uses_forward_slashes(self):
        identity = finding_identity(
            {"file": "src\\App.py", "line": 3, "title": "Unused Import"}
        )
        self.assertEqual(identity, "src/app.py:3:unused import")

    def test_finding_identity_rejects_a_non_positive_line(self):
        with self.assertRaisesRegex(InvalidReviewInput, "positive integer"):
            finding_identity({"file": "src/app.py", "line": 0, "title": "x"})

    def test_finding_identity_rejects_an_empty_file(self):
        with self.assertRaisesRegex(InvalidReviewInput, "non-empty string"):
            finding_identity({"file": " ", "line": 1, "title": "x"})


if __name__ == "__main__":
    unittest.main()
