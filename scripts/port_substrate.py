#!/usr/bin/env python3
"""Derive a new repository from this substrate (Issue #86 phase A, Issue #120 C1).

The substrate is everything the repository says about *how to work*: the
delivery skill, the verification harness, the review contracts, the declaration
format. It is not the project: L2 policy content stays a human decision.

This tool copies the portable set, rewrites the two project identifiers, then
runs the L2 bootstrap that has no other entry point:

    clear six slots -> candidate digest -> bundle -> lock

`--confirmed-by` is required and has no default. A derivation tool that could
name a confirmer by itself would be the self-signing channel the policy lock
exists to prevent.

Two derivation sources exist:

* `--substrate <git-ref>` (pinned, the recommended form): the portable set is
  exported from that ref with `git archive`, so the working tree is never read,
  and the derived `.agents/substrate.json` records the `substrate_version`
  found at the ref plus the commit the ref resolves to. A ref that does not
  exist, has no declaration, or declares no version is refused.
* no `--substrate` (working tree): the historical copy of the current checkout.
  It still works but prints a warning, and the derived declaration records no
  substrate version because a working tree has none to record.

Whatever the source, the derived tree is scanned for the source project's
identifiers before the tool reports success; a leak (for example through a file
that is not UTF-8 and therefore copied verbatim) removes the derived tree and
fails. The L2 helpers are loaded from the checker module and the generated
repository is self-checked in-process; subprocess is used only for local git
calls with argv arrays (rev-parse, cat-file, show, archive), never a shell.
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Iterable, Sequence

SOURCE_ROOT_MARKER = "src"
L2_CHECKER = Path(".agents/skills/deliver-change/scripts/check_l2_policy.py")
CHECK_REPO = Path(".agents/skills/deliver-change/scripts/check_repo.py")
DECLARATION = Path(".agents/substrate.json")
MANIFEST = Path(".agents/substrate.manifest.json")
POLICY_DIR = Path(".agents/policy")
BUNDLE = POLICY_DIR / "l2-policy.bundle.json"
LOCK = POLICY_DIR / "l2-policy.lock.json"

PORTABLE_TREES = (".agents", ".github", ".codex", ".claude/skills", "doc")
# doc/archive is a historical snapshot of another project, not substrate.
SKIP_PREFIXES = ("doc/archive",)
PORTABLE_FILES = (
    "CLAUDE.md",
    "tests/__init__.py",
    "tests/policy_support.py",
)
SKIP_PARTS = frozenset({"__pycache__", ".ruff_cache", ".pytest_cache"})
SKIP_NAMES = frozenset({".DS_Store"})
# Identifiers of the source project. _rewrite replaces them in text files and
# _assert_no_source_terms refuses a derived tree in which any of them survives.
SOURCE_TERMS = ("groundwork", "Groundwork", "groundwork.local")
VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
GIT_TIMEOUT_SECONDS = 120
WORKING_TREE_WARNING = (
    "warning: 非固定版本派生：从当前工作树拷贝，派生物不记录 E 版本；"
    "固定版本派生请使用 --substrate <git-ref>"
)

L2_SLOTS = (
    "AGENTS.md",
    "doc/00_project_charter.md",
    "doc/01_personal_operating_model.md",
    "doc/03_risk_execution_ledger_and_operations.md",
    "doc/05_delivery_roadmap_and_gates.md",
    "doc/06_decision_register.md",
)

SLUG_RE = re.compile(r"[^a-z0-9]+")


class PortError(Exception):
    """The derivation cannot proceed; nothing partial is left behind silently."""


def _slug(name: str) -> str:
    slug = SLUG_RE.sub("-", name.strip().lower()).strip("-")
    return slug or "project"


def _identifier(value: str, kind: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
        raise PortError(f"{kind} must be a single Python identifier: {value!r}")
    return value


def _skipped(relative: Path) -> bool:
    if relative.name in SKIP_NAMES:
        return True
    if any(part in SKIP_PARTS for part in relative.parts):
        return True
    text = relative.as_posix()
    return any(text == prefix or text.startswith(f"{prefix}/")
               for prefix in SKIP_PREFIXES)


def _iter_sources(root: Path) -> Iterable[Path]:
    for tree in PORTABLE_TREES:
        base = root / tree
        if not base.is_dir():
            raise PortError(f"missing portable tree: {tree}")
        for path in sorted(base.rglob("*")):
            if path.is_file() and not _skipped(path.relative_to(root)):
                relative = path.relative_to(root)
                if relative in (BUNDLE, LOCK):
                    continue
                yield path
    for name in PORTABLE_FILES:
        path = root / name
        if not path.is_file():
            raise PortError(f"missing portable file: {name}")
        yield path


def _rewrite(text: str, *, name: str, package: str, host: str) -> str:
    replacements = dict(zip(SOURCE_TERMS, (package, name, host)))
    for term, replacement in replacements.items():
        text = text.replace(term, replacement)
    return text


def _git_env() -> dict[str, str]:
    env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT")
        if key in os.environ
    }
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def _git(repo: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    argv = ["git", "--no-replace-objects", *arguments]
    try:
        return subprocess.run(
            argv,
            cwd=repo,
            capture_output=True,
            env=_git_env(),
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as error:
        raise PortError("git is not available") from error
    except subprocess.TimeoutExpired as error:
        raise PortError(f"git timed out: {' '.join(arguments)}") from error


def _resolve_substrate_ref(repo: Path, ref: str) -> str:
    if not ref.strip() or ref.startswith("-"):
        raise PortError(f"--substrate must name a git ref: {ref!r}")
    result = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if result.returncode != 0:
        raise PortError(f"substrate ref not found in {repo}: {ref}")
    return result.stdout.decode("ascii").strip()


def _blob_at(repo: Path, commit: str, relative: Path) -> bytes | None:
    exists = _git(repo, "cat-file", "-e", f"{commit}:{relative.as_posix()}")
    if exists.returncode != 0:
        return None
    shown = _git(repo, "show", f"{commit}:{relative.as_posix()}")
    if shown.returncode != 0:
        raise PortError(f"cannot read {relative.as_posix()} at {commit}")
    return shown.stdout


def _json_at(repo: Path, commit: str, relative: Path, ref: str) -> dict[str, Any]:
    blob = _blob_at(repo, commit, relative)
    if blob is None:
        raise PortError(f"substrate ref {ref} has no {relative.as_posix()}")
    try:
        document = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PortError(f"{relative.as_posix()} at {ref} is not valid JSON: {error}") from None
    if not isinstance(document, dict):
        raise PortError(f"{relative.as_posix()} at {ref} must be an object")
    return document


def _pinned_version(repo: Path, commit: str, ref: str) -> str:
    """The substrate_version declared at the ref; absent or malformed is refused."""
    document = _json_at(repo, commit, DECLARATION, ref)
    version = document.get("substrate_version")
    if not isinstance(version, str) or not VERSION_RE.match(version):
        raise PortError(
            f"substrate ref {ref} declares no usable substrate_version "
            f"(got {version!r}); only a versioned substrate can be pinned"
        )
    return version


def _pinned_e_paths(repo: Path, commit: str, ref: str) -> tuple[str, ...]:
    document = _json_at(repo, commit, MANIFEST, ref)
    entries = document.get("e_paths")
    if not isinstance(entries, list) or not entries or not all(
        isinstance(item, str) and item.strip() for item in entries
    ):
        raise PortError(f"{MANIFEST.as_posix()} at {ref} has no usable e_paths")
    return tuple(item.strip().rstrip("/") for item in entries)


def _export_snapshot(repo: Path, commit: str, pathspecs: Sequence[str], destination: Path) -> None:
    """Materialise `pathspecs` at `commit` under destination via git archive."""
    archive = _git(repo, "archive", "--format=tar", commit, "--", *pathspecs)
    if archive.returncode != 0:
        raise PortError(
            "git archive failed: " + archive.stderr.decode("utf-8", "replace").strip()
        )
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(destination, filter="data")
        else:  # pragma: no cover - interpreters before the filter API
            tar.extractall(destination)


def _assert_no_source_terms(target: Path) -> None:
    """Fail, and remove the derived tree, if a source identifier survived."""
    offenders: list[str] = []
    encoded = tuple(term.encode("utf-8") for term in SOURCE_TERMS)
    for path in sorted(target.rglob("*")):
        if not path.is_file() or ".git" in path.relative_to(target).parts:
            continue
        data = path.read_bytes()
        for term, raw in zip(SOURCE_TERMS, encoded):
            if raw in data:
                offenders.append(f"{path.relative_to(target).as_posix()}: {term}")
    if offenders:
        shutil.rmtree(target, ignore_errors=True)
        listing = "\n".join(f"  {item}" for item in offenders[:20])
        raise PortError(
            "derived tree still contains source project identifiers; the target "
            f"was removed:\n{listing}"
        )


def _write_declaration(
    target: Path,
    *,
    name: str,
    source_root: str,
    package: str,
    pinned: dict[str, str] | None,
) -> None:
    document: dict[str, Any] = {
        "schema_version": 1,
        "project": {"name": name},
        "layout": {"source_root": source_root, "package": package},
    }
    if pinned is not None:
        document["substrate_version"] = pinned["version"]
        document["substrate_commit"] = pinned["commit"]
    (target / DECLARATION).write_text(
        json.dumps(document, indent=2) + "\n", encoding="utf-8"
    )


def _copy(source_root: Path, target: Path, *, name: str, package: str, host: str) -> list[str]:
    written: list[str] = []
    for path in _iter_sources(source_root):
        relative = path.relative_to(source_root)
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            destination.write_bytes(path.read_bytes())
        else:
            destination.write_text(
                _rewrite(text, name=name, package=package, host=host),
                encoding="utf-8",
            )
        written.append(relative.as_posix())
    return written


STUB_TEMPLATE = """# {title}（派生骨架）

