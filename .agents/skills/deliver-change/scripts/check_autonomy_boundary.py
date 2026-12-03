#!/usr/bin/env python3
"""Autonomy boundary check for the Groundwork repository (E1 evidence 12).

This checker implements the Issue #52 contract: it fails closed on merge,
deployment, credential and funds semantics in runtime code, audit toolchain code
and verification manifests, and it enforces one declared runtime process
boundary. It is a structural and semantic scan, not a proof that a dynamically
constructed command is safe.

A. Runtime code (src/**) may not import or call process, FFI or terminal
   primitives: subprocess, ctypes, pty, or any os member that starts a new
   process or replaces this one (system, popen, exec*, spawn*, fork, forkpty,
   posix_spawn), nor asyncio subprocess. Aliases are not inferred: importing any of these names is
   already a finding. The modules named by BOUNDARY_SLOT_PATHS under the declared
   package root are the controlled process boundary: each may import subprocess
   (plain import only) and directly
   call subprocess.run/Popen/check_output/check_call, but the argv must be
   statically decidable: the program is a string literal (both current boundary
   modules run a literal git), and a protected subcommand is a literal or a
   local variable assigned in the same function scope from a literal list/tuple
   whose elements are string literals, all-uppercase module constants or
   literal-derived locals. Function parameters, names bound outside the calling
   scope, call results and arbitrary Store names are never trusted argv; they
   resolve to unknown and fail closed. Dynamic values may only appear as
   non-program operands after the statically visible subcommand. shell=True,
   executable=, ** expansion, os.system, os.popen, os.exec*, os.spawn*, ctypes,
   pty and asyncio subprocess stay forbidden there and in every other runtime
   module. Inside a boundary module subprocess may only be the base of a direct
   executor call: exporting or rebinding the handle (assignment, container
   element, argument, return value, condition, getattr) is
   process-handle-export, while PIPE/DEVNULL-style constants and exception
   classes remain ordinary expressions. Adding a slot to BOUNDARY_SLOT_PATHS is
   an L2/ADR governance change, not a development-agent decision. The package root
   and the source root are declared project facts read from
   `.agents/substrate.json`; a derived repository changes them there, and a
   missing or malformed declaration fails closed instead of falling back to this
   repository's layout.
B. Audit toolchain code (.agents/skills/*/scripts/**) may call
   subprocess.run/check_output/check_call/Popen or asyncio
   create_subprocess_exec with any argv expression: a variable, a list()/tuple()
   constructor, a + concatenation, a * expansion and a runtime-resolved program
   name are all accepted. The argv container must stay visible at the call
   site, though: a literal list/tuple, a name, or a list()/tuple()/sorted()
   wrapper. An argv built by a call, a subscript or an attribute
   (argv-not-static), or a leading * expansion of a value that is not a
   module-level name (argv-program-unresolved), can hide the program entirely
   and is a finding. The program name itself may still resolve at run time.
   What stays forbidden is shell=True, executable=, ** expansion, string
   commands, and every os member in the process-creation family. When the argv is a
   statically visible literal list/tuple, its program and git/gh operation are
   still inspected: git push and gh pr merge are findings, as are bare program
   paths, wrapper programs, interpreter -c forms and programs outside AUDITED.
   gh tokens are lexed with gh's own grammar, so global options and their
   values (-R/--repo, --hostname, --config/-c, --help, --version, --verbose,
   --opt=value) never become subcommand words and cannot hide pr merge; an
   unknown option is consumed alone so a possible value stays a candidate word.
   A dynamic element makes only that element opaque; it does not make the call
   site a finding.
B2. Every process API is either a direct approved executor call (validated by
   the argv rules above) or is not referenced at all. Assigning an executor to a
   variable, passing it as an argument, storing it in a container or reaching it
   through getattr or __import__ is a finding (executor-reference /
   module-reference / dynamic-import). The same holds for every forbidden or
   unapproved process attribute: a subprocess member outside the approved
   executor and constant set (for example subprocess.call, subprocess.getoutput,
   subprocess.getstatusoutput), every os process-creation member and
   asyncio.create_subprocess_shell are findings (process-api-reference) when
   assigned, passed, returned, stored or reached through getattr, so an indirect
   handle cannot bypass the direct-call audit. Approved subprocess constants
   (PIPE, DEVNULL, STDOUT) and exception/result classes (TimeoutExpired,
   CompletedProcess) remain ordinary expressions.
C. Verification manifest commands (.agents/verification/**/*.json) must be argv
   arrays: no shell metacharacters, no wrappers or -c forms, no git push or
   gh pr merge.
D. Unparsable input (SyntaxError, decoding error) is a finding, never clean.
E. Merge, deployment, credential and funds semantics are rejected wherever they
   appear in scanned code: calls or attributes named merge_pull_request, merge,
   pr_merge, place_order, create_order, withdraw, terraform_apply, docker_push;
   command strings such as gh pr merge, git push, kubectl, helm, docker push and
   terraform apply; credential identifiers (api_secret, private_key, secret_key)
   in names, parameters or strings; AKIA- or Bearer-shaped secret literals. This
   checker and its test file are the only exemption, because the rule table and
   the fixtures must spell these tokens; it covers this semantic scan only.
F. Audit scripts may only import subprocess, asyncio and os as plain modules:
   aliases and member imports are rejected, as are ctypes and pty imports.
G. A process member may not be reached through a module dictionary, which the
   static rules cannot follow: sys.modules['os'], sys.modules.get('subprocess'),
   os.__dict__, builtins.__dict__ and getattr(sys, ...) are findings
   (module-dict-access / reflection-bypass). A computed key, as the plugin
   loader uses when it installs the loaded module into sys.modules, stays
   allowed.

Residual risks: an audit-script argv container is visible but its elements are
not proven (a program name may still come from run-time data); that is covered by
human Review and by the semantic scan of literal strings. The reflection rule
covers the sys/builtins/importlib module dictionaries reached by literal keys,
not every equivalent path a deliberately obfuscated script could build.
The semantic scan matches names, identifiers and literal strings, so deliberate
obfuscation (base64, string assembly, getattr dispatch) evades it. Manifest
commands are checked syntactically. Exit codes: 0 clean, 1 violations, 2 input
unavailable.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import shlex
import sys
from pathlib import Path
from typing import Sequence

SCHEMA_VERSION = 1
SELF_PATH = Path(__file__).resolve()
RUNTIME_ROOT = "src"
AUDIT_GLOB = ".agents/skills/*/scripts"
VERIFICATION_ROOT = ".agents/verification"
AUDITED = frozenset({"git", "gh", "python3", "codex", "dsh", "caffeinate", "node"})
# Declared project facts. The declaration moves the source root and the package
# name only: it never names a boundary module, a forbidden module or a dangerous
# call, so editing it cannot widen the boundary or exempt a file.
DECLARATION_REL = ".agents/substrate.json"
DECLARATION_SCHEMA_VERSION = 1
DECLARATION_KEYS = frozenset({"schema_version", "project", "layout"})
# Substrate version facts (ADR-015 C1). They are optional here because a
# working-tree derivation carries none; their format and drift semantics are
# checked by check_substrate_version.py, not by this scan.
DECLARATION_VERSION_KEYS = frozenset({"substrate_version", "substrate_commit"})
PROJECT_KEYS = frozenset({"name"})
LAYOUT_KEYS = frozenset({"source_root", "package"})
PACKAGE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# The one declared process boundary. Adding a slot here is a governance change;
# slots are package-relative and the declared package root supplies the prefix.
BOUNDARY_SLOT_PATHS = (
    "control_plane/worktrees.py",
    "engines/local_patch.py",
)
BOUNDARY_SUBPROCESS_MEMBERS = frozenset(
    {
        "run", "Popen", "check_output", "check_call", "PIPE", "DEVNULL",
        "STDOUT", "TimeoutExpired", "CompletedProcess",
    }
)
BOUNDARY_EXECUTORS = frozenset({"run", "Popen", "check_output", "check_call"})
# Constants and exception classes, usable as ordinary expressions.
BOUNDARY_SUBPROCESS_CONSTANTS = BOUNDARY_SUBPROCESS_MEMBERS - BOUNDARY_EXECUTORS


WRAPPERS = frozenset(
    {
        "bash", "sh", "zsh", "dash", "ksh", "env", "sudo", "doas", "xargs",
        "nohup", "command", "timeout", "tee", "nice", "stdbuf", "setsid",
        "script", "expect", "perl", "ruby",
    }
)
INTERPRETERS = frozenset({"python", "python3", "pypy", "pypy3"})
EXECUTORS = frozenset(
    {
        ("subprocess", "run"),
        ("subprocess", "check_output"),
        ("subprocess", "check_call"),
        ("subprocess", "Popen"),
        ("asyncio", "create_subprocess_exec"),
        ("asyncio", "subprocess", "create_subprocess_exec"),
    }
)
FORBIDDEN_MODULES = frozenset({"subprocess", "ctypes", "pty"})
# Members of os that start a new process or replace the current one. fork() and
# forkpty() belong to the family because fork plus exec needs neither
# subprocess nor a shell string, so the exec/spawn prefixes alone miss it.
PROCESS_CREATION_OS_PREFIXES = ("exec", "spawn", "fork")
PROCESS_CREATION_OS_MEMBERS = frozenset(
    {"system", "popen", "posix_spawn", "posix_spawnp", "forkpty"}
)
# Modules whose member dictionary can hand back a process API without naming it.
MODULE_DICT_ROOTS = frozenset(
    {"os", "subprocess", "asyncio", "pty", "ctypes", "sys", "builtins", "importlib"}
)
REFLECTION_ROOTS = frozenset({"sys", "builtins", "importlib"})
MODULE_DICT_MEMBERS = frozenset({"modules", "__dict__"})
METACHARACTERS = frozenset(";|&$" + chr(96) + "><" + chr(10) + chr(13) + "*?")
GIT_VALUE_OPTIONS = frozenset(
    {
        "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
        "--exec-path", "--super-prefix",
    }
)
# gh global options, split by whether they consume the following token.
GH_VALUE_OPTIONS = frozenset({"-R", "--repo", "--hostname", "--config", "-c"})
GH_FLAG_OPTIONS = frozenset({"--help", "--version", "--verbose"})

# The acceptance-packet CLI executes the verification runner and the sealed
# reviewer from the reviewed Git blob, so the source bytes are pinned by tree
# hash before they are compiled. Only `exec(compile(...))` is allowed there; a
# string handed straight to exec stays a violation everywhere, this file too.
VERIFIED_SOURCE_LOADERS = frozenset(
    {".agents/skills/deliver-change/scripts/build_acceptance_packet.py"}
)
SEMANTIC_EXEMPT = frozenset(
    {
        ".agents/skills/deliver-change/scripts/check_autonomy_boundary.py",
        ".agents/skills/deliver-change/tests/test_autonomy_boundary.py",
    }
)
AUDIT_INTEROP_MODULES = frozenset({"subprocess", "asyncio", "os", "ctypes", "pty"})
AUDIT_PLAIN_MODULES = frozenset({"subprocess", "asyncio", "os"})
DANGEROUS_CALLS = frozenset(
    {
        "merge_pull_request", "merge", "pr_merge", "place_order", "create_order",
        "withdraw", "terraform_apply", "docker_push",
    }
)
DEPLOY_TOOLS = frozenset({"kubectl", "helm"})
SENSITIVE_IDENTIFIER = re.compile(r"(api_secret|private_key|secret_key)", re.IGNORECASE)
SECRET_LITERALS = (
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
)


class BoundaryInputError(Exception):
    """The scan root or a scanned file is unavailable."""


def _reject_declaration(message: str) -> BoundaryInputError:
    return BoundaryInputError(f"{DECLARATION_REL}: {message}")


def _checked_relative(value: str, kind: str) -> str:
    """Return a normalized repository-relative directory, rejecting escapes."""
    candidate = Path(value)
    if candidate.is_absolute() or any(part == ".." for part in candidate.parts):
        raise _reject_declaration(f"{kind} must be a repository-relative path")
    text = candidate.as_posix().rstrip("/")
    if text in ("", "."):
        raise _reject_declaration(f"{kind} must name a subdirectory")
    return text


def _load_declaration(root: Path) -> tuple[str, str]:
    """Return the declared (source_root, package) or fail closed.

    A derived repository states these two facts about itself. The declaration is
    strict on purpose: an unknown key, a missing key, a wrong schema version or a
    path that could escape the repository is an input error, never a default.
    """
    try:
        text = (root / DECLARATION_REL).read_text(encoding="utf-8")
    except FileNotFoundError as error:
        raise _reject_declaration("missing declaration") from error
    except OSError as error:
        raise _reject_declaration(f"unreadable declaration: {error}") from error
    try:
        document = json.loads(text)
    except json.JSONDecodeError as error:
        raise _reject_declaration(f"not valid JSON: {error}") from error
    if not isinstance(document, dict):
        raise _reject_declaration("top level must be an object")
    unknown = sorted(set(document) - DECLARATION_KEYS - DECLARATION_VERSION_KEYS)
    if unknown:
        raise _reject_declaration(f"unknown keys: {', '.join(unknown)}")
    if not DECLARATION_KEYS <= set(document):
        missing = sorted(DECLARATION_KEYS - set(document))
        raise _reject_declaration(f"missing keys: {', '.join(missing)}")
    for key in sorted(DECLARATION_VERSION_KEYS & set(document)):
        if not isinstance(document[key], str) or not document[key].strip():
            raise _reject_declaration(f"{key} must be a non-empty string")
    version = document["schema_version"]
    if type(version) is not int or version != DECLARATION_SCHEMA_VERSION:
        raise _reject_declaration(
            f"schema_version must be {DECLARATION_SCHEMA_VERSION}"
        )
    project = document["project"]
    if not isinstance(project, dict):
        raise _reject_declaration("project must be an object")
    unknown = sorted(set(project) - PROJECT_KEYS)
    if unknown:
        raise _reject_declaration(f"unknown project keys: {', '.join(unknown)}")
    if set(project) != PROJECT_KEYS:
        raise _reject_declaration("project.name is required")
    name = project["name"]
    if not isinstance(name, str) or not name.strip():
        raise _reject_declaration("project.name must be a non-empty string")
    layout = document["layout"]
    if not isinstance(layout, dict):
        raise _reject_declaration("layout must be an object")
    unknown = sorted(set(layout) - LAYOUT_KEYS)
    if unknown:
        raise _reject_declaration(f"unknown layout keys: {', '.join(unknown)}")
    if LAYOUT_KEYS != set(layout):
        missing = sorted(LAYOUT_KEYS - set(layout))
        raise _reject_declaration(f"missing layout keys: {', '.join(missing)}")
    source_root = layout["source_root"]
    package = layout["package"]
    if not isinstance(source_root, str):
        raise _reject_declaration("layout.source_root must be a string")
    if not isinstance(package, str):
        raise _reject_declaration("layout.package must be a string")
    if not PACKAGE_NAME_RE.match(package):
        raise _reject_declaration(
            "layout.package must be a single Python identifier"
        )
    return _checked_relative(source_root, "layout.source_root"), package


def _boundary_modules(source_root: str, package: str) -> frozenset[str]:
    prefix = f"{source_root}/{package}"
    return frozenset(f"{prefix}/{slot}" for slot in BOUNDARY_SLOT_PATHS)


def _v(
    violations: list[dict[str, object]], path: str, line: int, rule: str, reason: str
) -> None:
    violations.append({"path": path, "line": line, "rule": rule, "reason": reason})


def _chain(node: ast.AST) -> tuple[str, ...] | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return tuple(reversed(parts))
    return None


def _plain_literal(node: ast.AST) -> str | None:
    """Literal text of a constant-only string expression, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                return None
        return "".join(parts)
    return None


