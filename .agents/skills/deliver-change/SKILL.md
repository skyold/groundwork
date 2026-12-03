---
name: deliver-change
description: Deliver a material Groundwork Requirement or scoped Change Issue through an authorized Work Graph, risk-based verification, review, and PR acceptance handoff. Use for repository writes, not read-only analysis.
---

# Deliver a Repository Change

Read the root `AGENTS.md`, `doc/08_ai_development_operating_model.md`, and `doc/09_local_verification_and_review_resilience.md` before acting. This skill supplies the implementation workflow; the root file owns safety and risk classification, while `$validate-change` owns independent verification.

## Establish the contract

1. Resolve the human-owned top-level Requirement or a genuinely standalone Change Issue. If the user has authorized a clear repository outcome and no contract exists, create one within that scope.
2. Preserve the raw request and record the desired outcome, human acceptance scenarios, scope, non-goals, type, priority, risk level, acceptance oracle, validation plan, dependencies, permissions, budget, stopping conditions, and decision/ADR impact.
3. Freeze a Delegation Envelope before editing: Requirement version, allowed/prohibited scope, risk ceiling, data/tool/write permissions, maximum WorkItems/durable Issues/Findings, budgets, permitted state transitions, closure authorities, auto-close policies, reopen rules, and escalation triggers.
4. Build the smallest useful Work Graph. Keep steps that can finish in the current run/parent PR as controller WorkItems; create a durable GitHub Issue only for cross-run recovery, independent scheduling, long-term tracking, external decisions, collaboration, or repair outside the parent PR.
5. Check queue eligibility before editing with the deterministic entry point: `python3 .agents/skills/deliver-change/scripts/intake_readiness.py --issue <N>` (add `--risk-approved-by <name>` only when a human has actually confirmed an R2/R3 risk level). Exit 0 means `ADMISSIBLE`; 1 means `NOT_ADMISSIBLE` or `NEEDS_HUMAN` and names the missing item; 2 means the snapshot or input was `UNAVAILABLE` and never counts as a pass. Treat any `UNKNOWN` check as a human decision still owed, and re-run the command after the contract or risk approval changes.
6. Check for duplicates, an active Claim, an existing branch, and an open PR covering the same work. Explicit user dispatch authorizes only the eligible Requirement envelope; it cannot override missing contracts or risk gates.
7. Inspect `git status`, the current branch, the base revision, and relevant project documents. Preserve unrelated user changes.
8. Stop for user direction when the requested outcome depends on an unresolved product, capital, risk, legal, or production decision. Do not convert a proposed default into approval or hide it in an Agent-created child Issue.

## Isolate and implement

1. Create one auditable Claim for the selected WorkItem/Issue: record its parent Requirement/envelope version, run/owner, base SHA, branch/worktree, attempt, budget, and lease or expected handoff. If automation does not yet implement Claim metadata, explicit dispatch plus a unique branch/PR is the temporary Claim; do not claim that the E1 controller exists.
2. Use the configured auditable branch prefix and never work directly on `main`. Name it `<agent-id>/<requirement-or-issue-number>-<short-slug>` (for example `codex/`, `claude/`, or `dsh/`); the prefix identifies the Agent for traceability, grants no authority, and the Claim check treats every prefix alike. Default to one Requirement, one main delivery branch, and one PR; child WorkItems converge there unless release, risk, or isolation needs require another PR.
3. For non-trivial work, record the intended approach, assumptions, Work Graph, budget, and stopping conditions before editing.
4. Establish or confirm the acceptance oracle before implementation. Make the smallest coherent change that satisfies it, including necessary tests, documentation, migrations, evaluation artifacts, and runbook changes.
5. Stop and update the Issue before continuing if implementation expands scope, changes risk, alters acceptance, or exposes a new blocking decision. Do not edit acceptance criteria merely to fit the implementation.
6. Within the envelope, the development Agent may create, deduplicate, absorb, cancel, resolve, or reopen WorkItems and the necessary durable child Issues. A child may only inherit or tighten parent scope, risk, permissions, and budget. `created_by=agent` alone never grants closure authority.
7. Development subagents may handle independent research, tests, or read-only review when authorized and available. Do not assign overlapping file edits; the primary Agent owns integration. Codex-specific behavior must not leak into the generic Agent role contract.

## Verify

During development, run the baseline check as needed:

```bash
python3 .agents/skills/deliver-change/scripts/check_repo.py
```

After committing, use a clean checkout at the exact head SHA and run the final local gate:

```bash
python3 .agents/skills/deliver-change/scripts/verify_repo.py \
  --risk <R0|R1|R2|R3> \
  --target HEAD \
  --output <path-outside-checkout>
```

Run every additional test required by the changed subsystem. Bind evidence to the exact commit/tree and record:

