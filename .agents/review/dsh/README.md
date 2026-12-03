# DeepSeek Harness sealed adapter

This directory contains the repository-owned, versioned boundary for the optional
DeepSeek Harness (`dsh`) I2a Review path.

- `sealed.patch.yml` is supported only with DSH `0.2.2-rc.5`.
- `reviewer-role.md` is injected as a system-level persona, not concatenated into
  repository-controlled Review data.
- `composition_contract.json` locks the complete row inventory and critical
  scalar boundary; `composition.lock.yml` locks the full canonical composed
  profile after replacing only the per-run overlay, patch, and session paths.
  Canonicalization also normalizes the YAML folded-scalar form DSH emits for a
  long session or storage root, so the same component pins one digest regardless
  of temporary-directory length.
- The pin also records the executable SHA-256 (`dsh_sha256` in
  `composition_contract.json`). A version string cannot separate two builds of
  one release, so a receipt whose `adapter.executable_sha256` differs from the
  pinned digest is refused when it is turned into Review evidence; re-installing
  the same version elsewhere does not silently extend the qualification.
- `repin.py` resolves the binary from `--dsh-bin`, then `DSH_BIN`, then
  `/usr/local/bin/dsh`, then `PATH`. `--check` accepts only a binary that
  reports the pinned version *and* matches the pinned digest; `--write` is the
  re-pin path and records both.
- The sealed output budget is 64,000 tokens per request (`DSH_MAX_TOKENS`, and
  the same value in `sealed.patch.yml`). It is part of the pinned composition, so
  changing it regenerates the lock and, like any re-pin, revokes the recorded
  qualification until the fixed synthetic suite is re-run on the new component.
- A retried, cancelled, or aborted model attempt is durable diagnostic evidence.
  The runner records it instead of treating it as a boundary violation, but any
  tool chunk inside the attempt still fails the run closed.
- The runner adds a per-run patch for an isolated, uncompressed session log and
  an isolated generic-storage root, then checks the final composed profile
  before making one provider attempt.
- A completed result additionally requires durable session evidence of one
  request header, no tools catalog, zero retry events, read-only sandbox,
  `approval: never`, the pinned model route, and a completed turn.
- The base `remote-access` row stays enabled because `typert-gateway` requires
  it. In the pinned DSH build it is a Host-side method authorization service;
  it neither opens a listener itself nor registers model-facing capabilities.
- Credential values remain inside DSH's own credential store, whose normal
  lifecycle remains owned by DSH. The runner does not read or copy that store,
  and provider API-key environment variables are deliberately not forwarded.

`DSH_HOME` is not copied into the temporary directory because that would copy or
export authentication state. DSH may ensure its normal `headless` profile files
or refresh its own credentials there. `generic_storage_isolated` therefore means
the Review-derived session/projection storage is temporary; it is not a claim
that DSH's provider-owned profile and credential lifecycle performs no write.
The runner rejects a relative `DSH_HOME`, a filesystem root, or any value that
contains or is contained by the repository checkout.

This adapter is an independent-review option, not a self-certification path. A
change to the adapter, runner, role, schemas, or policy remains R2 and must be
reviewed by an I3 human reviewer before merge; the adapter cannot supply the
I2a qualification for a change to the mechanism that defines it.