def _git_operation(tokens: Sequence[str | None]) -> str | None:
    """First git subcommand, "" when it is not resolvable, None when absent."""
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token is None:
            return ""
        if token in GIT_VALUE_OPTIONS:
            index += 2
        elif token.startswith("-"):
            index += 1
        else:
            return token
    return None


def _gh_words(tokens: Sequence[str | None]) -> list[str | None]:
    """Command-group words of a gh invocation, with global options removed.

    gh accepts its global options before or after the command group, so the
    position of an option cannot decide whether the next token is its value.
    Known value options consume their value, known flags and --opt=value consume
    one token. An unknown option consumes only itself, so a token that may be
    its value stays a candidate word and no option can push the pr merge pair
    out of view. None marks a dynamic token and breaks the pair.
    """
    words: list[str | None] = []
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token is None:
            words.append(None)
            index += 1
        elif token in GH_VALUE_OPTIONS:
            index += 2
        elif token in GH_FLAG_OPTIONS or (token.startswith("--") and "=" in token):
            index += 1
        elif token.startswith("-"):
            index += 1
        else:
            words.append(token)
            index += 1
    return words


def _gh_merge(words: Sequence[str | None]) -> bool:
    """True when the word sequence carries the pr merge command pair."""
    return any(
        words[index] == "pr" and words[index + 1] == "merge"
        for index in range(len(words) - 1)
    )


