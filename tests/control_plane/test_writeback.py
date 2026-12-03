#!/usr/bin/env python3
"""Behavioural tests for the idempotent outbound write-back executor."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from groundwork.control_plane import (  # noqa: E402
    ControlPlaneError,
    ControlStore,
    OperationConflict,
    UnknownRecord,
    WritebackExecutor,
    WritebackFailed,
    WritebackNeedsReconciliation,
    WritebackOutcomeUnknown,
    WritebackTimeout,
    operation_key,
    payload_digest,
)

PAYLOAD = {"title": "E1 evidence 8", "labels": ["e1"]}
KIND = "issue.create"


class Transient(Exception):
    """An adapter-specific transient failure outside the builtin hierarchy."""


class FakeAdapter:
    """In-process stand-in for a GitHub-like client."""

    def __init__(self, delay_seconds: float = 0.0) -> None:
        self.objects: dict[str, dict[str, object]] = {}
        self.create_calls = 0
        self.lookup_calls = 0
        self.calls: list[str] = []
        self.timeout_next = False
        self.malformed_lookup = False
        self.lookup_failure: Exception | None = None
        self.failure: Exception | None = None
        self.delay_seconds = delay_seconds

    def lookup(self, marker: str):
        self.lookup_calls += 1
        self.calls.append("lookup")
        if self.lookup_failure is not None:
            raise self.lookup_failure
        if self.malformed_lookup:
            return "not-a-mapping"
        return self.objects.get(marker)

    def create(self, marker: str, payload):
        self.create_calls += 1
        self.calls.append("create")
        if self.delay_seconds:
            time.sleep(self.delay_seconds)
        if self.timeout_next:
            self.timeout_next = False
            raise WritebackTimeout("simulated timeout")
        if self.failure is not None:
            raise self.failure
        record = {"number": len(self.objects) + 1, "title": payload.get("title")}
        self.objects[marker] = record
        return record


class BlockingAdapter(FakeAdapter):
    """FakeAdapter that parks inside an adapter call until released."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block_lookup = False
        self.block_create = False

    def lookup(self, marker: str):
        if self.block_lookup:
            self.entered.set()
            if not self.release.wait(10):
                raise RuntimeError("the test adapter was never released")
        return super().lookup(marker)

    def create(self, marker: str, payload):
        if self.block_create:
            self.entered.set()
            if not self.release.wait(10):
                raise RuntimeError("the test adapter was never released")
        return super().create(marker, payload)


class ExplodingMapping(Mapping):
    """A Mapping that only fails when the response is actually iterated."""

    def __getitem__(self, name):
        raise ValueError("the lazy response failed during iteration")

    def __iter__(self):
        raise ValueError("the lazy response failed during iteration")

    def __len__(self) -> int:
        return 1


class LookupResponseAdapter(FakeAdapter):
    """Return a caller-supplied lookup response, keeping the real counters."""

    def __init__(self, response) -> None:
        super().__init__()
        self.response = response

    def lookup(self, marker: str):
        self.lookup_calls += 1
        self.calls.append("lookup")
        return self.response


class CreateResponseAdapter(FakeAdapter):
    """Return a caller-supplied create response, keeping the real counters."""

    def __init__(self, response) -> None:
        super().__init__()
        self.response = response

    def create(self, marker: str, payload):
        self.create_calls += 1
        self.calls.append("create")
        return self.response


class RivalStore(ControlStore):
    """A store whose first begin_operation is preceded by another claim."""

    def __init__(self, *args, rival_kind: str, rival_payload, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.rival_kind = rival_kind
        self.rival_payload = rival_payload
        self.planted = False

    def begin_operation(self, key, *, kind, payload):
        if not self.planted:
            self.planted = True
            super().begin_operation(
                key, kind=self.rival_kind, payload=self.rival_payload
            )
        return super().begin_operation(key, kind=kind, payload=payload)


class WritebackTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="control-writeback-")
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        (self.checkout / "src").mkdir()
        state = self.root / "state"
        state.mkdir()
        self.database_path = state / "control.db"
        self.store = self.open_store()
        self.addCleanup(self.close_store)
        self.store.migrate()
        self.adapter = FakeAdapter()
        self.executor = WritebackExecutor(self.store)
        self.key = operation_key("e1", KIND, PAYLOAD)

    def open_store(self) -> ControlStore:
        return ControlStore(self.database_path, checkout_root=self.checkout)

    def close_store(self) -> None:
        try:
            self.store.close()
        except Exception:
            pass

    def run_once(self, *, key: str | None = None, kind: str = KIND, payload=None):
        return self.executor.run(
            key or self.key,
            kind=kind,
            payload=PAYLOAD if payload is None else payload,
            adapter=self.adapter,
        )


