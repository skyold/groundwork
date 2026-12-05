"""The front desk's project registry (ADR-017).

One front desk manages several target repositories. For each it needs the same
handful of operator facts that `dispatch` otherwise takes from the conversation:
where the working clone is, where the separate controller clone is, where ticket
worktrees go, which reviewed ref admission trusts, and how many tickets may be in
flight at once. The registry holds them so the person says a project's name, not
its paths.

The registry is operator configuration, not policy: it grants no authority and
changes no rule. It lives in the control state directory beside the databases,
never in a repository, so a public repository never names a private project.

This module is pure logic: it parses, validates and renders; the command line
(`frontdesk.py projects`) does the file access.
"""

from __future__ import annotations

import json
import posixpath
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

REGISTRY_SCHEMA_VERSION = 1
REGISTRY_FILE = "projects.json"
DEFAULT_TRUSTED_REF = "origin/main"
DEFAULT_MAX_PARALLEL = 1
MAX_PARALLEL_LIMIT = 4
MAX_PROJECTS = 64

_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
_REPO_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
_REF = re.compile(r"(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
_PROJECT_KEYS = frozenset(
    {
        "name",
        "gh_repo",
        "work_clone",
        "controller_clone",
        "tickets_dir",
        "trusted_ref",
        "max_parallel",
    }
)


class ProjectInputError(ValueError):
    """A project or registry is malformed; nothing was changed."""


@dataclass(frozen=True)
class Project:
    name: str
    gh_repo: str
    work_clone: str
    controller_clone: str
    tickets_dir: str
    trusted_ref: str = DEFAULT_TRUSTED_REF
    max_parallel: int = DEFAULT_MAX_PARALLEL

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "gh_repo": self.gh_repo,
            "work_clone": self.work_clone,
            "controller_clone": self.controller_clone,
            "tickets_dir": self.tickets_dir,
            "trusted_ref": self.trusted_ref,
            "max_parallel": self.max_parallel,
        }


def _absolute(label: str, value: Any) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ProjectInputError(f"{label} must be a non-empty path")
    if not value.startswith("/"):
        raise ProjectInputError(f"{label} must be an absolute path: {value}")
    if ".." in value.split("/"):
        raise ProjectInputError(f"{label} must not contain '..': {value}")
    cleaned = posixpath.normpath(value)
    if cleaned == "/":
        raise ProjectInputError(f"{label} must not be the filesystem root")
    return cleaned


def _inside(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent + "/")


def make_project(
    name: Any,
    gh_repo: Any,
    work_clone: Any,
    *,
    controller_clone: Any = None,
    tickets_dir: Any = None,
    trusted_ref: Any = DEFAULT_TRUSTED_REF,
    max_parallel: Any = DEFAULT_MAX_PARALLEL,
) -> Project:
    """Validate one project, filling the conventional defaults.

    The controller clone defaults to `<repo>-controller` and the ticket
    directory to `<repo>-tickets`, both beside the working clone, matching the
    desktop binding's documented configuration.
    """
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ProjectInputError(
            "name must be lowercase letters, digits and hyphens, starting with a letter"
            " (at most 32 characters)"
        )
    if not isinstance(gh_repo, str) or not _REPO_SLUG.fullmatch(gh_repo):
        raise ProjectInputError("gh_repo must look like OWNER/NAME")
    work = _absolute("work_clone", work_clone)
    repo_name = gh_repo.split("/", 1)[1]
    parent = posixpath.dirname(work)
    controller = _absolute(
        "controller_clone",
        controller_clone if controller_clone is not None else f"{parent}/{repo_name}-controller",
    )
    tickets = _absolute(
        "tickets_dir",
        tickets_dir if tickets_dir is not None else f"{parent}/{repo_name}-tickets",
    )
    if _inside(controller, work) or _inside(work, controller):
        raise ProjectInputError(
            "the controller clone must be a separate clone, not the working clone or"
            " a directory inside it"
        )
    for label, path in (("tickets_dir", tickets),):
        for other_label, other in (("work_clone", work), ("controller_clone", controller)):
            if _inside(path, other) or _inside(other, path):
                raise ProjectInputError(f"{label} must not overlap {other_label}")
    if not isinstance(trusted_ref, str) or not _REF.fullmatch(trusted_ref):
        raise ProjectInputError("trusted_ref must be a plain ref name such as origin/main")
    if isinstance(max_parallel, bool) or not isinstance(max_parallel, int):
        raise ProjectInputError("max_parallel must be an integer")
    if not 1 <= max_parallel <= MAX_PARALLEL_LIMIT:
        raise ProjectInputError(f"max_parallel must be between 1 and {MAX_PARALLEL_LIMIT}")
    return Project(
        name=name,
        gh_repo=gh_repo,
        work_clone=work,
        controller_clone=controller,
        tickets_dir=tickets,
        trusted_ref=trusted_ref,
        max_parallel=max_parallel,
    )


