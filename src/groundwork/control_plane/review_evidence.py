"""Review evidence: derive trustworthy Review facts from sealed artifacts.

The control plane records Review facts as opaque status and report digests. This
module is the deterministic derivation layer in front of that record: it accepts
exactly two sources and refuses everything else instead of guessing.

* a completed sealed DSH (I2a) receipt plus the report bytes it delivered, whose
  composition lock, adapter identity, read-only boundaries and target binding
  are all checked against the pinned composition contract; or
* an explicit human I3 approval record that names the same head SHA, base SHA
  and authoring run.

Identity is normalized (NFKC, collapsed whitespace, case folding) before the
finding set is compared, so a rerun cannot smuggle the first attempt's findings
back in through full-width characters or spacing. Same-family review is allowed
under ADR-013: independence is the isolated reviewer session, not a different
vendor. The reviewer run must still differ from the authoring run.

Anything ambiguous -- an unknown verdict, a report whose bytes do not match the
receipt, a duplicate finding, a receipt that mixes a failure diagnostic with a
verdict, a changed report during the read -- raises `InvalidReviewInput`.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .errors import InvalidReviewInput
from .review import REQUIRED_REVIEW, REVIEW_TIERS

REVIEW_EVIDENCE_VERSION = "review-evidence-v1"
SEALED_EVIDENCE_TIER = "I2a"
HUMAN_EVIDENCE_TIER = "I3"
SEALED_VERDICTS = ("findings", "no_findings")
HUMAN_DECISIONS = ("approved",)
MAX_FINDINGS = 5
_COMPOSITION_ADAPTER = "dsh"
_SHA_LENGTH = 40
_DIGEST_LENGTH = 64


@dataclass(frozen=True)
class ReviewEvidence:
    """One validated Review attempt, bound to a head SHA and an authoring run."""

    tier: str
    verdict: str
    head_sha: str
    base_sha: str
    author_run_id: str
    reviewer_id: str
    report_digest: str
    findings: tuple[str, ...] = ()
    receipt_digest: str | None = None
    composition_digest: str | None = None
    approved_by: str | None = None
    version: str = REVIEW_EVIDENCE_VERSION

    @property
    def approved(self) -> bool:
        """True when this attempt itself clears the author's head SHA."""
        return self.verdict in ("no_findings", "approved")


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidReviewInput(f"{label} must be a non-empty string")
    return value.strip()


def _sha(value: object, label: str) -> str:
    text = _text(value, label)
    if len(text) != _SHA_LENGTH or any(char not in "0123456789abcdef" for char in text):
        raise InvalidReviewInput(f"{label} must be a full lowercase 40-hex SHA")
    return text


def _digest(value: object, label: str) -> str:
    text = _text(value, label)
    if len(text) != _DIGEST_LENGTH or any(char not in "0123456789abcdef" for char in text):
        raise InvalidReviewInput(f"{label} must be a 64-hex digest")
    return text


def _mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise InvalidReviewInput(f"{label} must be an object")
    return value


def normalize_text(text: str) -> str:
    """Normalize text for identity comparison, never for display."""
    normalized = unicodedata.normalize("NFKC", text)
    return " ".join(normalized.split()).casefold()


def finding_identity(finding: object) -> str:
    """Return the normalized identity of one report finding.

    Two findings with the same file, line and normalized title are the same
    finding even when the raw bytes differ, which is what makes a carried-over
    rerun detectable.
    """
    record = _mapping(finding, "review finding")
    path = normalize_text(_text(record.get("file"), "finding file")).replace("\\", "/")
    line = record.get("line")
    if not isinstance(line, int) or isinstance(line, bool) or line < 1:
        raise InvalidReviewInput("finding line must be a positive integer")
    title = normalize_text(_text(record.get("title"), "finding title"))
    return f"{path}:{line}:{title}"


def _finding_identities(report: Mapping[str, object], verdict: str) -> tuple[str, ...]:
    findings = report.get("findings")
    if not isinstance(findings, list):
        raise InvalidReviewInput("the review report has no findings list")
    if verdict == "no_findings":
        if findings:
            raise InvalidReviewInput(
                "the review report declares no_findings but lists findings"
            )
        return ()
    if not findings:
        raise InvalidReviewInput("the review report declares findings but lists none")
    if len(findings) > MAX_FINDINGS:
        raise InvalidReviewInput(f"the review report lists more than {MAX_FINDINGS} findings")
    identities = [finding_identity(finding) for finding in findings]
    if len(set(identities)) != len(identities):
        raise InvalidReviewInput(
            "the review report repeats a finding identity after normalization"
        )
    return tuple(sorted(identities))


def _composition_expectations(
    composition: Mapping[str, object],
) -> tuple[str, dict[str, object], str]:
    contract = _mapping(composition, "the sealed composition contract")
    canonical = _digest(
        contract.get("canonical_composition_sha256"),
        "the sealed composition canonical digest",
    )
    binary = _digest(
        contract.get("dsh_sha256"), "the sealed composition binary digest"
    )
    expected = {
        "provider": contract.get("provider"),
        "model": contract.get("model"),
        "reasoning_effort": contract.get("reasoning_effort"),
        "tool_version": contract.get("dsh_version"),
    }
    for name, value in expected.items():
        _text(value, f"the sealed composition {name}")
    return canonical, expected, binary