class IdempotencyTests(WritebackTestCase):
    def test_success_then_replay_writes_once(self) -> None:
        first = self.run_once()
        second = self.run_once()
        self.assertFalse(first.deduplicated)
        self.assertTrue(second.deduplicated)
        self.assertEqual(self.adapter.create_calls, 1)
        self.assertEqual(first.result, second.result)
        self.assertEqual(self.store.get_operation(self.key).status, "succeeded")

    def test_operation_key_is_stable_and_payload_sensitive(self) -> None:
        reordered = {"labels": ["e1"], "title": "E1 evidence 8"}
        self.assertEqual(self.key, operation_key("e1", KIND, reordered))
        self.assertNotEqual(self.key, operation_key("e1", KIND, {"title": "other"}))
        self.assertNotEqual(self.key, operation_key("e2", KIND, PAYLOAD))
        self.assertNotEqual(self.key, operation_key("e1", "comment.create", PAYLOAD))

    def test_operation_key_does_not_collide_across_field_boundaries(self) -> None:
        self.assertNotEqual(
            operation_key("a:b", "c", PAYLOAD),
            operation_key("a", "b:c", PAYLOAD),
        )
        self.assertNotEqual(
            operation_key("a:1", "b", PAYLOAD),
            operation_key("a", "1:b", PAYLOAD),
        )
        self.assertNotEqual(
            operation_key("e1:" + KIND, "x", PAYLOAD),
            operation_key("e1", KIND + ":x", PAYLOAD),
        )

    def test_operation_key_records_field_lengths(self) -> None:
        key = operation_key("e1", KIND, PAYLOAD)
        self.assertTrue(key.startswith("wb:2:e1:12:" + KIND + ":"), key)
        self.assertEqual(len(key.split(":")[-1]), 64)

    def test_kind_conflict_is_not_silently_deduplicated(self) -> None:
        self.run_once()
        with self.assertRaises(OperationConflict):
            self.run_once(kind="comment.create")
        self.assertEqual(self.adapter.create_calls, 1)

    def test_kind_with_the_attempt_separator_is_rejected(self) -> None:
        with self.assertRaises(ControlPlaneError):
            self.run_once(kind=KIND + "#shadow")
        self.assertEqual(self.adapter.create_calls, 0)

    def test_replay_with_a_different_payload_is_refused(self) -> None:
        self.run_once()
        with self.assertRaises(OperationConflict):
            self.run_once(payload={"title": "another change"})
        self.assertEqual(self.adapter.create_calls, 1)

    def test_adapter_exception_marks_unknown_without_retry(self) -> None:
        self.adapter.failure = RuntimeError("connection reset")
        with self.assertRaises(WritebackOutcomeUnknown):
            self.run_once()
        self.assertEqual(self.store.get_operation(self.key).status, "unknown")
        with self.assertRaises(WritebackNeedsReconciliation):
            self.run_once()
        self.assertEqual(self.adapter.create_calls, 1)


class ClaimInterleavingTests(WritebackTestCase):
    def test_rival_claim_wins_and_this_caller_never_writes(self) -> None:
        rival = RivalStore(
            self.database_path,
            checkout_root=self.checkout,
            rival_kind=KIND,
            rival_payload={"payload": dict(PAYLOAD)},
        )
        self.addCleanup(rival.close)
        executor = WritebackExecutor(rival)
        with self.assertRaises(WritebackNeedsReconciliation):
            executor.run(self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter)
        self.assertEqual(self.adapter.create_calls, 0)
        self.assertEqual(rival.get_operation(self.key).status, "pending")

    def test_pending_claim_from_another_attempt_requires_resolution(self) -> None:
        self.store.begin_operation(
            self.key, kind=KIND + "#other-attempt", payload={"payload": dict(PAYLOAD)}
        )
        with self.assertRaises(WritebackNeedsReconciliation):
            self.run_once()
        self.assertEqual(self.adapter.create_calls, 0)


