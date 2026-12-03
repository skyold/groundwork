#!/usr/bin/env python3
"""Dependency-free baseline checks shared by local development and verification tooling."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[4]
TEXT_SUFFIXES = {".md", ".py", ".json", ".toml", ".yaml", ".yml"}
REQUIRED_FILES = (
    "AGENTS.md",
    "README.md",
    "doc/README.md",
    "doc/08_ai_development_operating_model.md",
    "doc/09_local_verification_and_review_resilience.md",
    ".agents/verification/manifest.json",
    ".agents/skills/deliver-change/SKILL.md",
    ".agents/skills/deliver-change/scripts/verify_repo.py",
    ".agents/skills/deliver-change/tests/test_verify_repo.py",
    ".agents/skills/validate-change/SKILL.md",
    "CLAUDE.md",
    ".claude/skills/deliver-change/SKILL.md",
    ".claude/skills/validate-change/SKILL.md",
    ".github/ISSUE_TEMPLATE/change.yml",
    ".github/ISSUE_TEMPLATE/requirement.yml",
    ".github/ISSUE_TEMPLATE/validation-finding.yml",
    ".github/pull_request_template.md",
)
SKILL_FILES = {
    ".agents/skills/deliver-change/SKILL.md": "deliver-change",
    ".agents/skills/validate-change/SKILL.md": "validate-change",
}
# Thin discovery entries for tools that do not read AGENTS.md or .agents/skills.
# They must stay pointers: same name/description as the canonical skill, no body.
ADAPTER_SKILL_DIR = ".claude/skills"
ADAPTER_INSTRUCTION_ENTRY = "CLAUDE.md"
SKILL_FRONTMATTER = re.compile(r"^---\nname: (.+)\ndescription: (.+)\n---\n")
LOCAL_LINK = re.compile(r"!?\[[^\]]*]\(([^)\n]+)\)")
FENCED_CODE = re.compile(r"\x60{3}.*?\x60{3}", re.DOTALL)
SECRET_PATTERNS = (
    ("private key", re.compile(r"-----BEGIN(?: [A-Z0-9]+)? PRIVATE KEY-----")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("OpenAI API key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b")),
)
LEGACY_AGENT_TERMS = (
    "足" + "球",
    "competition" + "_id",
    "fixture" + "_id",
    "team" + "_id",
    "/home/ubuntu/" + "goagent",
    "vul" + "tr",
)
YAML_MAPPING = re.compile(r"([A-Za-z_][A-Za-z0-9_.-]*):(?: +(.*))?")
YAML_BLOCK_SCALARS = {"|", "|-", "|+", ">", ">-", ">+"}


class YamlSyntaxError(ValueError):
    """Raised when repository YAML leaves the supported deterministic subset."""


@dataclass(frozen=True)
class YamlToken:
    line_number: int
    indent: int
    content: str


def yaml_tokens(text: str) -> list[YamlToken]:
    tokens: list[YamlToken] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if "\t" in line:
            raise YamlSyntaxError(f"line {line_number}: tabs are not supported")
        stripped = line.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)
        if indent % 2:
            raise YamlSyntaxError(
                f"line {line_number}: indentation must use two-space steps"
            )
        tokens.append(
            YamlToken(
                line_number=line_number,
                indent=indent,
                content=stripped,
            )
        )
    return tokens


def yaml_mapping_entry(token: YamlToken, content: str) -> tuple[str, str]:
    matched = YAML_MAPPING.fullmatch(content)
    if matched is None:
        raise YamlSyntaxError(
            f"line {token.line_number}: expected an unquoted mapping key"
        )
    return matched.group(1), matched.group(2) or ""


def yaml_scalar(token: YamlToken, raw: str) -> Any:
    value = raw.strip()
    if not value:
        raise YamlSyntaxError(f"line {token.line_number}: scalar is empty")
    if value.startswith('"'):
        if len(value) < 2 or not value.endswith('"'):
            raise YamlSyntaxError(
                f"line {token.line_number}: double-quoted scalar is unterminated"
            )
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise YamlSyntaxError(
                f"line {token.line_number}: invalid double-quoted scalar"
            ) from exc
        if not isinstance(parsed, str):
            raise YamlSyntaxError(
                f"line {token.line_number}: quoted scalar must be a string"
            )
        return parsed
    if value.startswith("'"):
        if len(value) < 2 or not value.endswith("'"):
            raise YamlSyntaxError(
                f"line {token.line_number}: single-quoted scalar is unterminated"
            )
        inner = value[1:-1]
        if "'" in inner.replace("''", ""):
            raise YamlSyntaxError(
                f"line {token.line_number}: invalid single-quoted scalar"
            )
        return inner.replace("''", "'")
    if value == "[]":
        return []
    if value == "{}":
        return {}
    if value.startswith(("[", "{", "]", "}", ",")):
        raise YamlSyntaxError(
            f"line {token.line_number}: only empty flow collections are supported"
        )
    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered in {"null", "~"}:
        return None
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)", value):
        return int(value)
    return value


class RestrictedYamlParser:
    """Parse the mapping/list/scalar subset used by repository GitHub YAML."""

    def __init__(self, tokens: list[YamlToken]) -> None:
        self.tokens = tokens
        self.index = 0

    def parse(self) -> Any:
        if not self.tokens:
            raise YamlSyntaxError("line 1: YAML document is empty")
        if self.tokens[0].indent != 0:
            raise YamlSyntaxError(
                f"line {self.tokens[0].line_number}: root must not be indented"
            )
        value = self.parse_block(0)
        if self.index != len(self.tokens):
            token = self.tokens[self.index]
            raise YamlSyntaxError(
                f"line {token.line_number}: mixed or unexpected collection entry"
            )
        return value

    @staticmethod
    def is_sequence_entry(token: YamlToken) -> bool:
        return token.content == "-" or token.content.startswith("- ")

    def parse_block(self, indent: int) -> Any:
        token = self.tokens[self.index]
        if token.indent != indent:
            raise YamlSyntaxError(
                f"line {token.line_number}: unexpected indentation"
            )
        if self.is_sequence_entry(token):
            return self.parse_sequence(indent)
        return self.parse_mapping(indent)

    def parse_value(self, token: YamlToken, raw: str, parent_indent: int) -> Any:
        value = raw.strip()
        if value in YAML_BLOCK_SCALARS:
            block_lines: list[str] = []
            while (
                self.index < len(self.tokens)
                and self.tokens[self.index].indent > parent_indent
            ):
                block_lines.append(self.tokens[self.index].content)
                self.index += 1
            return "\n".join(block_lines)
        if value:
            parsed = yaml_scalar(token, value)
            if (
                self.index < len(self.tokens)
                and self.tokens[self.index].indent > parent_indent
            ):
                nested = self.tokens[self.index]
                raise YamlSyntaxError(
                    f"line {nested.line_number}: scalar cannot have nested content"
                )
            return parsed
        if (
            self.index < len(self.tokens)
            and self.tokens[self.index].indent > parent_indent
        ):
            nested = self.tokens[self.index]
            if nested.indent != parent_indent + 2:
                raise YamlSyntaxError(
                    f"line {nested.line_number}: indentation must increase by two spaces"
                )
            return self.parse_block(nested.indent)
        return None

    def parse_mapping(self, indent: int) -> dict[str, Any]:
        result: dict[str, Any] = {}
        while self.index < len(self.tokens):
            token = self.tokens[self.index]
            if token.indent < indent:
                break
            if token.indent > indent:
                raise YamlSyntaxError(
                    f"line {token.line_number}: unexpected indentation"
                )
            if self.is_sequence_entry(token):
                break
            key, raw = yaml_mapping_entry(token, token.content)
            if key in result:
                raise YamlSyntaxError(
                    f"line {token.line_number}: duplicate mapping key {key}"
                )
            self.index += 1
            result[key] = self.parse_value(token, raw, indent)
        return result

    def parse_sequence(self, indent: int) -> list[Any]:
        result: list[Any] = []
        while self.index < len(self.tokens):
            token = self.tokens[self.index]
            if token.indent < indent:
                break
            if token.indent > indent:
                raise YamlSyntaxError(
                    f"line {token.line_number}: unexpected indentation"
                )
            if not self.is_sequence_entry(token):
                break
            raw_item = token.content[1:].strip()
            self.index += 1
            if not raw_item:
                result.append(self.parse_value(token, "", indent))
                continue

            matched = YAML_MAPPING.fullmatch(raw_item)
            if matched is None:
                result.append(yaml_scalar(token, raw_item))
                if (
                    self.index < len(self.tokens)
                    and self.tokens[self.index].indent > indent
                ):
                    nested = self.tokens[self.index]
                    raise YamlSyntaxError(
                        f"line {nested.line_number}: scalar list item has nested content"
                    )
                continue

            mapping_indent = indent + 2
            key = matched.group(1)
            raw = matched.group(2) or ""
            item = {key: self.parse_value(token, raw, mapping_indent)}
            if (
                self.index < len(self.tokens)
                and self.tokens[self.index].indent == mapping_indent
            ):
                continuation = self.parse_mapping(mapping_indent)
                duplicates = set(item).intersection(continuation)
                if duplicates:
                    duplicate = sorted(duplicates)[0]
                    raise YamlSyntaxError(
                        f"line {token.line_number}: duplicate mapping key {duplicate}"
                    )
                item.update(continuation)
            result.append(item)
        return result


def parse_restricted_yaml(text: str) -> Any:
    return RestrictedYamlParser(yaml_tokens(text)).parse()


def repository_files() -> list[Path]:
    completed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
        check=False,
        capture_output=True,
    )
    if completed.returncode == 0:
        names = completed.stdout.decode("utf-8").split("\0")
        return sorted(ROOT / name for name in names if name)

    return sorted(
        path
        for path in ROOT.rglob("*")
        if path.is_file() and ".git" not in path.parts
    )


def read_text(path: Path) -> str | None:
    if path.suffix.lower() not in TEXT_SUFFIXES and path.name != "AGENTS.md":
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def link_target(source: Path, raw_target: str) -> Path | None:
    raw_target = raw_target.strip()
    if raw_target.startswith("<"):
        closing = raw_target.find(">")
        if closing == -1:
            return None
        raw_target = raw_target[1:closing]
    else:
        raw_target = raw_target.split(maxsplit=1)[0]

    raw_target = unquote(raw_target)
    if not raw_target or raw_target.startswith("#"):
        return None

    parsed = urlsplit(raw_target)
    if parsed.scheme or parsed.netloc or not parsed.path:
        return None

    candidate = (source.parent / parsed.path).resolve()
    try:
        candidate.relative_to(ROOT)
    except ValueError as exc:
        raise ValueError(f"link escapes repository: {raw_target}") from exc
    return candidate


def restricted_yaml_error(relative: Path, text: str) -> str | None:
    """Validate only the repository GitHub YAML subset.

    Files under .agents/ may use YAML constructs (tags, folded scalars) that the
    restricted parser intentionally rejects; they are validated by their own
    tooling instead.
    """

    if relative.parts[:1] != (".github",):
        return None
    if relative.suffix.lower() not in {".yaml", ".yml"}:
        return None
    try:
        parse_restricted_yaml(text)
    except YamlSyntaxError as exc:
        return f"{relative}: YAML syntax error: {exc}"
    return None


def adapter_entry_errors(root: Path, skill_names: set[str]) -> list[str]:
    """Check that agent-specific entries only point at the canonical sources."""
    errors: list[str] = []
    entry = root / ADAPTER_INSTRUCTION_ENTRY
    if entry.is_file() and "@AGENTS.md" not in entry.read_text(encoding="utf-8").splitlines():
        errors.append(f"{ADAPTER_INSTRUCTION_ENTRY}: must import AGENTS.md with a line `@AGENTS.md`")
    for name in sorted(skill_names):
        canonical_rel = f".agents/skills/{name}/SKILL.md"
        adapter_rel = f"{ADAPTER_SKILL_DIR}/{name}/SKILL.md"
        canonical, adapter = root / canonical_rel, root / adapter_rel
        if not canonical.is_file() or not adapter.is_file():
            continue
        canonical_match = SKILL_FRONTMATTER.match(canonical.read_text(encoding="utf-8"))
        adapter_text = adapter.read_text(encoding="utf-8")
        adapter_match = SKILL_FRONTMATTER.match(adapter_text)
        if canonical_match is None or adapter_match is None:
            errors.append(f"{adapter_rel}: invalid skill frontmatter")
        elif adapter_match.groups() != canonical_match.groups():
            errors.append(f"{adapter_rel}: name/description differ from {canonical_rel}")
        if canonical_rel not in adapter_text:
            errors.append(f"{adapter_rel}: must point to {canonical_rel}")
    return errors


def main() -> int:
    errors: list[str] = []
    checked_links = 0

    for relative in REQUIRED_FILES:
        if not (ROOT / relative).is_file():
            errors.append(f"missing required file: {relative}")

    files = repository_files()
    for path in files:
        relative = path.relative_to(ROOT)
        if path.is_symlink():
            errors.append(f"{relative}: repository symlinks require explicit review")
            continue
        text = read_text(path)
        if text is None:
            continue

        if text and not text.endswith("\n"):
            errors.append(f"{relative}: missing final newline")
        for line_number, line in enumerate(text.splitlines(), start=1):
            if line.endswith((" ", "\t")):
                errors.append(f"{relative}:{line_number}: trailing whitespace")

        for label, pattern in SECRET_PATTERNS:
            if pattern.search(text):
                errors.append(f"{relative}: possible {label} detected")

        if path.suffix.lower() == ".py":
            try:
                compile(text, str(relative), "exec")
            except SyntaxError as exc:
                errors.append(
                    f"{relative}:{exc.lineno}: Python syntax error: {exc.msg}"
                )

        if path.suffix.lower() == ".json":
            try:
                json.loads(text)
            except json.JSONDecodeError as exc:
                errors.append(
                    f"{relative}:{exc.lineno}: JSON syntax error: {exc.msg}"
                )

        yaml_error = restricted_yaml_error(relative, text)
        if yaml_error:
            errors.append(yaml_error)

        if path.suffix.lower() == ".md":
            without_fences = FENCED_CODE.sub("", text)
            for raw_target in LOCAL_LINK.findall(without_fences):
                try:
                    target = link_target(path, raw_target)
                except ValueError as exc:
                    errors.append(f"{relative}: {exc}")
                    continue
                if target is None:
                    continue
                checked_links += 1
                if not target.exists():
                    errors.append(
                        f"{relative}: broken local link {raw_target!r}"
                    )

    agents_path = ROOT / "AGENTS.md"
    if agents_path.is_file():
        agents_text = agents_path.read_text(encoding="utf-8").lower()
        for term in LEGACY_AGENT_TERMS:
            if term.lower() in agents_text:
                errors.append(f"AGENTS.md: legacy project term remains: {term}")

    for relative, skill_name in SKILL_FILES.items():
        skill_path = ROOT / relative
        if not skill_path.is_file():
            continue
        skill_text = skill_path.read_text(encoding="utf-8")
        if "[TO" + "DO" in skill_text:
            errors.append(f"{relative}: unfinished marker")
        if not re.match(
            rf"^---\nname: {re.escape(skill_name)}\ndescription: .+\n---\n",
            skill_text,
        ):
            errors.append(f"{relative}: invalid skill frontmatter")

    adapter_errors = adapter_entry_errors(
        ROOT, {Path(relative).parent.name for relative in SKILL_FILES}
    )
    errors.extend(adapter_errors)

    diff_check = subprocess.run(
        ["git", "diff", "--check", "HEAD"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if diff_check.returncode != 0:
        errors.append(diff_check.stdout.strip() or diff_check.stderr.strip())

    if errors:
        print("Repository validation failed:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1

    print(
        f"Repository validation passed: {len(files)} files, "
        f"{checked_links} local Markdown links checked."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
