"""Goal-level scheduling for the front desk (ADR-017).

A goal is split into Change Issues. This module decides, from facts the
splitter declares for each Issue, which Issues may be dispatched in parallel
and which must wait or go to a person. It is pure logic: no Git, no network,
no state. The command line entry is `frontdesk.py plan`.

Rules, all fail-closed:
- a dependency is satisfied only by an earlier wave, never by the same wave;
  admission bases a branch on the trusted ref, so a dependent Issue can only
  start after the Issue it depends on has been merged;
- two Issues share a wave only when none of their declared paths is equal to,
  an ancestor of, or a descendant of a path of the other; an Issue that
  declares no paths conflicts with every other Issue and runs alone;
- an Issue whose risk is above the front desk ceiling, or whose paths touch
  the verification surface, is never scheduled (`needs_human`), and neither is
  anything that depends on it, directly or not (`blocked`);
- a wave never holds more than `max_parallel` Issues;
- a malformed input, an unknown or self dependency, or a dependency cycle is an
  input error, not a plan.

The declared paths are a promise by the splitter, not an observation. The gate
still verifies each pull request on its own, and a pull request that touches a
file outside its Issue's scope is a stopping condition of the dispatch flow.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from .admission import FRONTDESK_RISK_CEILING
from .surface import touches_verification_surface

PLAN_SCHEMA_VERSION = 1
PLANNED = "PLANNED"
NEEDS_HUMAN = "NEEDS_HUMAN"
MAX_PARALLEL_LIMIT = 4
MAX_UNITS = 64

_UNIT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._#-]{0,63}")
_RISKS = ("R0", "R1", "R2", "R3")
_GLOB = re.compile(r"[*?\[\]{}]")
_UNIT_KEYS = frozenset({"id", "depends_on", "paths", "risk"})


class ScheduleInputError(ValueError):
    """The scheduling input cannot be turned into a plan."""


@dataclass(frozen=True)
class WorkUnit:
    """One Change Issue as the splitter declares it."""

    id: str
    paths: tuple[str, ...]
    depends_on: tuple[str, ...] = ()
    risk: str = "R1"


@dataclass(frozen=True)
class Plan:
    """The result of scheduling: dispatch order plus what cannot be dispatched."""

    waves: tuple[tuple[str, ...], ...]
    needs_human: tuple[tuple[str, tuple[str, ...]], ...]
    blocked: tuple[tuple[str, tuple[str, ...]], ...]
    max_parallel: int
    risk_ceiling: str

    @property
    def decision(self) -> str:
        return NEEDS_HUMAN if self.needs_human or self.blocked else PLANNED

    @property
    def exit_code(self) -> int:
        return 3 if self.decision == NEEDS_HUMAN else 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": PLAN_SCHEMA_VERSION,
            "command": "plan",
            "decision": self.decision,
            "exit_code": self.exit_code,
            "max_parallel": self.max_parallel,
            "risk_ceiling": self.risk_ceiling,
            "waves": [list(wave) for wave in self.waves],
            "needs_human": [
                {"id": unit, "reasons": list(reasons)} for unit, reasons in self.needs_human
            ],
            "blocked": [
                {"id": unit, "reasons": list(reasons)} for unit, reasons in self.blocked
            ],
        }


def _normalise_path(path: str) -> str:
    """Compare paths as the verification surface does (NFC, case-folded)."""
    text = unicodedata.normalize("NFC", path).replace("\\", "/")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    return "/".join(parts).casefold()


def _check_path(unit: str, path: Any) -> str:
    if not isinstance(path, str) or not path.strip():
        raise ScheduleInputError(f"{unit}: a path must be a non-empty string")
    if "\x00" in path:
        raise ScheduleInputError(f"{unit}: a path contains a NUL byte")
    normalised = path.replace("\\", "/")
    if normalised.startswith("/") or re.match(r"[A-Za-z]:", normalised):
        raise ScheduleInputError(f"{unit}: path {path!r} must be relative to the repository")
    if ".." in normalised.split("/"):
        raise ScheduleInputError(f"{unit}: path {path!r} must not contain '..'")
    if _GLOB.search(path):
        raise ScheduleInputError(
            f"{unit}: path {path!r} is a pattern; declare the directory that contains the"
            " files instead, because a pattern cannot be compared reliably"
        )
    return path


def parse_units(raw: Any) -> tuple[WorkUnit, ...]:
    """Validate the splitter's JSON (a list of objects) into work units."""
    if isinstance(raw, Mapping):
        raw = raw.get("items")
    if not isinstance(raw, list):
        raise ScheduleInputError("the input must be a list of items (or {\"items\": [...]})")
    if not raw:
        raise ScheduleInputError("the input has no items")
    if len(raw) > MAX_UNITS:
        raise ScheduleInputError(f"the input has more than {MAX_UNITS} items")
    units: list[WorkUnit] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise ScheduleInputError(f"item {index} is not an object")
        unknown = set(entry) - _UNIT_KEYS
        if unknown:
            raise ScheduleInputError(f"item {index} has unknown keys: {sorted(unknown)}")
        identifier = entry.get("id")
        if isinstance(identifier, int) and not isinstance(identifier, bool):
            identifier = str(identifier)
        if not isinstance(identifier, str) or not _UNIT_ID.fullmatch(identifier):
            raise ScheduleInputError(f"item {index} has no valid id")
        if identifier in seen:
            raise ScheduleInputError(f"duplicate id {identifier}")
        seen.add(identifier)
        risk = entry.get("risk", "R1")
        if risk not in _RISKS:
            raise ScheduleInputError(f"{identifier}: risk must be one of {', '.join(_RISKS)}")
        depends = entry.get("depends_on", [])
        paths = entry.get("paths", [])
        if not isinstance(depends, list) or not isinstance(paths, list):
            raise ScheduleInputError(f"{identifier}: depends_on and paths must be lists")
        names: list[str] = []
        for dependency in depends:
            if isinstance(dependency, int) and not isinstance(dependency, bool):
                dependency = str(dependency)
            if not isinstance(dependency, str) or not _UNIT_ID.fullmatch(dependency):
                raise ScheduleInputError(f"{identifier}: invalid dependency {dependency!r}")
            names.append(dependency)
        units.append(
            WorkUnit(
                id=identifier,
                paths=tuple(_check_path(identifier, path) for path in paths),
                depends_on=tuple(dict.fromkeys(names)),
                risk=risk,
            )
        )
    return tuple(units)