class TimeoutAndCrashTests(WritebackTestCase):
    def test_timeout_is_unknown_and_never_retried(self) -> None:
        self.adapter.timeout_next = True
        with self.assertRaises(WritebackOutcomeUnknown):
            self.run_once()
        self.assertEqual(self.store.get_operation(self.key).status, "unknown")
        with self.assertRaises(WritebackNeedsReconciliation):
            self.run_once()
        self.assertEqual(self.adapter.create_calls, 1)

    def test_custom_create_exception_is_unknown_and_resolvable(self) -> None:
        # A caller-defined exception outside the OSError/RuntimeError
        # hierarchy may still hide an external effect, so it must settle
        # nothing: the row stays unknown, no success or failure is recorded,
        # and only an external query may reconcile it.
        failure = Transient("adapter rejected the write")
        self.adapter.failure = failure
        with self.assertRaises(WritebackOutcomeUnknown) as raised:
            self.run_once()
        self.assertIs(raised.exception.__cause__, failure)
        self.assertEqual(self.store.get_operation(self.key).status, "unknown")
        self.assertEqual(self.adapter.create_calls, 1)
        events = self.store.events()
        self.assertEqual(
            [event for event in events if event["kind"] == "operation.succeeded"],
            [],
        )
        self.assertEqual(
            [
                event["payload"]["outcome"]
                for event in events
                if event["kind"] == "operation.reconciled"
            ],
            [],
        )
        # No blind retry: the unknown row is reconcilable, not runnable.
        with self.assertRaises(WritebackNeedsReconciliation):
            self.run_once()
        self.assertEqual(self.adapter.create_calls, 1)
        # Once the external system answers, the same key reconciles without a
        # second create().
        self.adapter.failure = None
        self.adapter.objects[self.key] = {"number": 12, "title": PAYLOAD["title"]}
        resolved = self.executor.resolve(
            self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
        )
        self.assertEqual(resolved.status, "reconciled")
        self.assertEqual(self.adapter.create_calls, 1)

    def test_pending_after_crash_requires_resolution(self) -> None:
        # The previous process began the operation and the external write
        # happened, but the result was never recorded before it died.
        self.store.begin_operation(self.key, kind=KIND, payload={"payload": PAYLOAD})
        self.adapter.create(self.key, PAYLOAD)
        with self.assertRaises(WritebackNeedsReconciliation):
            self.run_once()
        self.assertEqual(self.adapter.create_calls, 1)
        resolved = self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assertEqual(resolved.status, "reconciled")
        self.assertIsNotNone(resolved.result)
        replay = self.run_once()
        self.assertTrue(replay.deduplicated)
        self.assertEqual(replay.status, "reconciled")
        self.assertEqual(self.adapter.create_calls, 1)
        # The store records only the reconciliation outcome; the external
        # object stays queryable through the adapter, never through a rewrite.
        self.assertIsNone(replay.result)
        self.assertIsNotNone(self.adapter.lookup(self.key))
        self.store.close()
        self.store = self.open_store()
        self.store.migrate()
        self.executor = WritebackExecutor(self.store)
        after_restart = self.run_once()
        self.assertEqual(after_restart.status, "reconciled")
        self.assertIsNone(after_restart.result)
        self.assertEqual(self.adapter.create_calls, 1)

    def test_resolve_confirms_absence_as_failure(self) -> None:
        self.store.begin_operation(self.key, kind=KIND, payload={"payload": PAYLOAD})
        with self.assertRaises(WritebackFailed):
            self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assertEqual(self.store.get_operation(self.key).status, "reconciled")
        with self.assertRaises(WritebackFailed):
            self.run_once()
        self.assertEqual(self.adapter.create_calls, 0)

    def test_malformed_lookup_keeps_the_outcome_unknown(self) -> None:
        self.adapter.timeout_next = True
        with self.assertRaises(WritebackOutcomeUnknown):
            self.run_once()
        self.assertEqual(self.store.get_operation(self.key).status, "unknown")
        self.adapter.malformed_lookup = True
        with self.assertRaises(WritebackOutcomeUnknown):
            self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assertEqual(self.store.get_operation(self.key).status, "unknown")

    def test_pending_resolution_lookup_failure_keeps_it_unknown(self) -> None:
        # resolve() converts a pending row to unknown before it queries the
        # external system, so a failing query must report that unknown state
        # and chain the adapter error instead of leaking it or settling the
        # row as failed.
        self.store.begin_operation(self.key, kind=KIND, payload={"payload": PAYLOAD})
        failure = OSError("connection reset by peer")
        self.adapter.lookup_failure = failure
        with self.assertRaises(WritebackOutcomeUnknown) as raised:
            self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assertIs(raised.exception.__cause__, failure)
        self.assertEqual(self.store.get_operation(self.key).status, "unknown")
        self.assertEqual(self.adapter.create_calls, 0)
        # The unknown row stays resolvable once the external system answers.
        self.adapter.lookup_failure = None
        with self.assertRaises(WritebackFailed):
            self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assertEqual(self.store.get_operation(self.key).status, "reconciled")
        self.assertEqual(self.adapter.create_calls, 0)

    def test_unknown_resolution_lookup_failure_stays_unknown(self) -> None:
        self.adapter.timeout_next = True
        with self.assertRaises(WritebackOutcomeUnknown):
            self.run_once()
        self.assertEqual(self.store.get_operation(self.key).status, "unknown")
        failure = RuntimeError("lookup unavailable")
        self.adapter.lookup_failure = failure
        with self.assertRaises(WritebackOutcomeUnknown) as raised:
            self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assertIs(raised.exception.__cause__, failure)
        self.assertEqual(self.store.get_operation(self.key).status, "unknown")
        self.assertEqual(self.adapter.create_calls, 1)
        # No blind retry and no invented failure: reconcile once reachable.
        self.adapter.lookup_failure = None
        with self.assertRaises(WritebackFailed):
            self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assertEqual(self.store.get_operation(self.key).status, "reconciled")
        self.assertEqual(self.adapter.create_calls, 1)

    def test_resolve_rejects_settled_and_unknown_keys(self) -> None:
        self.run_once()
        with self.assertRaises(OperationConflict):
            self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        with self.assertRaises(OperationConflict):
            self.executor.resolve(
                "wb:missing", kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )

    def test_restart_opens_the_same_state_and_does_not_rewrite(self) -> None:
        self.run_once()
        self.store.close()
        self.store = self.open_store()
        self.store.migrate()
        self.executor = WritebackExecutor(self.store)
        replay = self.run_once()
        self.assertTrue(replay.deduplicated)
        self.assertEqual(self.adapter.create_calls, 1)