状态：`DRAFT` — 由 substrate 派生生成，尚未由项目所有者确认。

{body}

确认之前，本文件中的任何陈述都不构成已确认的规范、授权、阈值或决定。
L2 策略锁记录的是本占位内容的哈希，不是已批准的规范。
确认与刷新流程：`.agents/policy/` 的三阶段变更
（`--register` → 修改内容与 bundle → `--settle`），
且不得由同一变更同时写入内容和锁。
"""

L2_STUB_BODIES = {
    "AGENTS.md": (
        "本文件同时是仓库级路由入口和被 L2 策略锁覆盖的项目规范文件。",
        """待项目所有者填写：

- 仓库级不变量与安全边界；
- 风险分级 R0–R3 与各自的最低门槛；
- 授权、关闭权限、Review 映射与项目事实。

通用交付流程见 `.agents/substrate-rules.md`。
本地验证与 Review 韧性见
[doc/09](doc/09_local_verification_and_review_resilience.md)。""",
    ),
    "doc/00_project_charter.md": (
        "项目章程槽位。",
        """待项目所有者填写：项目目标、资本边界、安全原则与自治上限。""",
    ),
    "doc/01_personal_operating_model.md": (
        "个人操作模型槽位。",
        """待项目所有者填写：决策者的注意力预算、审批习惯与升级路径。""",
    ),
    "doc/03_risk_execution_ledger_and_operations.md": (
        "风险、执行、账本与运维槽位。",
        """待项目所有者填写：风险边界、授权矩阵、执行语义、账本与恢复要求。""",
    ),
    "doc/05_delivery_roadmap_and_gates.md": (
        "交付路线与阶段闸门槽位。",
        """待项目所有者填写：阶段划分、准入条件与验收门槛。""",
    ),
    "doc/06_decision_register.md": (
        "决策登记册槽位。",
        """待项目所有者填写：已确认决定、开放决定与各自的证据引用。""",
    ),
}

PROJECT_DOC_STUBS = (
    (
        "doc/02_ai_research_validation_and_learning.md",
        "AI 研究与验证方法",
        "待项目所有者填写：研究流程、数据时点、评价方法与知识沉淀方式。",
    ),
    (
        "doc/04_minimal_implementation_architecture.md",
        "最小实现架构",
        "待项目所有者填写：领域边界、代码分层、环境与部署形态。",
    ),
    (
        "doc/07_sources_and_evidence.md",
        "外部事实与证据来源",
        "待项目所有者填写：外部事实的一手来源、适用时点与更新责任。",
    ),
)

DOC_INDEX = """# {name} 文档导航