- exact command;
- pass/fail result;
- what the check covers;
- any skipped or unavailable check and its reason.

Fix failures caused by the change and rerun the complete final gate on the new SHA. Never report a check as passed because it is absent, skipped, expected to pass, green on another commit, or green only in another environment. Distinguish `passed`, `failed`, `timed_out`, `skipped`, `not applicable`, and `unavailable`. Record the receipt digest in the PR and retain the receipt outside the checkout.

## Review the actual diff

Review from the Issue acceptance criteria and `git diff`, not from the implementation narrative. Check at least:

- behavior and backwards compatibility;
- safety and authorization boundaries;
- state transitions, idempotency, concurrency, timeout and recovery;
- data provenance, time semantics and auditability;
- secret, privacy and prompt-injection exposure;
- missing negative, fault, replay, migration or evaluation tests;
- documentation and decision drift.

Author review is I0, not independent validation. After opening a PR, hand the immutable head SHA to `$validate-change`. Select the required I1/I2a/I3 path from the risk table; Codex GitHub Review is optional. Provide the Issue, raw diff, and source context, but not the desired verdict. If one Reviewer is unavailable, record it and switch to the next qualifying path instead of repeatedly retrying the same service.

Route findings explicitly:

- Repair a current-scope blocker only after it is recorded and accepted; preserve its regression evidence in the Validation Run and PR.
- Create a linked Finding Issue only when durable cross-run or out-of-parent-PR work is required; do not turn every candidate observation into a human-maintained Issue.
- Link duplicate findings to the original Issue.
- Do not let a finding automatically change priority, readiness, risk, acceptance, or merge approval.
- The implementation Agent cannot unilaterally close a validator-owned Finding. `finding-resolved` requires the original reproduction, a repair SHA, independent regression evidence, and validator disposition.

## Handoff through a PR

1. Recheck branch scope and commit only intended files with a descriptive message.
2. Push the independent branch and open a Draft PR against `main`.
3. Use `Refs #<top-level-number>` and complete the repository PR template with actual evidence, exact SHA, Requirement/envelope/Work Graph traceability, budget/stop status, and remaining uncertainty.
4. Treat the local receipt as the only authoritative deterministic gate. External CI is not a pipeline node (D-096: the GitHub Actions workflow was removed on 2026-11-08); do not wait for it, and never present a platform failure as a code failure or as a pass.
5. Reconcile every real failure from any environment actually executed and every local/second-environment discrepancy. A second environment's green result never overrides a local failure, and its absence never replaces the local receipt. For a second-environment check, run the same manifest on another host or isolated container and record the SHA, manifest hash, and differences.
6. Prepare an Acceptance Packet bound to the immutable candidate: Requirement version, human test steps and expected results, deterministic receipt, independent Review, WorkItem/durable Issue dispositions, Closure/ReopenEvents, uncovered risk, limitations, rollback, and the exact human decision requested.
7. A durable child Issue may be closed only when its predeclared `closure_authority` and `auto_close_policy` allow it and the required evidence exists. Use an idempotent operation key; if the GitHub result is unknown, query before retrying. Record one of `completed`, `duplicate`, `absorbed`, `superseded`, `cancelled`, `obsolete`, or independently confirmed `finding-resolved`, plus reopen triggers.
8. Stop on two no-progress repair rounds, repeated identical failures, exhausted WorkItem/Issue budget, target drift, unknown external write/closure state, closure-policy conflict, suspected secret exposure, or exhaustion of every Review path that satisfies the risk level. Provide the engineer with the last known SHA, attempts, evidence, cost, options, and smallest decision needed.
9. Do not let child closure imply Requirement acceptance. Do not merge, deploy, close the top-level Requirement or an unauthorized human/governance/risk Issue, introduce real credentials, or perform a real-money action unless the user explicitly authorizes that specific action and all applicable gates pass. Within the E1 merge envelope recorded in `doc/adr/ADR-012-e1-standing-authorization-envelope.md` (D-102), that envelope is the user's explicit authorization for the precise merge action class it defines, but only when every condition of ADR-012 section 2 is evidenced, including the effectiveness, non-revocation, non-expiry and non-suspension check of section 6. The envelope does not authorize I2 data egress: each I2 run still requires explicit user authorization for that PR and run count (ADR-012 section 4 fixes only the data scope and run constraints). Never apply the completed-Review condition of section 2 to the act of launching that Review. The envelope never covers R3, real funds, credentials, deployment, scope changes, or actions outside Issue #29.

The handoff is complete when the PR contains a reviewable diff, a passing local receipt and digest, the qualifying independent Review path, optional second-environment status, Work Graph and Issue dispositions, remaining risks, rollback guidance, and a complete Requirement → envelope → WorkItem/Issue → commit → PR → validation → Acceptance Packet trace. The human engineer can then inspect the final outcome without reviewing every internal work item.
