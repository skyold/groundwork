"""Explicit, fail-closed error types for the local control plane.

Every error means "no state change" unless the raising method documents a
recorded transition. Callers must not translate these into success, and no
error carries secrets or repository contents.
"""

from __future__ import annotations


class ControlPlaneError(Exception):
    """Base class for deterministic control plane failures."""


class UnsafeDatabasePath(ControlPlaneError):
    """The database path is relative or lives inside the checkout/worktree."""


class UnsupportedSchemaVersion(ControlPlaneError):
    """The database schema is newer than the code and cannot be downgraded."""


class SchemaMigrationError(ControlPlaneError):
    """A migration failed and the whole transaction was rolled back."""


class ControllerInstanceLocked(ControlPlaneError):
    """Another controller instance already holds the single-instance lock."""


class DuplicateRecord(ControlPlaneError):
    """An immutable identity was recorded twice."""


class UnknownRecord(ControlPlaneError):
    """The referenced record does not exist."""


class EnvelopeNotFrozen(ControlPlaneError):
    """Work graphs and work items require a frozen delegation envelope."""


class ImmutableEnvelope(ControlPlaneError):
    """A frozen delegation envelope cannot be modified."""


class InvalidWorkItemTransition(ControlPlaneError):
    """The requested work item state transition is not allowed."""


class ClaimConflict(ControlPlaneError):
    """Another active claim, or another run, already owns the work item."""


class ClaimNotFound(ControlPlaneError):
    """The claim identity does not exist."""


class ClaimExpired(ControlPlaneError):
    """The claim lease expired; it must be taken over, not extended."""


class LeaseNotExpired(ControlPlaneError):
    """Takeover is only allowed after the lease expired."""


class BudgetExhausted(ControlPlaneError):
    """The budget increment would exceed its limit; nothing was written."""


class BudgetLimitMismatch(ControlPlaneError):
    """The budget limit differs from the limit recorded for this counter."""


class OperationConflict(ControlPlaneError):
    """The operation key exists with a different kind, payload, or state."""


class OperationNotReconciled(ControlPlaneError):
    """An unknown outbound result must be reconciled before it can succeed."""


class ClosureDenied(ControlPlaneError):
    """The closure policy does not authorize this closure; nothing was written."""


class EnvelopeCapacityExceeded(ControlPlaneError):
    """The work graph already reached the envelope's maximum work item count."""


class UnsafeWorktreePath(ControlPlaneError):
    """The worktree path is relative, inside the checkout, or outside its root."""


class WorktreeNotClean(ControlPlaneError):
    """The checkout or worktree has tracked or untracked changes."""


class WorktreeDrifted(ControlPlaneError):
    """The recorded base or head SHA no longer matches the repository state."""


class WorktreeConflict(ControlPlaneError):
    """The worktree lifecycle record and the filesystem disagree; stop."""


class WorktreeFactCommitUncertain(ControlPlaneError):
    """The COMMIT that records a worktree fact failed with an unknown outcome.

    The SQLite commit may or may not have taken effect.  Every artifact it
    describes -- the worktree directory, its branch and the durable intent --
    is therefore recovery evidence and must be kept, never deleted.
    """
class InvalidRunTransition(ControlPlaneError):
    """The run is not running, or the requested transition is not allowed."""
class InvalidReviewInput(ControlPlaneError):
    """A review plan, outcome, or availability map violates the review contract."""
class InvalidPlanningInput(ControlPlaneError):
    """A tracking request is malformed; no plan was produced."""


class InvalidFinding(ControlPlaneError):
    """A finding lacks usable evidence or a dedupe key could not be computed."""


class WritebackTimeout(ControlPlaneError):
    """An outbound write timed out and may or may not have taken effect."""


class WritebackOutcomeUnknown(ControlPlaneError):
    """The outbound write was not recorded; resolve the external state first."""


class WritebackNeedsReconciliation(ControlPlaneError):
    """A previous attempt did not record its outcome and must be resolved."""


class WritebackFailed(ControlPlaneError):
    """The external system confirms the write did not take effect."""


class HandoffConflict(ControlPlaneError):
    """The acceptance marker is not allowed here or conflicts with a recorded marker."""


class PolicyGateRejected(ControlPlaneError):
    """The checkout's L2 policy does not satisfy the sealed or registered lock."""