def _gh_problems(tokens: Sequence[str | None]) -> list[tuple[str, str]]:
    """Findings for a statically visible gh pr merge; dynamic parts are opaque."""
    if tokens[:1] != ["gh"]:
        return []
    if _gh_merge(_gh_words(tokens)):
        return [("merge-command", "gh pr merge is a human-only operation")]
    return []


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    """Child to parent map, used to check where a reference sits."""
    return {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }


def _in_annotation(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """True when the node is part of a type annotation, which never executes."""
    child = node
    parent = parents.get(child)
    while parent is not None:
        if isinstance(parent, ast.AnnAssign) and parent.annotation is child:
            return True
        if isinstance(parent, ast.arg) and parent.annotation is child:
            return True
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            parent.returns is child
        ):
            return True
        child, parent = parent, parents.get(parent)
    return False


def _os_process_member(name: str) -> bool:
    """True for the os members that start or replace a process."""
    return name in PROCESS_CREATION_OS_MEMBERS or name.startswith(
        PROCESS_CREATION_OS_PREFIXES
    )


def _runtime_forbidden(chain: tuple[str, ...] | None) -> bool:
    if not chain:
        return False
    head = chain[0]
    if head in FORBIDDEN_MODULES:
        return True
    if head == "asyncio":
        return len(chain) > 1 and (
            "subprocess" in chain
            or chain[1] in {"create_subprocess_exec", "create_subprocess_shell"}
        )
    if head == "os" and len(chain) > 1:
        return _os_process_member(chain[1])
    return False


def _module_constants(tree: ast.AST) -> dict[str, ast.AST]:
    """Module-level name assignments, used to resolve declared constants."""
    constants: dict[str, ast.AST] = {}
    for node in getattr(tree, "body", []):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.value is not None:
                constants[node.target.id] = node.value
    return constants


def _constant_strings(node: ast.AST | None) -> tuple[str, ...] | None:
    """Values of an all-string tuple/frozenset constant, else None."""
    if node is None:
        return None
    if isinstance(node, ast.Tuple):
        values: list[str] = []
        for element in node.elts:
            if not (
                isinstance(element, ast.Constant) and isinstance(element.value, str)
            ):
                return None
            values.append(element.value)
        return tuple(values)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"frozenset", "tuple"}
        and len(node.args) == 1
        and not node.keywords
    ):
        return _constant_strings(node.args[0])
    return None


def _declared_constant(name: str) -> bool:
    """An all-uppercase name is the only spelling a boundary constant may use."""
    return name.isupper() and any(character.isalpha() for character in name)