def _check_unique(projects: Sequence[Project]) -> None:
    if len(projects) > MAX_PROJECTS:
        raise ProjectInputError(f"more than {MAX_PROJECTS} projects")
    seen: dict[str, dict[str, str]] = {"name": {}, "gh_repo": {}, "controller_clone": {}}
    for project in projects:
        for key in seen:
            value = getattr(project, key)
            if value in seen[key]:
                raise ProjectInputError(f"{key} {value} is used by more than one project")
            seen[key][value] = project.name


def parse_registry(text: str) -> tuple[Project, ...]:
    """Parse the registry file. An empty text is an empty registry."""
    if not text.strip():
        return ()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProjectInputError(f"the registry is not valid JSON: {exc}") from exc
    if not isinstance(data, Mapping) or data.get("schema_version") != REGISTRY_SCHEMA_VERSION:
        raise ProjectInputError(
            f"the registry must be an object with schema_version {REGISTRY_SCHEMA_VERSION}"
        )
    unknown_top = set(data) - {"schema_version", "projects"}
    if unknown_top:
        raise ProjectInputError(f"the registry has unknown keys: {sorted(unknown_top)}")
    entries = data.get("projects")
    if not isinstance(entries, list):
        raise ProjectInputError("the registry has no projects list")
    projects: list[Project] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise ProjectInputError(f"project {index} is not an object")
        unknown = set(entry) - _PROJECT_KEYS
        if unknown:
            raise ProjectInputError(f"project {index} has unknown keys: {sorted(unknown)}")
        projects.append(
            make_project(
                entry.get("name"),
                entry.get("gh_repo"),
                entry.get("work_clone"),
                controller_clone=entry.get("controller_clone"),
                tickets_dir=entry.get("tickets_dir"),
                trusted_ref=entry.get("trusted_ref", DEFAULT_TRUSTED_REF),
                max_parallel=entry.get("max_parallel", DEFAULT_MAX_PARALLEL),
            )
        )
    _check_unique(projects)
    return tuple(projects)


def render_registry(projects: Iterable[Project]) -> str:
    items = tuple(projects)
    _check_unique(items)
    payload = {
        "schema_version": REGISTRY_SCHEMA_VERSION,
        "projects": [project.as_dict() for project in items],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def add_project(
    projects: Sequence[Project], project: Project, *, replace: bool = False
) -> tuple[Project, ...]:
    """Return the registry with `project` added (or replacing the same name)."""
    existing = [item for item in projects if item.name == project.name]
    if existing and not replace:
        raise ProjectInputError(
            f"project {project.name} is already registered; pass replace to update it"
        )
    if existing:
        result = tuple(project if item.name == project.name else item for item in projects)
    else:
        result = (*projects, project)
    _check_unique(result)
    return result


def remove_project(projects: Sequence[Project], name: str) -> tuple[Project, ...]:
    if not any(item.name == name for item in projects):
        raise ProjectInputError(f"project {name} is not registered")
    return tuple(item for item in projects if item.name != name)


def find_project(projects: Sequence[Project], name: str) -> Project:
    for item in projects:
        if item.name == name:
            return item
    raise ProjectInputError(f"project {name} is not registered")


__all__ = [
    "DEFAULT_MAX_PARALLEL",
    "DEFAULT_TRUSTED_REF",
    "MAX_PARALLEL_LIMIT",
    "MAX_PROJECTS",
    "Project",
    "ProjectInputError",
    "REGISTRY_FILE",
    "REGISTRY_SCHEMA_VERSION",
    "add_project",
    "find_project",
    "make_project",
    "parse_registry",
    "remove_project",
    "render_registry",
]