状态：`DRAFT` 骨架，由 substrate 派生生成。

## 效力顺序

已确认的项目规范 > ADR > 概念架构 > 实施规格 > 代码默认值。冲突时按此顺序裁决，不得挑选更方便的一条。

## 当前文档

| 文件 | 角色 | 状态 |
|---|---|---|
| [AGENTS.md](../AGENTS.md) | 仓库级 Agent 指令（L2） | DRAFT 骨架 |
| [00](00_project_charter.md) | 项目章程（L2） | DRAFT 骨架 |
| [01](01_personal_operating_model.md) | 个人操作模型（L2） | DRAFT 骨架 |
| [03](03_risk_execution_ledger_and_operations.md) | 风险、执行、账本与运维（L2） | DRAFT 骨架 |
| [05](05_delivery_roadmap_and_gates.md) | 交付路线与阶段闸门（L2） | DRAFT 骨架 |
| [06](06_decision_register.md) | 决策登记册（L2） | DRAFT 骨架 |
| [02](02_ai_research_validation_and_learning.md) | AI 研究与验证方法 | DRAFT 骨架 |
| [04](04_minimal_implementation_architecture.md) | 最小实现架构 | DRAFT 骨架 |
| [07](07_sources_and_evidence.md) | 外部事实与证据来源 | DRAFT 骨架 |
| [08](08_ai_development_operating_model.md) | AI 开发与工程治理运行模型 | 通用基底 |
| [09](09_local_verification_and_review_resilience.md) | 本地验证与 Review 韧性 | 通用基底 |

