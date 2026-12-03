"""Development engine adapters for the local controller (E1 evidence 4, Issue #42).

The package defines the engine contract, a deterministic contract stub, one real
local tool (git-apply) and the orchestrator that records every attempt in the
control plane. It performs no network access, holds no credentials and never
merges or deploys anything.
"""

from .contract import (
    CancelToken,
    ENGINE_OUTCOMES,
    Engine,
    EngineArtifact,
    EngineCancelled,
    EngineCrashed,
    EngineError,
    EngineRequest,
    EngineResult,
    EngineTimeout,
    InvalidEngineResult,
)
from .local_patch import LocalPatchEngine
from .orchestrator import EngineOrchestrator
from .stub import (
    ArtifactStep,
    CancelStep,
    CrashStep,
    DeterministicStubEngine,
    FailStep,
    PartialStep,
    SimulateStep,
    SucceedStep,
)

__all__ = [
    "ArtifactStep", "CancelStep", "CancelToken", "CrashStep",
    "DeterministicStubEngine", "ENGINE_OUTCOMES", "Engine", "EngineArtifact",
    "EngineCancelled", "EngineCrashed", "EngineError", "EngineOrchestrator",
    "EngineRequest", "EngineResult", "EngineTimeout", "FailStep",
    "InvalidEngineResult", "LocalPatchEngine", "PartialStep", "SimulateStep",
    "SucceedStep",
]