class LookupIndeterminateTests(WritebackTestCase):
    """An unanswered lookup is neither an absence nor a recorded failure."""

    FAILURES = (
        TimeoutError("lookup timed out"),
        OSError("connection reset by peer"),
        Transient("503 service unavailable"),
    )

    def reconciled_outcomes(self, key: str) -> list[str]:
        return [
            event["payload"]["outcome"]
            for event in self.store.events()
            if event["kind"] == "operation.reconciled"
            and event["subject"] == f"operation:{key}"
        ]

    def test_unanswered_lookup_settles_nothing_and_stays_resolvable(self) -> None:
        for index, failure in enumerate(self.FAILURES):
            with self.subTest(failure=type(failure).__name__):
                payload = {"title": f"transient lookup {index}"}
                key = operation_key("e1", KIND, payload)
                self.store.begin_operation(
                    key, kind=KIND, payload={"payload": payload}
                )
                self.adapter.lookup_failure = failure
                with self.assertRaises(WritebackOutcomeUnknown) as raised:
                    self.executor.resolve(
                        key, kind=KIND, payload=payload, adapter=self.adapter
                    )
                self.assertIs(raised.exception.__cause__, failure)
                self.assertEqual(self.store.get_operation(key).status, "unknown")
                self.assertEqual(self.adapter.create_calls, 0)
                self.assertEqual(self.reconciled_outcomes(key), [])
                # The external write may still have happened: once the adapter
                # can answer, the same key reconciles without creating.
                self.adapter.lookup_failure = None
                self.adapter.objects[key] = {
                    "number": 11,
                    "title": payload["title"],
                }
                result = self.executor.resolve(
                    key, kind=KIND, payload=payload, adapter=self.adapter
                )
                self.assertEqual(result.status, "reconciled")
                self.assertEqual(self.reconciled_outcomes(key), ["succeeded"])
                self.assertEqual(self.adapter.create_calls, 0)

    def test_run_lookup_transient_publishes_nothing(self) -> None:
        failure = Transient("connection timed out")
        self.adapter.lookup_failure = failure
        with self.assertRaises(WritebackOutcomeUnknown) as raised:
            self.run_once()
        self.assertIs(raised.exception.__cause__, failure)
        self.assertEqual(self.adapter.calls, ["lookup"])
        self.assertEqual(self.adapter.create_calls, 0)
        self.assertEqual(self.store.get_operation(self.key).status, "unknown")
        self.assertEqual(self.reconciled_outcomes(self.key), [])
        self.adapter.lookup_failure = None
        self.adapter.objects[self.key] = {"number": 7, "title": PAYLOAD["title"]}
        result = self.executor.resolve(
            self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
        )
        self.assertEqual(result.status, "reconciled")
        self.assertEqual(self.adapter.create_calls, 0)