标为 L2 的六个文件被 `.agents/policy/l2-policy.lock.json` 覆盖。它们在项目所有者确认之前只是骨架。
"""

README_TEMPLATE = """# {name}

本仓库由 substrate 派生生成（Issue #86 阶段 A）。通用工程治理形状已就位，项目专有规范仍是待确认的骨架。

## 现在能做什么

- 阅读 [doc/README.md](doc/README.md) 了解文档结构与效力顺序；
- 运行 `python3 .agents/skills/deliver-change/scripts/check_repo.py` 检查骨架完整性；
- 运行 `python3 .agents/skills/deliver-change/scripts/check_l2_policy.py` 确认 L2 锁与内容一致；
- 运行 R0 回执确认验证链在本仓库可用。

## 还没有什么

- 已确认的项目规范：六个 L2 文件都是 `DRAFT` 骨架；
- 运行时实现：`{source_root}/{package}/` 目前只有一个空包；
- 任何 ADR、G 阶段闸门或实盘授权。

## 下一步

1. 项目所有者确认或改写六个 L2 文件的内容；
2. 确认后按三阶段变更刷新 L2 锁（`--register` → 内容与 bundle → `--settle`）；
3. 在 L2 已 sealed 之后，再让开发 Agent 生成运行时。
"""


def _write_stubs(
    target: Path, *, name: str, package: str, source_root: str
) -> list[str]:
    written: list[str] = []
    for slot in L2_SLOTS:
        title, body = L2_STUB_BODIES[slot]
        heading = f"{name} {title}" if "槽位" in title else title
        path = target / slot
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            STUB_TEMPLATE.format(title=heading, body=body), encoding="utf-8"
        )
        written.append(slot)
    for slot, title, body in PROJECT_DOC_STUBS:
        path = target / slot
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            STUB_TEMPLATE.format(title=f"{name} {title}", body=body),
            encoding="utf-8",
        )
        written.append(slot)
    index = target / "doc/README.md"
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_text(DOC_INDEX.format(name=name), encoding="utf-8")
    written.append("doc/README.md")
    readme = target / "README.md"
    readme.write_text(
        README_TEMPLATE.format(
            name=name, package=package, source_root=source_root
        ),
        encoding="utf-8",
    )
    written.append("README.md")
    package_dir = target / source_root / package
    package_dir.mkdir(parents=True, exist_ok=True)
    init = package_dir / "__init__.py"
    init.write_text(
        f'"""{name} runtime package (substrate-derived skeleton)."""\n',
        encoding="utf-8",
    )
    written.append(f"{source_root}/{package}/__init__.py")
    return written


def _load_module(path: Path, name: str) -> Any:
    """Load a sibling module by path; dataclasses need the sys.modules entry."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise PortError(f"cannot load module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loaded = False
    try:
        spec.loader.exec_module(module)
        loaded = True
    finally:
        if not loaded:
            sys.modules.pop(name, None)
    return module


