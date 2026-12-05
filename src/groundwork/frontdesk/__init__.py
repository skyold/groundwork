"""External front desk integration (ADR-016).

A front desk (DSH superagent, a self-built dispatcher, or a person) receives
instructions and runs coding agents. Groundwork owns only admission and
release: `admit` turns an explicit request into a Claim after the target
repository's intake contract passes, `gate` re-verifies the pull request on a
fixed head SHA in a controller-owned worktree (logic in the `gate` submodule),
and `settle` retires the admission after merge or close.

This package is pure logic: it starts no process, runs no Git and touches no
network. The command line entry that does lives in
`.agents/skills/deliver-change/scripts/frontdesk.py` (ADR-016 rule 8).
"""

from __future__ import annotations

from . import gate

from .admission import (
    ADMITTED,
    DEFAULT_LEASE_SECONDS,
    EXIT_CODES,
    EXTERNAL_WORKTREE_PREFIX,
    FRONTDESK_ISSUE_CLASS,
    FRONTDESK_RISK_CEILING,
    MAX_LEASE_SECONDS,
    NEEDS_HUMAN,
    NOT_ADMITTED,
    RESULT_SCHEMA_VERSION,
    UNAVAILABLE,
    WORKSPACE_CONTROLLER,
    WORKSPACE_EXTERNAL,
    WORKSPACE_MODES,
    AdmissionIds,
    AdmissionInputError,
    AdmissionRequest,
    AdmissionResult,
    ExternalRef,
    IntakeReport,
    admission_ids,
    admit,
    branch_for,
    list_admissions,
    render_delivery_fragment,
)
from .projects import (
    Project,
    ProjectInputError,
    add_project,
    find_project,
    make_project,
    parse_registry,
    remove_project,
    render_registry,
)
from .schedule import (
    Plan,
    ScheduleInputError,
    WorkUnit,
    parse_units,
    plan_waves,
)
from .surface import (
    VERIFICATION_SURFACE_DIRECTORIES,
    VERIFICATION_SURFACE_FILES,
    manifest_command_paths,
    touches_verification_surface,
    verification_surface_changes,
)

__all__ = [
    "gate",
    "ADMITTED",
    "DEFAULT_LEASE_SECONDS",
    "EXIT_CODES",
    "EXTERNAL_WORKTREE_PREFIX",
    "FRONTDESK_ISSUE_CLASS",
    "FRONTDESK_RISK_CEILING",
    "MAX_LEASE_SECONDS",
    "NEEDS_HUMAN",
    "NOT_ADMITTED",
    "RESULT_SCHEMA_VERSION",
    "UNAVAILABLE",
    "Plan",
    "Project",
    "ProjectInputError",
    "ScheduleInputError",
    "WorkUnit",
    "add_project",
    "find_project",
    "make_project",
    "parse_registry",
    "parse_units",
    "plan_waves",
    "remove_project",
    "render_registry",
    "VERIFICATION_SURFACE_DIRECTORIES",
    "VERIFICATION_SURFACE_FILES",
    "WORKSPACE_CONTROLLER",
    "WORKSPACE_EXTERNAL",
    "WORKSPACE_MODES",
    "AdmissionIds",
    "AdmissionInputError",
    "AdmissionRequest",
    "AdmissionResult",
    "ExternalRef",
    "IntakeReport",
    "admission_ids",
    "admit",
    "branch_for",
    "list_admissions",
    "manifest_command_paths",
    "render_delivery_fragment",
    "touches_verification_surface",
    "verification_surface_changes",
]