class ResolveBindingTests(WritebackTestCase):
    """resolve() settles only the operation the registered row names."""

    def register_pending(self, *, kind: str = KIND, payload: Any = None) -> None:
        self.store.begin_operation(
            self.key,
            kind=kind,
            payload={"payload": dict(PAYLOAD)} if payload is None else payload,
        )

    def assert_row_untouched(self) -> None:
        self.assertEqual(self.store.get_operation(self.key).status, "pending")
        self.assertEqual(self.adapter.calls, [])
        self.assertNotIn(
            "operation.unknown",
            [event["kind"] for event in self.store.events()],
        )

    def test_non_writeback_key_is_refused_before_any_call(self) -> None:
        self.register_pending()
        with self.assertRaises(OperationConflict):
            self.executor.resolve(
                "issue-123", kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assert_row_untouched()
        # The refusal is not sticky: the same row still resolves once the
        # canonical key is supplied, so the lease was released as well.
        self.adapter.objects[self.key] = {"number": 3, "title": PAYLOAD["title"]}
        resolved = self.executor.resolve(
            self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
        )
        self.assertEqual(resolved.status, "reconciled")

    def test_key_action_must_equal_the_registered_base_kind(self) -> None:
        # The key is canonical for KIND, but the row was registered for another
        # kind under that key; the key alone must not decide what is settled.
        self.register_pending(kind="comment.create")
        with self.assertRaises(OperationConflict):
            self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assert_row_untouched()

    def test_supplied_payload_must_match_the_registered_digest(self) -> None:
        # A row written with a differently shaped registration payload binds a
        # digest that the canonical snapshot cannot reproduce.
        self.store.begin_operation(self.key, kind=KIND, payload=PAYLOAD)
        with self.assertRaises(OperationConflict):
            self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assert_row_untouched()
        # A key derived from a different payload is refused even earlier.
        other = {"title": "another change", "labels": ["e1"]}
        with self.assertRaises(OperationConflict):
            self.executor.resolve(
                operation_key("e1", KIND, other),
                kind=KIND,
                payload=PAYLOAD,
                adapter=self.adapter,
            )
        self.assert_row_untouched()


class MissingRecordRecoveryTests(WritebackTestCase):
    """A lost local row never proves the external write did not happen."""

    def test_existing_external_object_is_adopted_without_creating(self) -> None:
        external = {"number": 7, "title": PAYLOAD["title"]}
        self.adapter.objects[self.key] = dict(external)
        recovered = self.run_once()
        self.assertEqual(self.adapter.create_calls, 0)
        self.assertTrue(recovered.deduplicated)
        self.assertEqual(recovered.status, "succeeded")
        self.assertEqual(recovered.result, external)
        record = self.store.get_operation(self.key)
        self.assertEqual(record.status, "succeeded")
        self.assertEqual(json.loads(record.result), external)
        replay = self.run_once()
        self.assertEqual(replay.status, "succeeded")
        self.assertEqual(replay.result, external)
        self.assertEqual(self.adapter.create_calls, 0)
        self.assertEqual(self.adapter.lookup_calls, 1)

    def test_lookup_failure_blocks_and_leaves_a_non_terminal_record(self) -> None:
        self.adapter.lookup_failure = RuntimeError("lookup unavailable")
        with self.assertRaises(WritebackOutcomeUnknown):
            self.run_once()
        self.assertEqual(self.adapter.create_calls, 0)
        # Non-terminal: neither succeeded nor failed, so resolve() can settle
        # it once the external system answers.
        self.assertEqual(self.store.get_operation(self.key).status, "unknown")
        with self.assertRaises(WritebackNeedsReconciliation):
            self.run_once()
        self.assertEqual(self.adapter.create_calls, 0)
        # The persisted unknown row is resolvable once the lookup answers: a
        # confirmed absence settles it as failed, still without any create().
        self.adapter.lookup_failure = None
        with self.assertRaises(WritebackFailed):
            self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assertEqual(self.store.get_operation(self.key).status, "reconciled")
        self.assertEqual(self.adapter.create_calls, 0)

    def test_malformed_lookup_blocks_and_leaves_a_non_terminal_record(self) -> None:
        self.adapter.malformed_lookup = True
        with self.assertRaises(WritebackOutcomeUnknown):
            self.run_once()
        self.assertEqual(self.adapter.create_calls, 0)
        self.assertEqual(self.store.get_operation(self.key).status, "unknown")

    def test_confirmed_absence_inserts_pending_then_creates(self) -> None:
        result = self.run_once()
        self.assertFalse(result.deduplicated)
        self.assertEqual(result.status, "succeeded")
        # The external lookup precedes the only create() call.
        self.assertEqual(self.adapter.calls, ["lookup", "create"])
        self.assertEqual(self.store.get_operation(self.key).status, "succeeded")


class ConcurrencyTests(WritebackTestCase):
    def test_two_executors_racing_produce_one_external_object(self) -> None:
        self.adapter.delay_seconds = 0.1
        outcomes: list[str] = []
        barrier = threading.Barrier(2)

        def attempt() -> None:
            store = self.open_store()
            store.migrate()
            executor = WritebackExecutor(store)
            barrier.wait()
            try:
                result = executor.run(self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter)
                outcomes.append("deduplicated" if result.deduplicated else "created")
            except WritebackNeedsReconciliation:
                outcomes.append("needs-reconciliation")
            except WritebackOutcomeUnknown:
                outcomes.append("unknown")
            finally:
                store.close()

        threads = [
            threading.Thread(target=attempt),
            threading.Thread(target=attempt),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(self.adapter.create_calls, 1)
        self.assertEqual(len(self.adapter.objects), 1)
        self.assertIn("created", outcomes)
        self.assertEqual(outcomes.count("created"), 1, outcomes)
        self.assertTrue(
            set(outcomes) <= {"created", "needs-reconciliation", "deduplicated"},
            outcomes,
        )

    def test_creation_lease_is_exclusive_across_independent_descriptors(self) -> None:
        # flock keys on the open file description, so a second open() from the
        # same process conflicts exactly like a competing process would. This
        # keeps the cross-process lease semantics verifiable without forking.
        holder = self.executor._acquire_lease(self.key)
        if holder is None:  # pragma: no cover - defensive
            self.fail("the first creation lease was not acquired")
        try:
            self.assertIsNone(self.executor._acquire_lease(self.key))
            with self.assertRaises(WritebackNeedsReconciliation):
                self.run_once()
            self.assertEqual(self.adapter.create_calls, 0)
            self.assertEqual(self.adapter.lookup_calls, 0)
            with self.assertRaises(UnknownRecord):
                self.store.get_operation(self.key)
        finally:
            holder.release()
        released = self.executor._acquire_lease(self.key)
        if released is None:  # pragma: no cover - defensive
            self.fail("the creation lease did not become free again")
        released.release()
        created = self.run_once()
        self.assertFalse(created.deduplicated)
        self.assertEqual(self.adapter.create_calls, 1)
        self.assertEqual(self.adapter.lookup_calls, 1)

    def test_resolver_defers_while_the_creation_lease_is_held(self) -> None:
        self.store.begin_operation(
            self.key, kind=KIND, payload={"payload": dict(PAYLOAD)}
        )
        holder = self.executor._acquire_lease(self.key)
        if holder is None:  # pragma: no cover - defensive
            self.fail("the creation lease was not acquired")
        try:
            with self.assertRaises(WritebackNeedsReconciliation):
                self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
            self.assertEqual(self.store.get_operation(self.key).status, "pending")
            with self.assertRaises(WritebackNeedsReconciliation):
                self.run_once()
            self.assertEqual(self.adapter.create_calls, 0)
            self.assertEqual(self.adapter.lookup_calls, 0)
        finally:
            holder.release()
        # The abandoned creator did publish the object; only the new lease
        # holder may look it up, and the settled write is never repeated.
        self.adapter.objects[self.key] = {"number": 1, "title": PAYLOAD["title"]}
        resolved = self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assertEqual(resolved.status, "reconciled")
        self.assertEqual(self.store.get_operation(self.key).status, "reconciled")
        replay = self.run_once()
        self.assertTrue(replay.deduplicated)
        self.assertEqual(replay.status, "reconciled")
        self.assertEqual(self.adapter.create_calls, 0)


class LeaseFirstTests(WritebackTestCase):
    """The sidecar lease must be checked before any in-process lock."""

    def _start_worker(self, action):
        outcomes: list[str] = []
        errors: list[BaseException] = []

        def work() -> None:
            store = self.open_store()
            store.migrate()
            executor = WritebackExecutor(store)
            try:
                outcomes.append(action(executor))
            except BaseException as exc:  # noqa: BLE001 - surfaced to the test
                errors.append(exc)
            finally:
                store.close()

        thread = threading.Thread(target=work)
        thread.start()
        self.addCleanup(thread.join, 15)
        return thread, outcomes, errors

    def _release_after(self, adapter: BlockingAdapter, delay: float = 3.0) -> None:
        timer = threading.Timer(delay, adapter.release.set)
        timer.daemon = True
        timer.start()
        self.addCleanup(timer.cancel)

    def _assert_fails_fast(self) -> None:
        started = time.monotonic()
        with self.assertRaises(WritebackNeedsReconciliation):
            self.run_once()
        self.assertLess(time.monotonic() - started, 1.5)

    def test_second_run_fails_fast_while_the_first_is_in_the_adapter(self) -> None:
        adapter = BlockingAdapter()
        adapter.block_lookup = True
        self._release_after(adapter)
        thread, outcomes, errors = self._start_worker(
            lambda executor: executor.run(
                self.key, kind=KIND, payload=PAYLOAD, adapter=adapter
            ).status
        )
        self.assertTrue(adapter.entered.wait(10))
        self._assert_fails_fast()
        adapter.release.set()
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(outcomes, ["succeeded"])
        self.assertEqual(adapter.create_calls, 1)

    def test_run_fails_fast_while_a_resolve_is_in_the_adapter(self) -> None:
        adapter = BlockingAdapter()
        adapter.objects[self.key] = {"number": 4, "title": PAYLOAD["title"]}
        adapter.block_lookup = True
        self.store.begin_operation(
            self.key, kind=KIND + "#crashed", payload={"payload": dict(PAYLOAD)}
        )
        self._release_after(adapter)
        thread, outcomes, errors = self._start_worker(
            lambda executor: executor.resolve(
                    self.key, kind=KIND, payload=PAYLOAD, adapter=adapter
                ).status
        )
        self.assertTrue(adapter.entered.wait(10))
        self._assert_fails_fast()
        adapter.release.set()
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(outcomes, ["reconciled"])
        replay = self.run_once()
        self.assertEqual(replay.status, "reconciled")
        self.assertEqual(self.adapter.create_calls, 0)

    def test_resolve_fails_fast_while_a_run_is_in_the_adapter(self) -> None:
        adapter = BlockingAdapter()
        adapter.block_create = True
        self._release_after(adapter)
        thread, outcomes, errors = self._start_worker(
            lambda executor: executor.run(
                self.key, kind=KIND, payload=PAYLOAD, adapter=adapter
            ).status
        )
        self.assertTrue(adapter.entered.wait(10))
        started = time.monotonic()
        with self.assertRaises(WritebackNeedsReconciliation):
            self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assertLess(time.monotonic() - started, 1.5)
        adapter.release.set()
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(outcomes, ["succeeded"])
        self.assertEqual(adapter.create_calls, 1)


class LazyResponseTests(WritebackTestCase):
    def test_unreadable_lookup_response_is_never_recorded_as_succeeded(self) -> None:
        self.store.begin_operation(
            self.key, kind=KIND + "#crashed", payload={"payload": dict(PAYLOAD)}
        )
        adapter = LookupResponseAdapter(ExplodingMapping())
        with self.assertRaises(WritebackOutcomeUnknown) as raised:
            self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=adapter
            )
        self.assertIsInstance(raised.exception.__cause__, ValueError)
        self.assertEqual(self.store.get_operation(self.key).status, "unknown")
        self.assertNotIn(
            "operation.reconciled",
            [event["kind"] for event in self.store.events()],
        )
        # The key stays reconcilable: a readable response now settles it.
        adapter.response = {"number": 9, "title": PAYLOAD["title"]}
        resolved = self.executor.resolve(
                self.key, kind=KIND, payload=PAYLOAD, adapter=adapter
            )
        self.assertEqual(resolved.status, "reconciled")
        self.assertEqual(resolved.result, {"number": 9, "title": PAYLOAD["title"]})
        self.assertEqual(self.store.get_operation(self.key).status, "reconciled")

    def test_unreadable_adoption_response_is_never_recorded_as_succeeded(self) -> None:
        adapter = LookupResponseAdapter(ExplodingMapping())
        with self.assertRaises(WritebackOutcomeUnknown) as raised:
            self.executor.run(self.key, kind=KIND, payload=PAYLOAD, adapter=adapter)
        self.assertIsInstance(raised.exception.__cause__, ValueError)
        self.assertNotEqual(self.store.get_operation(self.key).status, "succeeded")
        self.assertNotIn(
            "operation.succeeded",
            [event["kind"] for event in self.store.events()],
        )

    def test_unreadable_create_response_is_never_recorded_as_succeeded(self) -> None:
        adapter = CreateResponseAdapter(ExplodingMapping())
        with self.assertRaises(WritebackOutcomeUnknown) as raised:
            self.executor.run(self.key, kind=KIND, payload=PAYLOAD, adapter=adapter)
        self.assertIsInstance(raised.exception.__cause__, ValueError)
        self.assertEqual(self.store.get_operation(self.key).status, "unknown")
        self.assertNotIn(
            "operation.succeeded",
            [event["kind"] for event in self.store.events()],
        )


class SnapshotAdapter(FakeAdapter):
    """Mutate the caller's payload after registration and capture create()."""

    def __init__(self, caller_payload: dict[str, Any]) -> None:
        super().__init__()
        self.caller_payload = caller_payload
        self.created_payloads: list[Mapping[str, Any]] = []

    def create(self, marker: str, payload):
        # The pending row is already registered here, so mutating the caller's
        # nested containers must not change the recorded digest or this call.
        self.caller_payload["nested"]["meta"]["counter"] = 99
        self.caller_payload["nested"]["tags"].append("mutated-after-registration")
        self.created_payloads.append(payload)
        return super().create(marker, payload)


class PayloadSnapshotTests(WritebackTestCase):
    """The key, the digest and create() must share one frozen payload."""

    def test_first_call_rejects_a_key_derived_from_another_payload(self) -> None:
        other = {"title": "another change", "labels": ["e1"]}
        foreign_key = operation_key("e1", KIND, other)
        with self.assertRaises(OperationConflict):
            self.executor.run(
                foreign_key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assertEqual(self.adapter.calls, [])
        self.assertEqual(self.adapter.create_calls, 0)
        with self.assertRaises(UnknownRecord):
            self.store.get_operation(foreign_key)

    def test_first_call_rejects_a_key_whose_action_is_not_the_kind(self) -> None:
        foreign_key = operation_key("e1", "comment.create", PAYLOAD)
        with self.assertRaises(OperationConflict):
            self.executor.run(
                foreign_key, kind=KIND, payload=PAYLOAD, adapter=self.adapter
            )
        self.assertEqual(self.adapter.calls, [])
        self.assertNotIn(
            "operation.started",
            [event["kind"] for event in self.store.events()],
        )
        with self.assertRaises(UnknownRecord):
            self.store.get_operation(foreign_key)

    def test_registration_uses_a_detached_snapshot_of_nested_containers(self) -> None:
        nested = {"meta": {"counter": 1}, "tags": ["e1"]}
        payload = {"title": "snapshot", "nested": nested}
        key = operation_key("e1", KIND, payload)
        expected_digest = payload_digest({"payload": payload})
        adapter = SnapshotAdapter(payload)
        result = self.executor.run(key, kind=KIND, payload=payload, adapter=adapter)
        self.assertFalse(result.deduplicated)
        self.assertEqual(self.store.get_operation(key).payload_hash, expected_digest)
        created = adapter.created_payloads[0]
        self.assertEqual(
            created["nested"], {"meta": {"counter": 1}, "tags": ("e1",)}
        )
        self.assertIsNot(created, payload)
        self.assertIsNot(created["nested"], nested)
        # The caller's own object did change; only the snapshot did not.
        self.assertEqual(nested["meta"]["counter"], 99)
        self.assertEqual(nested["tags"], ["e1", "mutated-after-registration"])

    def test_base_class_mutation_cannot_change_the_digest_or_created_payload(
        self,
    ) -> None:
        payload = {"title": "snapshot", "labels": ["e1"]}
        key = operation_key("e1", KIND, payload)
        expected_digest = payload_digest({"payload": payload})
        captured: dict[str, Any] = {}
        refused: list[str] = []

        class BypassAdapter(FakeAdapter):
            def create(self, marker, given):
                captured["payload"] = given
                try:
                    dict.__setitem__(given, "title", "changed")
                except TypeError:
                    refused.append("dict.__setitem__")
                try:
                    list.append(given["labels"], "e2")
                except TypeError:
                    refused.append("list.append")
                return super().create(marker, given)

        result = self.executor.run(
            key, kind=KIND, payload=payload, adapter=BypassAdapter()
        )
        # Neither documented base-class shortcut reached the snapshot.
        self.assertEqual(refused, ["dict.__setitem__", "list.append"])
        self.assertEqual(result.status, "succeeded")
        # The failed mutation attempt changed neither the registered digest
        # nor the payload the adapter received.
        self.assertEqual(self.store.get_operation(key).payload_hash, expected_digest)
        self.assertEqual(captured["payload"]["title"], "snapshot")
        self.assertEqual(captured["payload"]["labels"], ("e1",))

    def test_payload_snapshot_is_deeply_frozen(self) -> None:
        payload = {"title": "frozen", "nested": {"tags": ["e1"], "meta": {"n": 1}}}
        captured: dict[str, Any] = {}

        class CapturingAdapter(FakeAdapter):
            def create(self, marker: str, given):
                captured["payload"] = given
                return super().create(marker, given)

        adapter = CapturingAdapter()
        self.executor.run(
            operation_key("e1", KIND, payload),
            kind=KIND,
            payload=payload,
            adapter=adapter,
        )
        snapshot = captured["payload"]
        self.assertIsNot(snapshot, payload)
        self.assertIsNot(snapshot["nested"], payload["nested"])
        self.assertIsNot(snapshot["nested"]["tags"], payload["nested"]["tags"])
        with self.assertRaises(TypeError):
            snapshot["title"] = "changed"
        with self.assertRaises(TypeError):
            snapshot["nested"]["meta"]["n"] = 2
        with self.assertRaises(AttributeError):
            snapshot["nested"]["tags"].append("e2")
        with self.assertRaises(TypeError):
            snapshot["nested"]["tags"][0] = "changed"
        # A dict or list base-class method must not bypass the immutable
        # representation either.
        with self.assertRaises(TypeError):
            dict.__setitem__(snapshot, "title", "changed")
        with self.assertRaises(TypeError):
            dict.__setitem__(snapshot["nested"]["meta"], "n", 2)
        with self.assertRaises(TypeError):
            list.append(snapshot["nested"]["tags"], "e2")
        self.assertEqual(snapshot["title"], "frozen")
        self.assertEqual(snapshot["nested"]["meta"], {"n": 1})
        self.assertEqual(snapshot["nested"]["tags"], ("e1",))


if __name__ == "__main__":
    unittest.main()