def _check_adapter(
    adapter: Mapping[str, object],
    canonical: str,
    expected: Mapping[str, object],
    binary: str,
) -> None:
    if adapter.get("name") != _COMPOSITION_ADAPTER:
        raise InvalidReviewInput(
            "the review adapter is not the sealed DSH composition; "
            "a cross-vendor review is not R2 evidence"
        )
    lock = _digest(adapter.get("composition_lock_sha256"), "the review composition lock")
    if lock != canonical:
        raise InvalidReviewInput(
            "the review composition lock is not the pinned canonical composition"
        )
    declared = adapter.get("canonical_composition_sha256")
    if (
        declared is not None
        and _digest(declared, "the review canonical composition") != canonical
    ):
        raise InvalidReviewInput("the review adapter records a different canonical composition")
    for name, value in expected.items():
        if adapter.get(name) != value:
            raise InvalidReviewInput(
                f"the review adapter {name} does not match the pinned composition"
            )
    executable = _digest(adapter.get("executable_sha256"), "the review executable")
    if executable != binary:
        raise InvalidReviewInput(
            "the review executable is not the pinned DSH build"
        )


def _check_boundaries(boundaries: Mapping[str, object]) -> None:
    if boundaries.get("sandbox") != "read-only":
        raise InvalidReviewInput("the review was not run in a read-only sandbox")
    if boundaries.get("approval_policy") != "never":
        raise InvalidReviewInput("the review ran with an interactive approval policy")
    if "observed_tool_calls" not in boundaries:
        raise InvalidReviewInput("the review receipt records no tool-call observation")
    observed = boundaries["observed_tool_calls"]
    if isinstance(observed, bool) or not isinstance(observed, int) or observed != 0:
        raise InvalidReviewInput("the review observed tool calls in a read-only run")


def _schema_version(record: Mapping[str, object], label: str) -> None:
    version = record.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise InvalidReviewInput(f"{label} has an unknown schema version")


def _check_target(
    target: Mapping[str, object],
    *,
    head_sha: str,
    base_sha: str,
    merge_base_sha: str | None = None,
) -> None:
    merge_base = base_sha if merge_base_sha is None else merge_base_sha
    if _sha(target.get("head_sha"), "the review target head") != head_sha:
        raise InvalidReviewInput("the review target head differs from the reviewed SHA")
    if _sha(target.get("base_sha"), "the review target base") != base_sha:
        raise InvalidReviewInput("the review target base differs from the reviewed base")
    if _sha(target.get("merge_base_sha"), "the review merge base") != merge_base:
        raise InvalidReviewInput("the review merge base differs from the reviewed merge base")
    if target.get("complete_comparison") is not True:
        raise InvalidReviewInput("the review did not compare the complete target diff")
    changed = target.get("changed_files")
    if (
        not isinstance(changed, list)
        or not changed
        or any(not isinstance(item, str) or not item for item in changed)
        or len(set(changed)) != len(changed)
    ):
        raise InvalidReviewInput("the review changed-files list is empty or malformed")


