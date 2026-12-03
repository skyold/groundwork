"""Deterministic contract stub for the engine adapters (E1 evidence 4, Issue #42).

The stub exercises the whole contract without touching a worktree, a network or
a clock: a plan is a sequence of typed steps, simulated elapsed time is compared
with the request timeout, and cancellation is observed between steps.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .contract import (
    CancelToken,
    EngineArtifact,
    EngineCancelled,
    EngineCrashed,
    EngineRequest,
    EngineResult,
    EngineTimeout,
)


@dataclass(frozen=True)
class SimulateStep:
    """Advance simulated elapsed time (no real sleeping)."""

    seconds: float

    def __post_init__(self) -> None:
        if isinstance(self.seconds, bool) or not isinstance(self.seconds, (int, float)):
            raise ValueError("seconds must be a number")
        if not math.isfinite(self.seconds) or self.seconds < 0:
            raise ValueError("seconds must be finite and not negative")


@dataclass(frozen=True)
class ArtifactStep:
    """Emit one artifact."""

    label: str
    kind: str = "other"
    data: bytes = b""


@dataclass(frozen=True)
class SucceedStep:
    """End the plan successfully; the head defaults to the request base SHA."""

    head_sha: str | None = None


@dataclass(frozen=True)
class FailStep:
    """End the plan as failed."""

    detail: str = "the engine reported failure"


@dataclass(frozen=True)
class PartialStep:
    """End the plan as partial (some artifacts were produced)."""

    head_sha: str | None = None
    detail: str = "the engine reported partial completion"


@dataclass(frozen=True)
class CrashStep:
    """Raise an unclassified engine crash."""

    detail: str = "the engine crashed"


@dataclass(frozen=True)
class CancelStep:
    """Raise a cooperative cancellation from inside the engine."""

    detail: str = "the engine was cancelled"


class DeterministicStubEngine:
    """Engine whose behaviour is a declared, reproducible plan."""

    engine_name = "deterministic-stub-engine"
    engine_version = "1.0.0"

    def __init__(
        self,
        plan: tuple[object, ...],
        *,
        engine_name: str | None = None,
        engine_version: str | None = None,
    ) -> None:
        if not isinstance(plan, tuple) or not plan:
            raise ValueError("plan must be a non-empty tuple of steps")
        self._plan = plan
        if engine_name is not None:
            self.engine_name = engine_name
        if engine_version is not None:
            self.engine_version = engine_version

    def execute(
        self, request: EngineRequest, *, cancel: CancelToken | None = None
    ) -> EngineResult:
        artifacts: list[EngineArtifact] = []
        elapsed = 0.0
        for step in self._plan:
            if cancel is not None and cancel.cancelled:
                raise EngineCancelled(
                    "the caller cancelled before the next step",
                    artifacts=tuple(artifacts),
                )
            if isinstance(step, SimulateStep):
                elapsed += step.seconds
                if elapsed > request.timeout_seconds:
                    raise EngineTimeout(
                        f"simulated elapsed time {elapsed:.3f}s exceeds timeout"
                        f" {request.timeout_seconds:.3f}s",
                        artifacts=tuple(artifacts),
                    )
            elif isinstance(step, ArtifactStep):
                artifacts.append(
                    EngineArtifact(label=step.label, kind=step.kind, data=step.data)
                )
            elif isinstance(step, SucceedStep):
                head = step.head_sha or request.base_sha
                return EngineResult(
                    outcome="succeeded",
                    head_sha=head,
                    artifacts=tuple(artifacts),
                    detail="the stub plan completed",
                )
            elif isinstance(step, FailStep):
                return EngineResult(
                    outcome="failed", artifacts=tuple(artifacts), detail=step.detail
                )
            elif isinstance(step, PartialStep):
                return EngineResult(
                    outcome="partial",
                    head_sha=step.head_sha,
                    artifacts=tuple(artifacts),
                    detail=step.detail,
                )
            elif isinstance(step, CrashStep):
                raise EngineCrashed(step.detail, artifacts=tuple(artifacts))
            elif isinstance(step, CancelStep):
                raise EngineCancelled(step.detail, artifacts=tuple(artifacts))
            else:
                raise ValueError(f"unknown stub step {step!r}")
        raise ValueError("the stub plan ended without a terminal step")