def _bootstrap_l2(
    target: Path, *, confirmed_by: str, reason: str, issue: str
) -> tuple[str, str]:
    """Write the first bundle and lock for a repository that has none."""
    checker = _load_module(target / L2_CHECKER, "derived_l2_checker")
    try:
        entries, digest = checker.candidate_digest(target)
    except SystemExit as error:  # the checker's fail() path
        raise PortError(
            f"candidate digest failed with exit {error.code}; "
            "the six L2 slots must exist before bootstrapping"
        ) from error
    bundle = {
        "schema_version": checker.BUNDLE_SCHEMA_VERSION,
        "algorithm": checker.ALGORITHM,
        "files": [
            {"path": path, "sha256": file_digest}
            for path, file_digest in sorted(entries)
        ],
    }
    policy_dir = target / POLICY_DIR
    policy_dir.mkdir(parents=True, exist_ok=True)
    (target / BUNDLE).write_text(
        json.dumps(bundle, indent=2) + "\n", encoding="utf-8"
    )
    lock = {
        "schema_version": checker.LOCK_SCHEMA_VERSION,
        "algorithm": checker.ALGORITHM,
        "bundle_digest": digest,
        "locked_at": dt.date.today().isoformat(),
        "confirmed_by": confirmed_by,
        "reason": reason,
        "decision_refs": ["substrate-derived-bootstrap"],
        "issue": issue,
    }
    (target / LOCK).write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    return digest, confirmed_by


def _self_check(target: Path) -> tuple[str, int | None]:
    """Run the derived repository's own structural check when it can run.

    The checker locates its root from its own __file__, so the loaded copy
    inspects the derived tree, not this checkout. It shells out to git, so a
    target that is not a repository yet reports `unavailable` rather than a
    pass: this tool does not create a version control history on the operator's
    behalf.
    """
    if not (target / ".git").exists():
        return "unavailable: target has no git repository", None
    module = _load_module(target / CHECK_REPO, "derived_check_repo")
    try:
        return "ran", int(module.main())
    except SystemExit as error:
        return "ran", int(error.code or 0)


def _verify_lock(target: Path) -> str:
    checker = _load_module(target / L2_CHECKER, "derived_l2_verify")
    try:
        entries, digest = checker.compute_current(target)
        lock = checker.parse_lock(target)
    except SystemExit as error:
        raise PortError(f"L2 verification failed with exit {error.code}") from error
    if lock["bundle_digest"] != digest:
        raise PortError("lock digest does not match the bundle")
    return digest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Derive a repository from this substrate and bootstrap its "
        "L2 policy lock."
    )
    parser.add_argument("--target", required=True, help="destination directory")
    parser.add_argument("--name", required=True, help="human project name")
    parser.add_argument(
        "--package", required=True, help="Python package name under the source root"
    )
    parser.add_argument(
        "--confirmed-by",
        required=True,
        help="the human confirming the first L2 lock; no default exists",
    )
    parser.add_argument(
        "--reason", default="initial L2 lock for a derived repository"
    )
    parser.add_argument(
        "--issue", default="substrate-bootstrap", help="approving Issue reference"
    )
    parser.add_argument(
        "--source-root", default=SOURCE_ROOT_MARKER, help="runtime source root"
    )
    parser.add_argument(
        "--substrate",
        default=None,
        metavar="GIT_REF",
        help="derive from this git ref of the substrate repository (tag, branch "
        "or commit) via git archive instead of the working tree; the derived "
        "declaration then records substrate_version and substrate_commit",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="report the plan without writing"
    )
    return parser