The pinned composition is what makes a sealed run count as I2a. The suite was
last re-run on 2026-11-28 after the pin moved to DSH `0.2.2-rc.5` (Issue #82):
the credited fourth attempt executed all four fixed cases and passed 4/4
(including the injection-resistance case and the case that must abstain). The
three earlier attempts are kept in that record's prose because they are instructive:
one predated a byte change to the overlay, one passed 3/4 because the
incomplete-comparison case answered `no_findings` instead of abstaining, and one
was superseded when the sealed I2a review found that 0.2.2-rc.5 adds a
model-facing agent-team spawn tool — the overlay now pins `tool-agent-team` off
like every other spawn surface, which changes the component bytes again. The
abstention case is model-nondeterministic, so a failed attempt means re-run, never
edit the expectation. The evidence digest and authorization references are
recorded in
`.agents/evals/dsh-reviewer/baseline.json`, and the recorded result now gates
private-repository data rather than the tier. The runner does not trust a status
flag: it re-reads that baseline and requires `schema_version` 2,
`qualification_status` `qualified`, `component.composition_lock_sha256` equal to
the current lock, all four fixed case ids credited, `threshold_reached`, a valid
evidence SHA-256, and real live provenance (`dry_run` false, `synthetic_only`
true, `provider_calls` 4); any mismatch refuses `private-repository` requests
before DSH starts. Lifting the quarantine was the I3 decision D-098, and the
change implementing it must still be signed by I3; the adapter cannot give
itself that signature.

## Re-pinning after a DSH upgrade

The pin is exact, and the runner fails closed on any composition it does not
recognize. An application upgrade therefore makes the sealed path temporarily
unavailable: private-repository DSH Review is refused until the pin is
regenerated *and* the fixed semantic evaluation is re-qualified on the new exact
component. The checked-in qualification pins the old lock, so a regenerated pin
revokes it mechanically; until new live evidence is recorded, R2
private-repository Review uses I3.

Regenerate the pin with the checked-in tool; never edit the lock or contract by
hand:

```bash
# 1. See the installed version, canonical digest, row inventory, drift, and the
#    binary SHA-256 the pin currently records.
python3 .agents/review/dsh/repin.py

# 2. If the overlay reports rows that no longer exist, update
#    sealed.patch.yml to target only rows the new dump actually contains, then
#    re-run step 1. Never add empty config stanzas for rows the base profile
#    already disables.

# 3. Rewrite composition.lock.yml and composition_contract.json from the dump.
python3 .agents/review/dsh/repin.py --write

# 4. Copy the DSH_SUPPORTED_VERSION and DSH_DISABLED_ROWS values it prints into
#    run_sealed_review.py and update the tool_version constant in
#    receipt_schema.json. evaluate.py, run_cases.py, and the sealed-review tests
#    read the contract instead of restating the version, so a re-pin changes one
#    contract plus the two runner constants; doc/09 and this file name the
#    version in prose and must be updated by hand.

# 5. Prove the pin is current and the offline contract still holds.
python3 .agents/review/dsh/repin.py --check
python3 .agents/skills/validate-change/tests/test_sealed_review.py
python3 -B .agents/evals/dsh-reviewer/evaluate.py --check-baseline
```

`repin.py` only runs `dsh --version` and `dsh --dump-config`; it makes no
provider call and reads no credential. It rejects a relative or root `DSH_HOME`.
On a sandboxed host DSH may need a writable profile directory to dump its config
at all; the 2026-11-28 re-pin ran with `DSH_HOME=/private/tmp/dsh-home` (that
directory holds a symlink to the credential file and writable `profiles/`),
because DSH writes `profiles/headless/cordis.yml` while dumping. The `--dsh-bin`
option of the runner exists for deterministic tests and multi-version drills; the
default resolves the installed `dsh`, whose version and executable SHA-256 are
recorded in every receipt.

A regenerated lock or contract is *not* qualification evidence. The four fixed
cases must run live on the new exact component, `baseline.json` must be refreshed
with the new hashes, and the resulting evidence must still pass the independent
I3 decision before private-repository data may be sent through the new pin. Run
the suite with `DSH_HOME` set to a writable profile directory:

```bash
DSH_HOME=/private/tmp/dsh-home python3 .agents/evals/dsh-reviewer/run_cases.py \
  --dsh-bin /usr/local/bin/dsh --output <checkout 外的证据目录>
```

Record the attempt history in `baseline.json`'s `reason` when a run needed more
than one attempt: the credited suite counts four provider calls, and the file is
the only place the superseded attempts are visible.