def _check_report(
    receipt: Mapping[str, object], report_bytes: bytes
) -> tuple[str, tuple[str, ...]]:
    result = _mapping(receipt.get("result"), "the review receipt result")
    if result.get("report_written") is not True:
        raise InvalidReviewInput("the review receipt records no delivered report")
    digest = _digest(result.get("report_sha256"), "the review report digest")
    if hashlib.sha256(report_bytes).hexdigest() != digest:
        raise InvalidReviewInput("the review report digest does not match the report bytes")
    length = result.get("report_bytes")
    if not isinstance(length, int) or isinstance(length, bool) or length != len(report_bytes):
        raise InvalidReviewInput("the review report byte count does not match the report bytes")
    if result.get("diagnostic_code") != "completed":
        raise InvalidReviewInput(
            "the review receipt carries a failure diagnostic instead of a clean run"
        )
    verdict = result.get("verdict")
    if verdict not in SEALED_VERDICTS:
        raise InvalidReviewInput("the review receipt has no usable verdict")
    try:
        report = json.loads(report_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidReviewInput(f"the review report is not valid UTF-8 JSON: {exc}") from exc
    report = _mapping(report, "the review report")
    _schema_version(report, "the review report")
    if report.get("verdict") != verdict:
        raise InvalidReviewInput("the review receipt verdict differs from the report")
    return verdict, _finding_identities(report, verdict)


def derive_sealed_evidence(
    receipt: object,
    report_bytes: bytes,
    *,
    composition: Mapping[str, object],
    head_sha: str,
    base_sha: str,
    author_run_id: str,
    merge_base_sha: str | None = None,
    reread: Callable[[], bytes] | None = None,
) -> ReviewEvidence:
    """Derive I2a evidence from a sealed receipt and its delivered report.

    `reread` is the read-then-verify step: when supplied it is called after the
    receipt and report have been validated, and its bytes must still equal the
    report that was validated. A mismatch means the report changed under the
    reader and the evidence is refused.
    """
    author_run = _text(author_run_id, "the authoring run id")
    record = _mapping(receipt, "the review receipt")
    _schema_version(record, "the review receipt")
    if record.get("status") != "completed":
        raise InvalidReviewInput("the review receipt is not completed")
    canonical, expected, binary = _composition_expectations(composition)
    _check_adapter(
        _mapping(record.get("adapter"), "the review adapter"),
        canonical,
        expected,
        binary,
    )
    _check_boundaries(_mapping(record.get("boundaries"), "the review boundaries"))
    reviewer_run = _text(record.get("run_id"), "the review run id")
    if reviewer_run == author_run:
        raise InvalidReviewInput("the reviewer run is the authoring run")
    _check_target(
        _mapping(record.get("target"), "the review target"),
        head_sha=head_sha,
        base_sha=base_sha,
        merge_base_sha=merge_base_sha,
    )
    receipt_digest = hashlib.sha256(
        json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    verdict, findings = _check_report(record, report_bytes)
    if reread is not None and reread() != report_bytes:
        raise InvalidReviewInput("the review report changed while it was being read")
    return ReviewEvidence(
        tier=SEALED_EVIDENCE_TIER,
        verdict=verdict,
        head_sha=head_sha,
        base_sha=base_sha,
        author_run_id=author_run,
        reviewer_id=reviewer_run,
        report_digest=hashlib.sha256(report_bytes).hexdigest(),
        findings=findings,
        receipt_digest=receipt_digest,
        composition_digest=canonical,
    )


def derive_human_evidence(
    approval: object,
    *,
    head_sha: str,
    base_sha: str,
    author_run_id: str,
) -> ReviewEvidence:
    """Derive I3 evidence from an explicit human approval record."""
    author_run = _text(author_run_id, "the authoring run id")
    head = _sha(head_sha, "the reviewed head SHA")
    base = _sha(base_sha, "the reviewed base SHA")
    record = _mapping(approval, "the human approval record")
    if record.get("tier") != HUMAN_EVIDENCE_TIER:
        raise InvalidReviewInput("a human approval is I3 evidence")
    decision = record.get("decision")
    if decision not in HUMAN_DECISIONS:
        raise InvalidReviewInput("the human approval is not an approval")
    if _sha(record.get("head_sha"), "the approved head") != head:
        raise InvalidReviewInput("the human approval names a different head SHA")
    if _sha(record.get("base_sha"), "the approved base") != base:
        raise InvalidReviewInput("the human approval names a different base SHA")
    if _text(record.get("author_run_id"), "the approved authoring run") != author_run:
        raise InvalidReviewInput("the human approval names a different authoring run")
    reviewer = _text(record.get("reviewer"), "the human reviewer")
    if reviewer == author_run:
        raise InvalidReviewInput("the human reviewer is the authoring run")
    _text(record.get("approval_ref"), "the human approval reference")
    _text(record.get("approved_at"), "the human approval time")
    return ReviewEvidence(
        tier=HUMAN_EVIDENCE_TIER,
        verdict="approved",
        head_sha=head,
        base_sha=base,
        author_run_id=author_run,
        reviewer_id=reviewer,
        report_digest=_digest(record.get("report_digest"), "the human approval report digest"),
        approved_by=reviewer,
    )


def verify_evidence(
    evidence: ReviewEvidence,
    *,
    risk: str,
    head_sha: str,
    base_sha: str,
    author_run_id: str,
) -> None:
    """Re-check a stored evidence record against the current subject.

    Called on the read path, after the record has been persisted, so a record
    that was moved to a different SHA, base or authoring run is refused even if
    it was accepted once.
    """
    author_run = _text(author_run_id, "the authoring run id")
    head = _sha(head_sha, "the reviewed head SHA")
    base = _sha(base_sha, "the reviewed base SHA")
    required = REQUIRED_REVIEW.get(risk)
    if required is None:
        raise InvalidReviewInput(f"unknown risk level {risk!r}")
    if evidence.head_sha != head:
        raise InvalidReviewInput("the review evidence is bound to a different head SHA")
    if evidence.base_sha != base:
        raise InvalidReviewInput("the review evidence is bound to a different base SHA")
    if evidence.author_run_id != author_run:
        raise InvalidReviewInput("the review evidence is bound to a different authoring run")
    order = {tier: index for index, tier in enumerate(REVIEW_TIERS)}
    if evidence.tier not in order:
        raise InvalidReviewInput(f"unknown review tier {evidence.tier!r}")
    if order[evidence.tier] < order[required]:
        raise InvalidReviewInput(
            f"review tier {evidence.tier} is weaker than the required {required} for {risk}"
        )


__all__ = [
    "HUMAN_DECISIONS",
    "HUMAN_EVIDENCE_TIER",
    "MAX_FINDINGS",
    "REVIEW_EVIDENCE_VERSION",
    "SEALED_EVIDENCE_TIER",
    "SEALED_VERDICTS",
    "ReviewEvidence",
    "derive_human_evidence",
    "derive_sealed_evidence",
    "finding_identity",
    "normalize_text",
    "verify_evidence",
]