def run(argv: Sequence[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    try:
        name = arguments.name.strip()
        if not name:
            raise PortError("--name must not be empty")
        package = _identifier(arguments.package.strip(), "--package")
        confirmed_by = arguments.confirmed_by.strip()
        if not confirmed_by:
            raise PortError("--confirmed-by must name a human; no default exists")
        if not arguments.reason.strip():
            raise PortError("--reason must not be empty")
        if not arguments.issue.strip():
            raise PortError("--issue must not be empty")
        source_root = _identifier(arguments.source_root.strip(), "--source-root")
        source = Path(__file__).resolve().parents[1]
        target = Path(arguments.target).expanduser().resolve()
        if target.exists() and any(target.iterdir()):
            raise PortError(f"target is not empty: {target}")
        if target == source or source in target.parents:
            raise PortError("target must not be inside the source repository")
        host = f"{_slug(name)}.local"
        pinned: dict[str, str] | None = None
        pathspecs: tuple[str, ...] = ()
        if arguments.substrate is not None:
            ref = arguments.substrate.strip()
            commit = _resolve_substrate_ref(source, ref)
            version = _pinned_version(source, commit, ref)
            e_paths = _pinned_e_paths(source, commit, ref)
            pathspecs = tuple(sorted(set(e_paths) | set(PORTABLE_TREES) | set(PORTABLE_FILES)))
            pinned = {"ref": ref, "commit": commit, "version": version}
        plan = {
            "target": str(target),
            "name": name,
            "package": package,
            "source_root": source_root,
            "host": host,
            "confirmed_by": confirmed_by,
            "substrate": (
                {"mode": "pinned", **pinned}
                if pinned is not None
                else {"mode": "working-tree", "warning": WORKING_TREE_WARNING}
            ),
        }
        if arguments.dry_run:
            print(json.dumps({**plan, "dry_run": True}, indent=2, ensure_ascii=False))
            return 0
        if pinned is None:
            print(WORKING_TREE_WARNING, file=sys.stderr)
        target.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="substrate-snapshot-") as snapshot_dir:
            if pinned is not None:
                snapshot = Path(snapshot_dir) / "snapshot"
                _export_snapshot(source, pinned["commit"], pathspecs, snapshot)
                copy_root = snapshot
            else:
                copy_root = source
            copied = _copy(
                copy_root, target, name=name, package=package, host=host
            )
        _write_declaration(
            target, name=name, source_root=source_root, package=package, pinned=pinned
        )
        stubs = _write_stubs(
            target, name=name, package=package, source_root=source_root
        )
        digest, confirmer = _bootstrap_l2(
            target,
            confirmed_by=confirmed_by,
            reason=arguments.reason.strip(),
            issue=arguments.issue.strip(),
        )
        verified = _verify_lock(target)
        if verified != digest:
            raise PortError("bootstrap digest changed during verification")
        _assert_no_source_terms(target)
        check_state, status = _self_check(target)
    except PortError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    report = {
        **plan,
        "copied_files": len(copied),
        "skeleton_files": len(stubs),
        "l2_bundle_digest": digest,
        "l2_confirmed_by": confirmer,
        "check_repo": check_state,
        "check_repo_exit": status,
        "next_steps": [
            f"cd {target}",
            "git init && git add -A && git commit -m 'Derived from substrate'",
            "python3 .agents/skills/deliver-change/scripts/check_repo.py",
            "python3 .agents/skills/deliver-change/scripts/verify_repo.py "
            "--risk R0 --target HEAD --output /tmp/receipt.json",
        ],
    }
    print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
    if status is None:
        return 0
    return 0 if status == 0 else 1


def main(argv: Sequence[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":
    sys.exit(main())