def _check_graph(units: Sequence[WorkUnit]) -> None:
    ids = {unit.id for unit in units}
    for unit in units:
        for dependency in unit.depends_on:
            if dependency == unit.id:
                raise ScheduleInputError(f"{unit.id} depends on itself")
            if dependency not in ids:
                raise ScheduleInputError(f"{unit.id} depends on unknown item {dependency}")
    remaining = {unit.id: set(unit.depends_on) for unit in units}
    while remaining:
        ready = [name for name, deps in remaining.items() if not deps]
        if not ready:
            raise ScheduleInputError(
                "dependency cycle among: " + ", ".join(sorted(remaining))
            )
        for name in ready:
            del remaining[name]
        for deps in remaining.values():
            deps.difference_update(ready)


def _overlap(left: Iterable[str], right: Iterable[str]) -> bool:
    first = [_normalise_path(path) for path in left]
    second = [_normalise_path(path) for path in right]
    if not first or not second:
        return True  # an undeclared scope may be anywhere
    for a in first:
        for b in second:
            if not a or not b or a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                return True
    return False


def _exclusion_reasons(unit: WorkUnit, ceiling: str) -> tuple[str, ...]:
    reasons: list[str] = []
    if int(unit.risk[1]) > int(ceiling[1]):
        reasons.append(
            f"risk {unit.risk} is above the front desk ceiling {ceiling};"
            " deliver it through deliver-change with a person"
        )
    touched = sorted(path for path in unit.paths if touches_verification_surface(path))
    if touched:
        reasons.append(
            "touches the verification surface (gate would conclude NEEDS_HUMAN): "
            + ", ".join(touched)
        )
    return tuple(reasons)


def plan_waves(
    units: Sequence[WorkUnit],
    *,
    max_parallel: int,
    risk_ceiling: str = FRONTDESK_RISK_CEILING,
) -> Plan:
    """Order the units into waves of Issues that can be dispatched together."""
    if isinstance(max_parallel, bool) or not isinstance(max_parallel, int):
        raise ScheduleInputError("max_parallel must be an integer")
    if not 1 <= max_parallel <= MAX_PARALLEL_LIMIT:
        raise ScheduleInputError(f"max_parallel must be between 1 and {MAX_PARALLEL_LIMIT}")
    if risk_ceiling not in _RISKS:
        raise ScheduleInputError("risk_ceiling must be R0, R1, R2 or R3")
    _check_graph(units)

    excluded: dict[str, tuple[str, ...]] = {}
    for unit in units:
        reasons = _exclusion_reasons(unit, risk_ceiling)
        if reasons:
            excluded[unit.id] = reasons
    blocked: dict[str, tuple[str, ...]] = {}
    changed = True
    while changed:
        changed = False
        for unit in units:
            if unit.id in excluded or unit.id in blocked:
                continue
            stuck = [d for d in unit.depends_on if d in excluded or d in blocked]
            if stuck:
                blocked[unit.id] = tuple(f"depends on {d}, which cannot be dispatched" for d in stuck)
                changed = True

    pending = [unit for unit in units if unit.id not in excluded and unit.id not in blocked]
    done: set[str] = set()
    waves: list[tuple[str, ...]] = []
    while pending:
        eligible = [unit for unit in pending if all(d in done for d in unit.depends_on)]
        # The graph is acyclic and every dependency is schedulable or excluded
        # above, so something is always eligible.
        wave: list[WorkUnit] = []
        for unit in eligible:
            if len(wave) >= max_parallel:
                break
            if any(_overlap(unit.paths, other.paths) for other in wave):
                continue
            wave.append(unit)
        waves.append(tuple(unit.id for unit in wave))
        done.update(unit.id for unit in wave)
        pending = [unit for unit in pending if unit.id not in done]
    order = {unit.id: index for index, unit in enumerate(units)}
    return Plan(
        waves=tuple(waves),
        needs_human=tuple(sorted(excluded.items(), key=lambda item: order[item[0]])),
        blocked=tuple(sorted(blocked.items(), key=lambda item: order[item[0]])),
        max_parallel=max_parallel,
        risk_ceiling=risk_ceiling,
    )


__all__ = [
    "MAX_PARALLEL_LIMIT",
    "MAX_UNITS",
    "NEEDS_HUMAN",
    "PLANNED",
    "PLAN_SCHEMA_VERSION",
    "Plan",
    "ScheduleInputError",
    "WorkUnit",
    "parse_units",
    "plan_waves",
]