def _scope_of(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.AST | None:
    """The nearest enclosing function or lambda of a call site, else the module."""
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return current
        current = parents.get(current)
    return None


def _scope_assignments(
    scope: ast.AST, tree: ast.AST
) -> dict[str, list[ast.AST | None]]:
    """Plain name bindings of one scope; None marks an untrusted binding.

    Only assignments written directly in the scope body are collected, and a
    nested function, class or lambda is a separate scope. Any other binding
    form (parameter, for/with/except target, import, augmented assignment,
    walrus) records None, so a name bound that way can never resolve to a
    literal argv. Several literal assignments are kept in order: a match or
    if/else dispatch may bind the same local in more than one branch, and every
    branch has to be statically decidable.
    """
    bindings: dict[str, list[ast.AST | None]] = {}

    def note(target: ast.AST, value: ast.AST | None) -> None:
        if isinstance(target, ast.Name):
            bindings.setdefault(target.id, []).append(value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for item in target.elts:
                note(item, None)

    def note_arguments(arguments: ast.arguments) -> None:
        for argument in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]:
            bindings.setdefault(argument.arg, []).append(None)
        if arguments.vararg is not None:
            bindings.setdefault(arguments.vararg.arg, []).append(None)
        if arguments.kwarg is not None:
            bindings.setdefault(arguments.kwarg.arg, []).append(None)

    def visit(statements: list[ast.stmt]) -> None:
        for node in statements:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                bindings.setdefault(node.name, []).append(None)
                note_arguments(node.args)
                continue
            if isinstance(node, ast.ClassDef):
                bindings.setdefault(node.name, []).append(None)
                continue
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    note(target, node.value)
            elif isinstance(node, ast.AnnAssign):
                note(node.target, node.value)
            elif isinstance(node, ast.AugAssign):
                note(node.target, None)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                note(node.target, None)
                visit(node.body)
                visit(node.orelse)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        note(item.optional_vars, None)
                visit(node.body)
            elif isinstance(node, (ast.Try, ast.TryStar)):
                visit(node.body)
                for handler in node.handlers:
                    if handler.name:
                        bindings.setdefault(handler.name, []).append(None)
                    visit(handler.body)
                visit(node.orelse)
                visit(node.finalbody)
            elif isinstance(node, (ast.If, ast.While)):
                visit(node.body)
                visit(node.orelse)
            elif isinstance(node, ast.Match):
                for case in node.cases:
                    visit(case.body)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    name = alias.asname or alias.name.split(".")[0]
                    bindings.setdefault(name, []).append(None)
            for inner in ast.walk(node):
                if isinstance(inner, ast.NamedExpr) and isinstance(inner.target, ast.Name):
                    bindings.setdefault(inner.target.id, []).append(None)

    if isinstance(scope, ast.Lambda):
        return bindings
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
        note_arguments(scope.args)
        visit(scope.body)
    else:
        visit(list(getattr(tree, "body", [])))
    return bindings


def _boundary_static_literal(
    element: ast.AST,
    constants: dict[str, ast.AST],
    scope: ast.AST | None,
    tree: ast.AST,
) -> str | None:
    """The statically decidable string value of one argv element, else None."""
    if isinstance(element, ast.Constant) and isinstance(element.value, str):
        return element.value
    if isinstance(element, ast.JoinedStr):
        return _plain_literal(element)
    if isinstance(element, ast.Name):
        # A binding in the enclosing scope shadows any module constant of the
        # same name, so the scope is consulted first; a non-literal binding
        # makes the name untrusted instead of falling back to the module value.
        if scope is not None and not isinstance(scope, ast.Lambda):
            bindings = _scope_assignments(scope, tree).get(element.id)
            if bindings:
                if len(bindings) != 1:
                    return None
                binding = bindings[0]
                if isinstance(binding, ast.JoinedStr):
                    return _plain_literal(binding)
                if isinstance(binding, ast.Constant) and isinstance(binding.value, str):
                    return binding.value
                return None
        constant = constants.get(element.id)
        if isinstance(constant, ast.Constant) and isinstance(constant.value, str):
            return constant.value
        return None
    return None


def _boundary_static_sequence(
    value: ast.AST,
    constants: dict[str, ast.AST],
    scope: ast.AST | None,
    tree: ast.AST,
) -> tuple[str, ...] | None:
    """The statically decidable string tokens of a star expansion, else None.

    Only an all-uppercase constant spelling may expand into argv; a lowercase
    module or local tuple is the data-driven shape the boundary refuses.
    """
    if isinstance(value, ast.Name):
        if not _declared_constant(value.id):
            return None
        # As with a single element, a binding in the enclosing scope shadows
        # the module constant; the shadowing value alone decides the expansion.
        if scope is not None and not isinstance(scope, ast.Lambda):
            bindings = _scope_assignments(scope, tree).get(value.id)
            if bindings:
                if len(bindings) != 1:
                    return None
                binding = bindings[0]
                if isinstance(binding, ast.Tuple):
                    values: list[str] = []
                    for item in binding.elts:
                        if not (
                            isinstance(item, ast.Constant)
                            and isinstance(item.value, str)
                        ):
                            return None
                        values.append(item.value)
                    return tuple(values)
                return None
        expanded = _constant_strings(constants.get(value.id))
        if expanded is not None:
            return expanded
        return None
    if isinstance(value, ast.Tuple):
        values = []
        for item in value.elts:
            literal = _boundary_static_literal(item, constants, scope, tree)
            if literal is None:
                return None
            values.append(literal)
        return tuple(values)
    return None


def _boundary_git_problems(
    tokens: list[str | None], kinds: list[str]
) -> list[tuple[str, str]]:
    """The git subcommand must be statically decidable; operands may be dynamic."""
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token is None:
            if kinds[index] == "star":
                return [
                    (
                        "runtime-argv-star",
                        "* expansion must name an all-string uppercase constant",
                    )
                ]
            return [
                ("runtime-argv-element", "the git subcommand is not statically decidable")
            ]
        if token in GIT_VALUE_OPTIONS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        if token == "push":
            return [("git-push", "git push is a human-only operation")]
        return []
    return []


def _boundary_gh_problems(tokens: list[str | None]) -> list[tuple[str, str]]:
    """The gh command group must be statically decidable; operands may be dynamic."""
    words = _gh_words(tokens)
    if not words:
        return []
    if _gh_merge(words):
        return [("merge-command", "gh pr merge is a human-only operation")]
    if any(word is None for word in words[:2]):
        return [
            ("runtime-argv-element", "the gh subcommand is not statically decidable")
        ]
    return []


def _boundary_token_problems(
    tokens: list[str | None], kinds: list[str]
) -> list[tuple[str, str]]:
    """Position rules for one statically resolved boundary argv."""
    if not tokens:
        return [("empty-argv", "executor argv is empty")]
    program = tokens[0]
    if program is None:
        if kinds[0] == "star":
            return [
                (
                    "runtime-argv-star",
                    "* expansion must name an all-string uppercase constant",
                )
            ]
        return [
            ("runtime-argv-program", "the process program is not statically decidable")
        ]
    if program == "git":
        return _boundary_git_problems(tokens, kinds)
    if program == "gh":
        return _boundary_gh_problems(tokens)
    return []


def _boundary_argv_expression_problems(
    expression: ast.AST,
    constants: dict[str, ast.AST],
    scope: ast.AST | None,
    tree: ast.AST,
) -> list[tuple[str, str]]:
    """Findings for one literal list/tuple argument of a boundary executor."""
    tokens: list[str | None] = []
    kinds: list[str] = []
    for element in getattr(expression, "elts", []):
        if isinstance(element, ast.Starred):
            expanded = _boundary_static_sequence(
                element.value, constants, scope, tree
            )
            if expanded is None:
                tokens.append(None)
                kinds.append("star")
            else:
                tokens.extend(expanded)
                kinds.extend(["static"] * len(expanded))
            continue
        literal = _boundary_static_literal(element, constants, scope, tree)
        if literal is None:
            tokens.append(None)
            kinds.append("element")
        else:
            tokens.append(literal)
            kinds.append("static")
    return _boundary_token_problems(tokens, kinds)


def _boundary_argv_problems(
    call: ast.Call,
    constants: dict[str, ast.AST],
    scope: ast.AST | None,
    tree: ast.AST,
) -> list[tuple[str, str]]:
    """Arguments of one boundary executor: only statically decidable argv is accepted.

    The program and any protected git/gh operation must be visible at the call
    site; dynamically built operands are allowed only after them. A name is
    trusted only when this scope assigns it a literal list/tuple and no other,
    non-literal binding form reaches it; parameters, imports and cross-scope
    names are never trusted.
    """
    problems = _kwargs_problems(call)
    argv = _argv_node(call)
    if argv is None:
        return problems + [("missing-argv", "executor call has no argv")]
    if isinstance(argv, ast.Name):
        if scope is None:
            expanded = (
                _constant_strings(constants.get(argv.id))
                if _declared_constant(argv.id)
                else None
            )
            if expanded is None:
                return problems + [
                    (
                        "runtime-argv",
                        f"argv {argv.id!r} is not a declared constant",
                    )
                ]
            return problems + _boundary_token_problems(
                list(expanded), ["static"] * len(expanded)
            )
        bindings = _scope_assignments(scope, tree).get(argv.id)
        expressions: list[ast.AST] = []
        if bindings:
            for binding in bindings:
                if binding is None or not isinstance(binding, (ast.List, ast.Tuple)):
                    expressions = []
                    break
                expressions.append(binding)
        if not expressions:
            return problems + [
                (
                    "runtime-argv",
                    f"argv {argv.id!r} is not a local assigned from a literal list/tuple",
                )
            ]
        for expression in expressions:
            problems.extend(
                _boundary_argv_expression_problems(expression, constants, scope, tree)
            )
        return problems
    if not isinstance(argv, (ast.List, ast.Tuple)):
        return problems + [
            ("runtime-argv", "argv is not a literal list/tuple or a verified local")
        ]
    problems.extend(_boundary_argv_expression_problems(argv, constants, scope, tree))
    return problems


def _scan_boundary_references(
    relative: str, tree: ast.AST, violations: list[dict[str, object]]
) -> None:
    """Rule B2 at the runtime boundary: subprocess may only be called directly.

    PIPE/DEVNULL-style constants and the exception classes stay usable as
    ordinary expressions in any executable position; an executor may only be
    the callee of a direct call. Every other reference exports or rebinds the
    handle for a later call and is a finding.
    """
    parents = _parents(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "subprocess":
            parent = parents.get(node)
            if isinstance(parent, ast.Attribute) and parent.value is node:
                continue
            if _in_annotation(node, parents):
                continue
            _v(violations, relative, node.lineno, "process-handle-export",
               "the subprocess module is referenced instead of called directly")
        elif isinstance(node, ast.Attribute):
            chain = _chain(node)
            if not chain or chain[0] != "subprocess":
                continue
            parent = parents.get(node)
            if isinstance(parent, ast.Attribute) and parent.value is node:
                continue
            if isinstance(parent, ast.Call) and parent.func is node:
                continue
            if _in_annotation(node, parents):
                continue
            if len(chain) == 2 and chain[1] in BOUNDARY_SUBPROCESS_CONSTANTS:
                continue
            _v(violations, relative, node.lineno, "process-handle-export",
               f"{'.'.join(chain)} is referenced instead of called directly")


def _scan_runtime(
    relative: str,
    tree: ast.AST,
    violations: list[dict[str, object]],
    boundary_modules: frozenset[str],
) -> None:
    boundary = relative in boundary_modules
    if boundary:
        _scan_boundary_references(relative, tree, violations)
    constants = _module_constants(tree) if boundary else {}
    parents = _parents(tree) if boundary else {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if boundary and alias.name == "subprocess" and alias.asname is None:
                    continue
                parts = alias.name.split(".")
                if parts[0] in FORBIDDEN_MODULES or (
                    parts[0] == "asyncio" and "subprocess" in parts[1:]
                ):
                    _v(violations, relative, node.lineno, "runtime-process-import",
                       f"runtime code may not import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            parts = module.split(".") if module else []
            imported = {alias.name for alias in node.names}
            bad = bool(parts) and parts[0] in FORBIDDEN_MODULES
            bad = bad or (parts[:1] == ["asyncio"] and "subprocess" in parts[1:])
            bad = bad or (
                module == "asyncio"
                and bool(
                    imported & {"subprocess", "create_subprocess_exec",
                             "create_subprocess_shell"}
                )
            )
            bad = bad or (
                module == "os" and any(_os_process_member(name) for name in imported)
            )
            if bad:
                _v(violations, relative, node.lineno, "runtime-process-import",
                   f"runtime code may not import from {module}")
        elif isinstance(node, ast.Call):
            chain = _chain(node.func)
            if boundary and chain is not None and chain[0] == "subprocess":
                if len(chain) == 2 and chain[1] in BOUNDARY_SUBPROCESS_MEMBERS:
                    if chain[1] in BOUNDARY_EXECUTORS:
                        for rule, reason in _boundary_argv_problems(
                            node,
                            constants,
                            _scope_of(node, parents) if boundary else None,
                            tree,
                        ):
                            _v(violations, relative, node.lineno, rule, reason)
                    continue
                _v(
                    violations,
                    relative,
                    node.lineno,
                    "runtime-process-call",
                    f"runtime boundary may not call {'.'.join(chain)}",
                )
                continue
            if not _runtime_forbidden(chain):
                continue
            expanded = any(keyword.arg is None for keyword in node.keywords)
            suffix = " with **kwargs expansion" if expanded else ""
            _v(violations, relative, node.lineno, "runtime-process-call",
               f"runtime code may not call {'.'.join(chain or ())}{suffix}")


def _git_push_reason(tokens: Sequence[str]) -> str | None:
    """Every git push is human or PR flow work, whatever its refspec."""
    if not tokens or tokens[0] != "git":
        return None
    if _git_operation(tokens) == "push":
        return "git push must go through the human or PR flow, never audit tooling"
    return None


def _operation_reason(tokens: Sequence[str]) -> str | None:
    """git push and gh pr merge belong to the human or PR flow, never to tooling."""
    head = tokens[0] if tokens else None
    if head == "git" and _git_operation(tokens) == "push":
        return "git push must go through the human or PR flow, never audit tooling"
    if head == "gh" and _gh_merge(_gh_words(tokens)):
        return "gh pr merge is a human-only operation"
    return None


def _literal_program_problems(tokens: Sequence[str | None]) -> list[tuple[str, str]]:
    """Deployment semantics still visible in a literal executor argv."""
    program = tokens[0]
    # kubectl/helm literals are already caught by the per-string semantic scan;
    # docker push and terraform apply need their neighbouring token.
    if program == "docker" and "push" in tokens[1:4]:
        return [("dangerous-command", "docker push is a deployment command")]
    if program == "terraform" and "apply" in tokens[1:3]:
        return [("dangerous-command", "terraform apply changes infrastructure")]
    return []


def _dangerous_name(name: str) -> str | None:
    lowered = name.lower()
    if lowered in DANGEROUS_CALLS or lowered in DEPLOY_TOOLS:
        return f"call or attribute {name!r} performs a merge, deployment, credential or funds operation"
    if lowered.startswith(("kubectl_", "helm_")):
        return f"call or attribute {name!r} performs a deployment operation"
    return None


def _command_tokens(text: str) -> list[str]:
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return text.split()


def _command_reason(text: str) -> str | None:
    tokens = _command_tokens(text)
    for index, token in enumerate(tokens):
        program = token.rsplit("/", 1)[-1]
        reason = _operation_reason(tokens[index:])
        if reason:
            return reason
        if program in DEPLOY_TOOLS:
            return f"{program} is a deployment command"
        elif program == "docker" and "push" in tokens[index + 1 : index + 4]:
            return "docker push is a deployment command"
        elif program == "terraform" and "apply" in tokens[index + 1 : index + 3]:
            return "terraform apply changes infrastructure"
    return None


def _identifier_hit(name: str) -> bool:
    return bool(SENSITIVE_IDENTIFIER.search(name))


def _scan_semantics(
    relative: str, tree: ast.AST, violations: list[dict[str, object]]
) -> None:
    seen: set[tuple[int, str, str]] = set()

    def emit(line: int, rule: str, reason: str) -> None:
        key = (line, rule, reason)
        if key not in seen:
            seen.add(key)
            _v(violations, relative, line, rule, reason)

    for node in ast.walk(tree):
        name: str | None = None
        if isinstance(node, ast.Call):
            chain = _chain(node.func)
            if chain:
                reason = _dangerous_name(chain[-1])
                if reason:
                    emit(node.lineno, "dangerous-operation", reason)
        if isinstance(node, ast.Attribute):
            reason = _dangerous_name(node.attr)
            if reason:
                emit(node.lineno, "dangerous-operation", reason)
            name = node.attr
        elif isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, ast.arg):
            name = node.arg
        elif isinstance(node, ast.keyword):
            name = node.arg
        if name and _identifier_hit(name):
            emit(node.lineno, "sensitive-identifier",
                 f"identifier {name!r} names a credential or funds secret")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if _identifier_hit(text):
                emit(node.lineno, "sensitive-identifier",
                     "string literal names a credential or funds secret")
            for pattern in SECRET_LITERALS:
                if pattern.search(text):
                    emit(node.lineno, "secret-literal",
                         f"string literal matches {pattern.pattern!r}")
                    break
            reason = _command_reason(text)
            if reason:
                emit(node.lineno, "dangerous-command", reason)


def _scan_audit_imports(
    relative: str, tree: ast.AST, violations: list[dict[str, object]]
) -> None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in AUDIT_INTEROP_MODULES:
                    continue
                if alias.asname is not None:
                    _v(violations, relative, node.lineno, "audit-import-alias",
                       f"import {alias.name} as {alias.asname} hides the audited module")
                elif alias.name != root:
                    _v(violations, relative, node.lineno, "audit-member-import",
                       f"import {alias.name} binds a member path")
                elif root not in AUDIT_PLAIN_MODULES:
                    _v(violations, relative, node.lineno, "audit-forbidden-import",
                       f"audit code may not import {root}")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in AUDIT_INTEROP_MODULES:
                _v(violations, relative, node.lineno, "audit-member-import",
                   f"from {node.module} import ... binds members directly")


def _static_argv_shape(node: ast.AST) -> bool:
    """True when the argv container is visible without evaluating a call.

    A name, a sequence literal or a list()/tuple()/sorted() wrapper around one
    keeps the argv inspectable at the call site; any other expression (a call
    that builds the argv, a subscript, an attribute) hides it.
    """
    if isinstance(node, (ast.Name, ast.List, ast.Tuple)):
        return True
    if isinstance(node, ast.Call) and len(node.args) == 1 and not node.keywords:
        chain = _chain(node.func)
        if chain in {("list",), ("tuple",), ("sorted",)}:
            # The wrapper only copies a container, so it can hide nothing the
            # inner expression does not already hide.
            return _static_argv_shape(node.args[0])
    return False


def _argv_node(call: ast.Call) -> ast.AST | None:
    """The argv expression of an executor call: args= keyword or first argument."""
    for keyword in call.keywords:
        if keyword.arg == "args":
            return keyword.value
    return call.args[0] if call.args else None


def _kwargs_problems(
    call: ast.Call,
) -> list[tuple[str, str]]:
    problems: list[tuple[str, str]] = []
    for keyword in call.keywords:
        if keyword.arg is None:
            problems.append(("kwargs-unpacking", "** expansion hides executor arguments"))
        elif keyword.arg == "executable":
            problems.append(
                ("executable-override", "executable= overrides the audited program")
            )
        elif keyword.arg == "shell" and not (
            isinstance(keyword.value, ast.Constant) and keyword.value.value is False
        ):
            problems.append(("shell-invocation", "shell= is not literal False"))
    return problems


def _audit_problems(
    call: ast.Call, constants: dict[str, ast.AST]
) -> list[tuple[str, str]]:
    """Structural findings for one call in an audit script."""
    chain = _chain(call.func)
    if chain is None:
        return []
    if chain[0] == "os" and len(chain) > 1 and _os_process_member(chain[1]):
        if chain[1] in {"system", "popen"}:
            return [("string-command", ".".join(chain) + " runs a shell string")]
        return [("exec-family", ".".join(chain) + " bypasses the whitelisted program")]
    if chain[0] == "asyncio" and chain[-1] == "create_subprocess_shell":
        return [("shell-invocation", "create_subprocess_shell runs a shell string")]
    asyncio_exec = chain[0] == "asyncio" and chain[-1] == "create_subprocess_exec"
    if chain not in EXECUTORS and not asyncio_exec:
        if chain[0] == "subprocess":
            return [("unsupported-api", ".".join(chain) + " is not an audited executor")]
        return []
    problems = _kwargs_problems(call)
    if any(keyword.arg is None for keyword in call.keywords):
        return problems
    if chain[-1] == "create_subprocess_exec":
        elements = list(call.args)
    else:
        argv = _argv_node(call)
        if argv is None:
            return problems + [("missing-argv", "executor call has no argv")]
        if chain == ("subprocess", "Popen") and isinstance(argv, ast.Call):
            inner = _chain(argv.func)
            if inner and inner[0] == "os" and inner[-1].startswith("exec"):
                return problems + [
                    ("exec-family", "Popen(os.exec*) bypasses the whitelist")
                ]
        if (
            (isinstance(argv, ast.Constant) and isinstance(argv.value, str))
            or isinstance(argv, ast.JoinedStr)
        ):
            return problems + [
                ("string-command", "executor got a command string, not argv")
            ]
        if not isinstance(argv, (ast.List, ast.Tuple)):
            if not _static_argv_shape(argv):
                return problems + [
                    (
                        "argv-not-static",
                        "executor argv is not a statically visible sequence",
                    )
                ]
            # A name or list()/tuple() wrapper keeps the argv visible at the
            # call site; its elements may still be data.
            return problems
        elements = list(argv.elts)
    if not elements:
        return problems + [("empty-argv", "executor argv is empty")]
    tokens: list[str | None] = []
    for element in elements:
        if isinstance(element, ast.Starred):
            value = element.value
            sequence = None
            if isinstance(value, ast.Name):
                sequence = _constant_strings(constants.get(value.id))
            if sequence is None:
                # An unresolvable expansion is opaque, not a finding.
                tokens.append(None)
            else:
                tokens.extend(sequence)
            continue
        tokens.append(_plain_literal(element))
    if not tokens:
        return problems + [("empty-argv", "executor argv is empty")]
    if isinstance(elements[0], ast.Starred):
        value = elements[0].value
        # A module-level name is a declared container even when its strings do
        # not resolve; a parameter or call result is genuinely unknown here.
        declared = isinstance(value, ast.Name) and value.id in constants
        if not declared:
            problems.append(
                (
                    "argv-program-unresolved",
                    "the first argv element is an expansion that may hide the program",
                )
            )
    program = tokens[0]
    if program is None:
        # Runtime-resolved program names are allowed; only visible literals are
        # inspected for protected operations.
        return problems
    if "/" in program or chr(92) in program:
        problems.append(("program-path", f"program must be a bare name, got {program!r}"))
    elif program in WRAPPERS:
        problems.append(("wrapper-program", f"{program!r} is an execution wrapper"))
    elif program not in AUDITED:
        problems.append(("unaudited-program", f"{program!r} is not an audited program"))
    elif (
        program in INTERPRETERS
        and len(tokens) > 1
        and tokens[1] == "-c"
    ):
        problems.append(("interpreter-c", f"{program} -c runs an inline program"))
    problems.extend(_literal_program_problems(tokens))
    if program == "git":
        if _git_operation(tokens) == "push":
            problems.append(
                (
                    "git-push",
                    "git push must go through the human or PR flow, never audit tooling",
                )
            )
    elif program == "gh":
        problems.extend(_gh_problems(tokens))
    return problems



def _process_reference_rule(chain: tuple[str, ...] | None) -> str | None:
    """Rule for an indirect reference to a process API, else None.

    A direct call is validated by _audit_problems. Every other reference -
    assignment, argument, container element, return value, getattr alias -
    hides which call will eventually run, so the unapproved API is a finding on
    its own. subprocess argv-mode members stay ordinary values, and exception
    classes stay usable in annotations and except clauses.
    """
    if not chain:
        return None
    if chain in EXECUTORS:
        return "executor-reference"
    if chain[0] == "subprocess":
        if len(chain) == 2 and chain[1] in BOUNDARY_SUBPROCESS_CONSTANTS:
            return None
        return "process-api-reference"
    if _runtime_forbidden(chain):
        return "process-api-reference"
    return None


def _loads_compiled_source(relative: str, chain: tuple, node: ast.Call) -> bool:
    """A pinned-source loader may exec bytes it just compiled, never a string."""
    if chain != ("exec",) or relative not in VERIFIED_SOURCE_LOADERS:
        return False
    if not node.args:
        return False
    first = node.args[0]
    return isinstance(first, ast.Call) and _chain(first.func) == ("compile",)


def _scan_audit_references(
    relative: str, tree: ast.AST, violations: list[dict[str, object]]
) -> None:
    """Process APIs may only be the callee of a direct, approved call."""
    parents = _parents(tree)
    dynamic = {
        ("__import__",),
        ("eval",),
        ("exec",),
        ("builtins", "__import__"),
        ("builtins", "eval"),
        ("builtins", "exec"),
        ("importlib", "import_module"),
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            chain = _chain(node)
            rule = _process_reference_rule(chain)
            if rule is None or chain is None:
                continue
            parent = parents.get(node)
            if isinstance(parent, ast.Attribute) and parent.value is node:
                continue
            if isinstance(parent, ast.Call) and parent.func is node:
                continue
            if _in_annotation(node, parents):
                continue
            _v(
                violations,
                relative,
                node.lineno,
                rule,
                ".".join(chain) + " is referenced instead of called directly",
            )
        elif isinstance(node, ast.Name):
            if node.id not in AUDIT_PLAIN_MODULES:
                continue
            parent = parents.get(node)
            if isinstance(parent, ast.Attribute) and parent.value is node:
                continue
            if _in_annotation(node, parents):
                continue
            _v(
                violations,
                relative,
                node.lineno,
                "module-reference",
                f"module {node.id!r} is used indirectly",
            )
        elif isinstance(node, ast.Call):
            chain = _chain(node.func)
            if chain in dynamic and _loads_compiled_source(relative, chain, node):
                continue
            if chain in dynamic:
                _v(
                    violations,
                    relative,
                    node.lineno,
                    "dynamic-import",
                    ".".join(chain) + " loads a module dynamically",
                )

MODULE_ALIAS_DEPTH = 4


def _module_aliases(tree: ast.AST) -> dict[str, tuple[str, ...]]:
    """Local names bound exactly once to a module or to sys.modules."""
    aliases: dict[str, tuple[str, ...]] = {}
    bound: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.append(node.id)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        chain = _chain(node.value)
        if not chain:
            continue
        if chain != ("sys", "modules") and (len(chain) != 1 or chain[0] not in MODULE_DICT_ROOTS):
            continue
        if bound.count(target.id) != 1:
            continue
        aliases[target.id] = chain
    return aliases


def _expand_alias(
    chain: tuple[str, ...], aliases: dict[str, tuple[str, ...]]
) -> tuple[str, ...]:
    """Resolve names that stand for a module before the rules read the chain."""
    resolved = tuple(chain)
    for _ in range(MODULE_ALIAS_DEPTH):
        if not resolved or resolved[0] not in aliases:
            break
        resolved = aliases[resolved[0]] + resolved[1:]
    return resolved


def _scan_audit_reflection(
    relative: str, tree: ast.AST, violations: list[dict[str, object]]
) -> None:
    """Reach a protected module member without naming it at the call site.

    sys.modules, a module __dict__ or getattr(sys, ...) hand back a live member
    of a module the static rules can no longer see; the toolchain needs none of
    them except the plugin loader, which uses a computed key and stays allowed.
    """
    parents = _parents(tree)
    aliases = _module_aliases(tree)
    for node in ast.walk(tree):
        if _in_annotation(node, parents):
            continue
        if isinstance(node, ast.Subscript):
            base = _expand_alias(_chain(node.value) or (), aliases)
            if not base or len(base) < 2:
                continue
            if base[0] not in MODULE_DICT_ROOTS or base[1] not in MODULE_DICT_MEMBERS:
                continue
            literal = _plain_literal(node.slice)
            if literal is None:
                continue
            if literal.split(".")[0] not in MODULE_DICT_ROOTS:
                continue
            _v(
                violations,
                relative,
                node.lineno,
                "module-dict-access",
                f"{'.'.join(base)}[{literal!r}] reaches a protected module without naming it",
            )
        elif isinstance(node, ast.Attribute):
            chain = _expand_alias(_chain(node) or (), aliases)
            if not chain or chain[-1] != "__dict__":
                continue
            if chain[0] not in MODULE_DICT_ROOTS:
                continue
            _v(
                violations,
                relative,
                node.lineno,
                "module-dict-access",
                f"{'.'.join(chain)} exposes a protected module's member dictionary",
            )
        elif isinstance(node, ast.Call):
            chain = _chain(node.func)
            if not chain:
                continue
            if chain in {("getattr",), ("builtins", "getattr")} and len(node.args) >= 2:
                target = _expand_alias(_chain(node.args[0]) or (), aliases)
                attribute = _plain_literal(node.args[1])
                reaches_dict = target and len(target) == 1 and attribute in MODULE_DICT_MEMBERS
                if target and (target[0] in REFLECTION_ROOTS or reaches_dict):
                    _v(
                        violations,
                        relative,
                        node.lineno,
                        "reflection-bypass",
                        "getattr("
                        + ".".join(target)
                        + ", ...) resolves a hidden member dynamically",
                    )
                continue
            if chain[-1] == "__getitem__" and len(chain) >= 3 and node.args:
                owner = _expand_alias(chain[:-1], aliases)
                literal = _plain_literal(node.args[0])
                if (
                    len(owner) >= 2
                    and owner[0] in MODULE_DICT_ROOTS
                    and owner[1] in MODULE_DICT_MEMBERS
                    and literal is not None
                    and literal.split(".")[0] in MODULE_DICT_ROOTS
                ):
                    _v(
                        violations,
                        relative,
                        node.lineno,
                        "reflection-bypass",
                        f"{'.'.join(owner)}.__getitem__({literal!r}) reaches a protected module without naming it",
                    )
                continue
            if chain[-1] in {"get", "pop", "setdefault"} and node.args:
                base = _chain(node.func.value)
                literal = _plain_literal(node.args[0])
                if (
                    base
                    and len(base) >= 2
                    and base[0] in MODULE_DICT_ROOTS
                    and base[1] in MODULE_DICT_MEMBERS
                    and literal is not None
                    and literal.split(".")[0] in MODULE_DICT_ROOTS
                ):
                    _v(
                        violations,
                        relative,
                        node.lineno,
                        "module-dict-access",
                        f"{'.'.join(base)}.{chain[-1]}({literal!r}) reaches a protected module without naming it",
                    )


def _scan_audit_sequences(
    relative: str, tree: ast.AST, violations: list[dict[str, object]]
) -> None:
    """Literal command arrays that are not executor argv still carry semantics."""
    argv_nodes: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        chain = _chain(node.func)
        if chain in EXECUTORS:
            argv = _argv_node(node)
            if argv is not None:
                argv_nodes.add(id(argv))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.List, ast.Tuple)) or id(node) in argv_nodes:
            continue
        if not node.elts:
            continue
        literals = [_plain_literal(element) for element in node.elts]
        if any(item is None for item in literals):
            continue
        text = " ".join(item for item in literals if item is not None)
        reason = _command_reason(text)
        if reason:
            _v(violations, relative, node.lineno, "dangerous-command", reason)


def _scan_audit(
    relative: str,
    tree: ast.AST,
    violations: list[dict[str, object]],
) -> None:
    """Rules B and B2 for one audit script."""
    _scan_audit_imports(relative, tree, violations)
    _scan_audit_references(relative, tree, violations)
    _scan_audit_reflection(relative, tree, violations)
    constants = _module_constants(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for rule, reason in _audit_problems(node, constants):
            _v(violations, relative, node.lineno, rule, reason)
    _scan_audit_sequences(relative, tree, violations)


def _manifest_commands(path: Path) -> list[list[str]] | None:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise BoundaryInputError(f"cannot parse manifest {path}: {error}") from error
    if not isinstance(document, dict) or "checks" not in document:
        return None
    checks = document.get("checks")
    if not isinstance(checks, list):
        raise BoundaryInputError(f"{path}: checks must be a list")
    commands: list[list[str]] = []
    for check in checks:
        command = check.get("command") if isinstance(check, dict) else None
        if not isinstance(command, list) or not all(isinstance(item, str) for item in command):
            raise BoundaryInputError(f"{path}: every command must be an argv array")
        commands.append(list(command))
    return commands


def _scan_manifests(root: Path, violations: list[dict[str, object]]) -> None:
    base = root / VERIFICATION_ROOT
    if not base.is_dir():
        return
    for path in sorted(base.rglob("*.json")):
        relative = path.relative_to(root).as_posix()
        try:
            commands = _manifest_commands(path)
        except BoundaryInputError as error:
            _v(violations, relative, 1, "invalid-manifest", str(error))
            continue
        if commands is None:
            continue
        for command in commands:
            for element in command:
                bad = sorted(set(element) & METACHARACTERS)
                if bad:
                    _v(violations, relative, 1, "manifest-metacharacter",
                       f"command element contains {''.join(bad)!r}: {element}")
            try:
                tokens = [token for element in command
                          for token in shlex.split(element, comments=False, posix=True)]
            except ValueError as error:
                _v(violations, relative, 1, "manifest-unparsable",
                   f"command is not shlex-parsable: {error}")
                continue
            if not tokens:
                _v(violations, relative, 1, "manifest-unparsable", "command is empty")
                continue
            first = tokens[0]
            if first in WRAPPERS:
                _v(violations, relative, 1, "manifest-wrapper",
                   f"{first!r} is an execution wrapper")
                continue
            if first in INTERPRETERS and len(tokens) > 1 and tokens[1] == "-c":
                _v(violations, relative, 1, "manifest-interpreter-c",
                   f"{first} -c runs an inline program")
                continue
            if first not in AUDITED:
                _v(violations, relative, 1, "manifest-unaudited-program",
                   f"{first!r} is not whitelisted")
                continue
            reason = _operation_reason(tokens)
            if reason:
                _v(violations, relative, 1, "manifest-protected-operation", reason)


def discover(root: Path, source_root: str) -> list[Path]:
    """Return python files under the declared runtime and the audit roots."""
    runtime = root / source_root
    if not runtime.is_dir():
        raise BoundaryInputError(f"scan root is missing: {source_root}")
    directories = sorted(root.glob(AUDIT_GLOB))
    if not directories:
        raise BoundaryInputError(f"scan root is missing: {AUDIT_GLOB}")
    files: list[Path] = []
    for base in [runtime, *directories]:
        for path in sorted(base.rglob("*.py")):
            if path.is_file() and path.resolve() != SELF_PATH:
                files.append(path)
    return files


def scan(root: Path) -> dict[str, object]:
    """Scan the repository and return a deterministic report."""
    source_root, package = _load_declaration(root)
    boundary_modules = _boundary_modules(source_root, package)
    files = discover(root, source_root)
    violations: list[dict[str, object]] = []
    for path in files:
        relative = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            _v(violations, relative, 1, "unparsable", f"file is not valid UTF-8: {error}")
            continue
        except OSError as error:
            raise BoundaryInputError(f"cannot read {relative}: {error}") from error
        try:
            tree = ast.parse(text)
        except SyntaxError as error:
            _v(
                violations,
                relative,
                error.lineno or 1,
                "unparsable",
                f"python syntax error: {error.msg}",
            )
            continue
        if relative not in SEMANTIC_EXEMPT:
            _scan_semantics(relative, tree, violations)
        if relative.startswith(f"{source_root}/"):
            _scan_runtime(relative, tree, violations, boundary_modules)
        else:
            _scan_audit(relative, tree, violations)
    _scan_manifests(root, violations)
    violations.sort(
        key=lambda item: (item["path"], item["line"], item["rule"], item["reason"])
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "root": str(root),
        "files_scanned": len(files),
        "status": "violated" if violations else "clean",
        "violations": violations,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fail closed on merge, deployment, credential and funds "
        "semantics, on runtime process execution outside the declared boundary, "
        "and on shell-like manifest commands."
    )
    parser.add_argument("--root", default=".", help="repository root to scan")
    parser.add_argument("--json", action="store_true", help="print a JSON report")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    root = Path(arguments.root)
    if not root.is_dir():
        print(f"error: scan root is not a directory: {root}", file=sys.stderr)
        return 2
    try:
        report = scan(root)
    except BoundaryInputError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if arguments.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"autonomy boundary: {report['status']} "
              f"({report['files_scanned']} python files scanned)")
        for violation in report["violations"]:
            print(f"  {violation['path']}:{violation['line']}: "
                  f"{violation['rule']}: {violation['reason']}")
    return 0 if report["status"] == "clean" else 1


if __name__ == "__main__":
    sys.exit(main())
