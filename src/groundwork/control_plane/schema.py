"""Versioned SQLite schema for the local control state store.

Migration 1 creates the whole v1 store in one transaction. Future migrations
must be appended, never edited: the applied version is recorded in
schema_migrations and a database that is newer than the code is refused.
"""

from __future__ import annotations


MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (
        1,
        (
            """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE requirements (
                id TEXT PRIMARY KEY,
                version INTEGER NOT NULL CHECK (version >= 1),
                title TEXT NOT NULL,
                contract_digest TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE envelopes (
                id TEXT PRIMARY KEY,
                requirement_id TEXT NOT NULL REFERENCES requirements (id),
                version INTEGER NOT NULL CHECK (version >= 1),
                risk_ceiling TEXT NOT NULL CHECK (risk_ceiling IN ('R0', 'R1', 'R2', 'R3')),
                max_work_items INTEGER NOT NULL CHECK (max_work_items >= 0),
                budget_json TEXT NOT NULL,
                allowed_issue_classes_json TEXT NOT NULL,
                closure_authority TEXT NOT NULL
                    CHECK (closure_authority IN ('human', 'agent')),
                closure_policies_json TEXT NOT NULL,
                frozen INTEGER NOT NULL DEFAULT 0 CHECK (frozen IN (0, 1)),
                created_at TEXT NOT NULL,
                frozen_at TEXT
            )
            """,
            """
            CREATE TABLE work_graphs (
                id TEXT PRIMARY KEY,
                requirement_id TEXT NOT NULL REFERENCES requirements (id),
                envelope_id TEXT NOT NULL REFERENCES envelopes (id),
                version INTEGER NOT NULL CHECK (version >= 1),
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE work_items (
                id TEXT PRIMARY KEY,
                graph_id TEXT NOT NULL REFERENCES work_graphs (id),
                title TEXT NOT NULL,
                issue_class TEXT NOT NULL,
                closure_authority TEXT NOT NULL DEFAULT 'human'
                    CHECK (closure_authority IN ('human', 'agent')),
                closure_policy TEXT,
                state TEXT NOT NULL CHECK (
                    state IN (
                        'PLANNED', 'READY', 'CLAIMED', 'IN_PROGRESS',
                        'VALIDATING', 'CHANGES_REQUESTED', 'RESOLVED', 'CLOSED'
                    )
                ),
                disposition TEXT,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE claims (
                id TEXT PRIMARY KEY,
                work_item_id TEXT NOT NULL REFERENCES work_items (id),
                run_id TEXT NOT NULL,
                base_sha TEXT NOT NULL,
                branch TEXT NOT NULL,
                worktree TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('active', 'expired', 'released')),
                lease_expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (work_item_id, run_id)
            )
            """,
            """
            CREATE UNIQUE INDEX claims_one_active_per_work_item
                ON claims (work_item_id) WHERE state = 'active'
            """,
            """
            CREATE TABLE budgets (
                envelope_id TEXT NOT NULL REFERENCES envelopes (id),
                run_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                used INTEGER NOT NULL CHECK (used >= 0),
                limit_amount INTEGER NOT NULL CHECK (limit_amount >= 0),
                updated_at TEXT NOT NULL,
                PRIMARY KEY (envelope_id, run_id, kind)
            )
            """,
            """
            CREATE TABLE closure_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                work_item_id TEXT NOT NULL REFERENCES work_items (id),
                disposition TEXT NOT NULL,
                closure_authority TEXT NOT NULL,
                policy TEXT NOT NULL,
                evidence_digest TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE operations (
                key TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('pending', 'unknown', 'reconciled', 'succeeded')
                ),
                result_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                kind TEXT NOT NULL,
                subject TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            """,
            """
            CREATE TRIGGER events_no_replace
            BEFORE INSERT ON events
            WHEN EXISTS (SELECT 1 FROM events WHERE id = NEW.id)
            BEGIN
                SELECT RAISE(ABORT, 'events are append-only');
            END
            """,
            """
            CREATE TRIGGER closure_events_no_replace
            BEFORE INSERT ON closure_events
            WHEN EXISTS (SELECT 1 FROM closure_events WHERE id = NEW.id)
            BEGIN
                SELECT RAISE(ABORT, 'closure events are append-only');
            END
            """,
            """
            CREATE TRIGGER envelopes_no_replace
            BEFORE INSERT ON envelopes
            WHEN EXISTS (SELECT 1 FROM envelopes WHERE id = NEW.id)
            BEGIN
                SELECT RAISE(ABORT, 'an existing envelope cannot be replaced');
            END
            """,
            """
            CREATE TRIGGER work_items_no_replace
            BEFORE INSERT ON work_items
            WHEN EXISTS (SELECT 1 FROM work_items WHERE id = NEW.id)
            BEGIN
                SELECT RAISE(ABORT, 'an existing work item cannot be replaced');
            END
            """,
            """
            CREATE TRIGGER work_items_authorization_immutable
            BEFORE UPDATE OF issue_class, closure_authority, closure_policy ON work_items
            WHEN OLD.issue_class IS NOT NEW.issue_class
                OR OLD.closure_authority IS NOT NEW.closure_authority
                OR OLD.closure_policy IS NOT NEW.closure_policy
            BEGIN
                SELECT RAISE(ABORT, 'work item authorization is immutable after creation');
            END
            """,
            """
            CREATE TRIGGER events_no_update
            BEFORE UPDATE ON events
            BEGIN
                SELECT RAISE(ABORT, 'events are append-only');
            END
            """,
            """
            CREATE TRIGGER events_no_delete
            BEFORE DELETE ON events
            BEGIN
                SELECT RAISE(ABORT, 'events are append-only');
            END
            """,
            """
            CREATE TRIGGER closure_events_no_update
            BEFORE UPDATE ON closure_events
            BEGIN
                SELECT RAISE(ABORT, 'closure events are append-only');
            END
            """,
            """
            CREATE TRIGGER closure_events_no_delete
            BEFORE DELETE ON closure_events
            BEGIN
                SELECT RAISE(ABORT, 'closure events are append-only');
            END
            """,
            """
            CREATE TRIGGER envelopes_frozen_no_update
            BEFORE UPDATE ON envelopes
            WHEN OLD.frozen = 1
            BEGIN
                SELECT RAISE(ABORT, 'a frozen envelope is immutable');
            END
            """,
            """
            CREATE TRIGGER envelopes_frozen_no_delete
            BEFORE DELETE ON envelopes
            WHEN OLD.frozen = 1
            BEGIN
                SELECT RAISE(ABORT, 'a frozen envelope is immutable');
            END
            """,
        ),
    ),
    (
        2,
        (
            """
            CREATE TABLE runs (
                id TEXT PRIMARY KEY,
                requirement_id TEXT NOT NULL REFERENCES requirements (id),
                requirement_version INTEGER NOT NULL CHECK (requirement_version >= 1),
                envelope_id TEXT NOT NULL REFERENCES envelopes (id),
                envelope_version INTEGER NOT NULL CHECK (envelope_version >= 1),
                graph_id TEXT NOT NULL REFERENCES work_graphs (id),
                graph_version INTEGER NOT NULL CHECK (graph_version >= 1),
                work_item_id TEXT NOT NULL REFERENCES work_items (id),
                issue_ref TEXT,
                claim_id TEXT REFERENCES claims (id),
                base_sha TEXT NOT NULL CHECK (length(base_sha) = 40),
                agent_role TEXT NOT NULL,
                engine_name TEXT NOT NULL,
                engine_version TEXT NOT NULL,
                model_identity TEXT NOT NULL,
                role_package_version TEXT NOT NULL,
                toolset_version TEXT NOT NULL,
                prompt_digest TEXT NOT NULL CHECK (length(prompt_digest) = 64),
                allowed_permissions_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN (
                        'running', 'succeeded', 'failed', 'cancelled',
                        'timed_out', 'crashed', 'partial'
                    )
                ),
                head_sha TEXT CHECK (head_sha IS NULL OR length(head_sha) = 40),
                started_at TEXT NOT NULL,
                finished_at TEXT,
                CHECK (
                    (status = 'running' AND finished_at IS NULL)
                    OR (status <> 'running' AND finished_at IS NOT NULL)
                ),
                CHECK (
                    status <> 'succeeded'
                    OR (head_sha IS NOT NULL AND length(head_sha) = 40)
                )
            )
            """,
            """
            CREATE INDEX runs_work_item_started
                ON runs (work_item_id, started_at)
            """,
            """
            CREATE TABLE run_transitions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL REFERENCES runs (id),
                seq INTEGER NOT NULL CHECK (seq >= 1),
                state TEXT NOT NULL CHECK (
                    state IN (
                        'started', 'implementing', 'validating',
                        'reviewing', 'handing_off'
                    )
                ),
                detail TEXT,
                at TEXT NOT NULL,
                UNIQUE (run_id, seq)
            )
            """,
            """
            CREATE INDEX run_transitions_run_seq
                ON run_transitions (run_id, seq)
            """,
            """
            CREATE TABLE run_artifacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL REFERENCES runs (id),
                label TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (
                    kind IN (
                        'diff', 'test_log', 'receipt', 'report',
                        'patch', 'transcript', 'other'
                    )
                ),
                sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
                created_at TEXT NOT NULL,
                UNIQUE (run_id, label, sha256)
            )
            """,
            """
            CREATE INDEX run_artifacts_run_label
                ON run_artifacts (run_id, label)
            """,
            """
            CREATE TRIGGER runs_no_replace
            BEFORE INSERT ON runs
            WHEN EXISTS (SELECT 1 FROM runs WHERE id = NEW.id)
            BEGIN
                SELECT RAISE(ABORT, 'an existing run cannot be replaced');
            END
            """,
            """
            CREATE TRIGGER runs_no_delete
            BEFORE DELETE ON runs
            BEGIN
                SELECT RAISE(ABORT, 'runs are append-only');
            END
            """,
            """
            CREATE TRIGGER runs_finished_no_update
            BEFORE UPDATE ON runs
            WHEN OLD.status <> 'running'
            BEGIN
                SELECT RAISE(ABORT, 'a finished run is immutable');
            END
            """,
            """
            CREATE TRIGGER runs_identity_immutable
            BEFORE UPDATE OF
                requirement_id, requirement_version, envelope_id, envelope_version,
                graph_id, graph_version, work_item_id, issue_ref, claim_id, base_sha,
                agent_role, engine_name, engine_version, model_identity,
                role_package_version, toolset_version, prompt_digest,
                allowed_permissions_json, started_at
            ON runs
            BEGIN
                SELECT RAISE(ABORT, 'run identity columns are immutable');
            END
            """,
            """
            CREATE TRIGGER run_transitions_no_replace_key
            BEFORE INSERT ON run_transitions
            WHEN EXISTS (
                SELECT 1 FROM run_transitions
                WHERE run_id = NEW.run_id AND seq = NEW.seq
            )
            BEGIN
                SELECT RAISE(ABORT, 'run transitions are append-only');
            END
            """,
            """
            CREATE TRIGGER run_artifacts_no_replace_key
            BEFORE INSERT ON run_artifacts
            WHEN EXISTS (
                SELECT 1 FROM run_artifacts
                WHERE run_id = NEW.run_id
                  AND label = NEW.label
                  AND sha256 = NEW.sha256
            )
            BEGIN
                SELECT RAISE(ABORT, 'run artifacts are append-only');
            END
            """,
            """
            CREATE TRIGGER runs_succeeded_needs_head
            BEFORE UPDATE ON runs
            WHEN NEW.status = 'succeeded' AND NEW.head_sha IS NULL
            BEGIN
                SELECT RAISE(ABORT, 'a succeeded run needs a head SHA');
            END
            """,
            """
            CREATE TRIGGER run_transitions_append_only_update
            BEFORE UPDATE ON run_transitions
            BEGIN
                SELECT RAISE(ABORT, 'run transitions are append-only');
            END
            """,
            """
            CREATE TRIGGER run_transitions_append_only_delete
            BEFORE DELETE ON run_transitions
            BEGIN
                SELECT RAISE(ABORT, 'run transitions are append-only');
            END
            """,
            """
            CREATE TRIGGER run_transitions_no_replace
            BEFORE INSERT ON run_transitions
            WHEN EXISTS (SELECT 1 FROM run_transitions WHERE id = NEW.id)
            BEGIN
                SELECT RAISE(ABORT, 'run transitions are append-only');
            END
            """,
            """
            CREATE TRIGGER run_artifacts_append_only_update
            BEFORE UPDATE ON run_artifacts
            BEGIN
                SELECT RAISE(ABORT, 'run artifacts are append-only');
            END
            """,
            """
            CREATE TRIGGER run_artifacts_append_only_delete
            BEFORE DELETE ON run_artifacts
            BEGIN
                SELECT RAISE(ABORT, 'run artifacts are append-only');
            END
            """,
            """
            CREATE TRIGGER run_artifacts_no_replace
            BEFORE INSERT ON run_artifacts
            WHEN EXISTS (SELECT 1 FROM run_artifacts WHERE id = NEW.id)
            BEGIN
                SELECT RAISE(ABORT, 'run artifacts are append-only');
            END
            """,
            """
            CREATE TRIGGER run_artifacts_only_while_running
            BEFORE INSERT ON run_artifacts
            WHEN (SELECT status FROM runs WHERE id = NEW.run_id) <> 'running'
            BEGIN
                SELECT RAISE(ABORT, 'artifacts can only be added while the run is running');
            END
            """,
            """
            CREATE TRIGGER run_transitions_advance_only
            BEFORE INSERT ON run_transitions
            WHEN (
                SELECT status FROM runs WHERE id = NEW.run_id
            ) IS NOT 'running'
            OR NEW.seq <> COALESCE(
                (SELECT MAX(seq) FROM run_transitions WHERE run_id = NEW.run_id),
                0
            ) + 1
            OR EXISTS (
                SELECT 1 FROM run_transitions t
                WHERE t.run_id = NEW.run_id
                  AND (
                      CASE t.state
                        WHEN 'started' THEN 1 WHEN 'implementing' THEN 2
                        WHEN 'validating' THEN 3 WHEN 'reviewing' THEN 4
                        WHEN 'handing_off' THEN 5
                      END
                  ) >= (
                      CASE NEW.state
                        WHEN 'started' THEN 1 WHEN 'implementing' THEN 2
                        WHEN 'validating' THEN 3 WHEN 'reviewing' THEN 4
                        WHEN 'handing_off' THEN 5
                      END
                  )
            )
            BEGIN
                SELECT RAISE(
                    ABORT,
                    'run phases must strictly advance while the run is running'
                );
            END
            """,
            """
            CREATE TABLE run_budgets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL REFERENCES runs (id),
                kind TEXT NOT NULL,
                limit_amount INTEGER NOT NULL CHECK (limit_amount >= 0),
                consumed INTEGER NOT NULL CHECK (consumed >= 0),
                captured_at TEXT NOT NULL,
                UNIQUE (run_id, kind)
            )
            """,
            """
            CREATE TRIGGER run_budgets_no_replace
            BEFORE INSERT ON run_budgets
            WHEN EXISTS (
                SELECT 1 FROM run_budgets
                WHERE run_id = NEW.run_id AND kind = NEW.kind
            )
            BEGIN
                SELECT RAISE(ABORT, 'run budget snapshots are append-only');
            END
            """,
            """
            CREATE TRIGGER run_budgets_no_replace_id
            BEFORE INSERT ON run_budgets
            WHEN EXISTS (
                SELECT 1 FROM run_budgets WHERE id = NEW.id
            )
            BEGIN
                SELECT RAISE(ABORT, 'run budget snapshots are append-only');
            END
            """,
            """
            CREATE TRIGGER run_budgets_no_update
            BEFORE UPDATE ON run_budgets
            BEGIN
                SELECT RAISE(ABORT, 'run budget snapshots are append-only');
            END
            """,
            """
            CREATE TRIGGER run_budgets_no_delete
            BEFORE DELETE ON run_budgets
            BEGIN
                SELECT RAISE(ABORT, 'run budget snapshots are append-only');
            END
            """,
            """
            CREATE TRIGGER runs_insert_must_start_running
            BEFORE INSERT ON runs
            FOR EACH ROW
            WHEN NEW.status <> 'running'
            BEGIN
                SELECT RAISE(ABORT, 'a run cannot be inserted in a terminal state');
            END
            """,
        ),
    ),
    (
        3,
        (
            # D-100 enforcement (Issue #77): every run row records the L2 policy
            # digest the control plane verified before writing it. Legacy rows
            # keep NULL: the column is adopted from the migration forward and
            # rewriting history is not allowed.
            """
            ALTER TABLE runs ADD COLUMN l2_policy_digest TEXT
            """,
            """
            CREATE TRIGGER runs_policy_digest_shape
            BEFORE INSERT ON runs
            FOR EACH ROW
            WHEN NEW.l2_policy_digest IS NOT NULL
              AND (
                length(NEW.l2_policy_digest) <> 64
                OR NEW.l2_policy_digest GLOB '*[^0-9a-f]*'
              )
            BEGIN
                SELECT RAISE(ABORT, 'a run policy digest must be 64 lowercase hex characters');
            END
            """,
            """
            CREATE TRIGGER runs_policy_digest_immutable
            BEFORE UPDATE OF l2_policy_digest ON runs
            BEGIN
                SELECT RAISE(ABORT, 'run policy digests are immutable');
            END
            """,
        ),
    ),
)

SCHEMA_VERSION = MIGRATIONS[-1][0]
