#!/usr/bin/env python3
"""Build a deterministic Acceptance Packet bound to a fixed commit SHA.

Aggregates the Change Issue contract, fixed-SHA receipt, sealed Review
receipt and report, finding dispositions, deviations and rollback so an
engineer can accept a Requirement without reading every child issue;
incomplete or self-reported evidence is refused.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import sys
import types
import zlib

RECEIPT_SCHEMA_VERSION = 3
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
PACKET_ID_PATTERN = re.compile(r"^(?:#[0-9]+|[A-Za-z0-9][A-Za-z0-9._:/#-]*)$")
DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
ACCEPTANCE_HEADING = "\u9a8c\u6536\u6807\u51c6\u4e0e oracle"
REQUIRED_REVIEW = {"R0": "I0", "R1": "I1", "R2": "I2a", "R3": "I3"}
# I2 remains rankable so historical packets re-validate, but nothing new maps
# to it: ADR-013 retired the heterogeneous qualification.
TIER_RANK = {"I0": 0, "I1": 1, "I2": 2, "I2a": 2, "I3": 3}
MAX_REVIEW_ATTEMPTS = 2
SEVERITIES = ("P0", "P1", "P2", "P3")
DISPOSITIONS = {
    "fixed": "\u5df2\u4fee\u590d",
    "accepted-limitation": "\u4eba\u7c7b\u63a5\u53d7\u4e3a\u5df2\u77e5\u9650\u5236",
    "deferred-issue": "\u79fb\u4ea4\u540e\u7eed Issue",
    "rejected": "\u4e0d\u6210\u7acb",
}
UNRESOLVED_DISPOSITIONS = ("deferred-issue", "rejected")
CHECK_STATUSES = ("passed", "failed", "timed_out", "unavailable")

REVIEW_RUNNER_REL = ".agents/skills/validate-change/scripts/run_sealed_review.py"
REVIEW_CONTRACT_REL = ".agents/review"
REVIEW_ROLE_REL = ".codex/agents/reviewer.toml"
VERIFY_RUNNER_REL = ".agents/skills/deliver-change/scripts/verify_repo.py"
VERIFY_MANIFEST_REL = ".agents/verification/manifest.json"
REVIEW_COMPOSITION_CONTRACT_REL = ".agents/review/dsh/composition_contract.json"
HUMAN_REVIEW_SCHEMA_VERSION = 1
AUTHOR_EVIDENCE_SCHEMA_VERSION = 1
AUTHOR_RUN_FIELDS = (
    "id",
    "head_sha",
    "status",
    "agent_role",
    "engine_name",
    "engine_version",
    "model_identity",
    "role_package_version",
    "toolset_version",
    "prompt_digest",
    "base_sha",
)
class PacketInputError(Exception):
    """Raised when an input file is missing or malformed."""


class PacketValidationError(Exception):
    """Raised when the acceptance evidence is inconsistent or incomplete."""

    def __init__(self, problems):
        super().__init__("; ".join(problems))
        self.problems = list(problems)


class TrustedCheckout:
    """Trusted sources loaded from the verified checkout, never from this script's repo.

    verify_checkout_head checks the checkout against the target SHA and returns
    an instance carrying the fixed commit's tree entries.  Every module,
    manifest and qualification baseline is then read from this checkout and
    re-hashed against those entries; there is deliberately no fallback to the
    checkout that contains this script.
    """

    def __init__(self, root, tree_entries):
        self.root = pathlib.Path(root).resolve()
        self.tree_entries = dict(tree_entries)

    @classmethod
    def at_head(cls, root):
        """Load trusted sources from a checkout at its current HEAD (tests only)."""
        root = pathlib.Path(root)
        git_dir = _git_dir(root)
        store = _GitObjectStore(_common_git_dir(git_dir))
        head = resolve_checkout_head(root)
        tree = read_commit_tree(store, head)
        return cls(root, read_tree_entries(store, tree))

    def blob_bytes(self, relative):
        """Return the verified bytes of a path, re-hashed against the target tree."""
        entry = self.tree_entries.get(relative)
        if entry is None:
            raise PacketInputError(
                f"the verified checkout has no {relative} in the target tree"
            )
        mode, sha = entry
        if mode not in GIT_BLOB_MODES and mode != GIT_SYMLINK_MODE:
            raise PacketInputError(
                f"the verified checkout entry {relative} is not a blob (mode {mode})"
            )
        try:
            payload = (self.root / relative).read_bytes()
        except OSError as exc:
            raise PacketInputError(
                f"cannot read the trusted checkout file {relative}: {exc}"
            ) from exc
        digest = hashlib.sha1(b"blob %d\0" % len(payload) + payload).hexdigest()
        if digest != sha:
            raise PacketInputError(
                f"the trusted checkout file {relative} does not match the target tree blob"
            )
        return payload

    def sha256(self, relative):
        return hashlib.sha256(self.blob_bytes(relative)).hexdigest()

    def read_json(self, relative, label):
        try:
            return json.loads(self.blob_bytes(relative))
        except json.JSONDecodeError as exc:
            raise PacketInputError(f"{label} is not valid JSON: {exc}") from exc

    def module(self, name, relative):
        """Execute a tree-verified module, cached per checkout and path."""
        key = (str(self.root), relative)
        module = _TRUSTED_MODULES.get(key)
        if module is not None:
            return module
        source = self.blob_bytes(relative).decode("utf-8")
        slug = hashlib.sha1(str(self.root).encode("utf-8")).hexdigest()[:8]
        module = types.ModuleType(f"{name}_{slug}")
        module.__file__ = str(self.root / relative)
        sys.modules[module.__name__] = module
        try:
            exec(compile(source, module.__file__, "exec"), module.__dict__)
        except Exception as exc:  # the trusted source must not crash the CLI raw
            raise PacketInputError(
                f"the trusted checkout module {relative} cannot be loaded: {exc}"
            ) from exc
        _TRUSTED_MODULES[key] = module
        return module

    def verification(self):
        return self.module("acceptance_packet_verify_repo", VERIFY_RUNNER_REL)

    def reviewer(self):
        return self.module("acceptance_packet_sealed_reviewer", REVIEW_RUNNER_REL)


_TRUSTED_MODULES = {}


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _cell(value):
    """Render untrusted text inside one Markdown table cell without breaking it."""
    text = "" if value is None else str(value)
    for old, new in (
        ("&", "&amp;"),
        ("<", "&lt;"),
        (">", "&gt;"),
        ("|", "&#124;"),
        ("\r", " "),
        ("\n", " "),
    ):
        text = text.replace(old, new)
    return text


def _quoted_block(value):
    """Keep free text out of the document structure by quoting every line."""
    lines = str(value).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(f"> {line}" if line.strip() else ">" for line in lines)


def read_json(path, label):
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PacketInputError(f"{label} file cannot be read: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise PacketInputError(f"{label} file is not valid JSON: {exc}") from exc


def is_within(root, candidate):
    try:
        root_path = root.resolve()
        candidate_path = candidate.resolve()
    except OSError:
        return False
    return candidate_path == root_path or root_path in candidate_path.parents


def parse_issue_body(path):
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PacketInputError(f"issue body cannot be read: {exc}") from exc
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.startswith("### ") and line[4:].strip() == ACCEPTANCE_HEADING:
            start = index + 1
            break
    if start is None:
        raise PacketInputError(f"issue body has no '### {ACCEPTANCE_HEADING}' section")
    end = len(lines)
    for index in range(start, len(lines)):
        if lines[index].startswith("### ") or lines[index].startswith("# "):
            end = index
            break
    criteria = []
    for line in lines[start:end]:
        match = re.match(r"^- \[[ xX]\]\s+(.+?)\s*$", line)
        if match:
            criteria.append({"id": len(criteria) + 1, "text": match.group(1)})
    if not criteria:
        raise PacketInputError("the acceptance section declares no checklist criteria")
    parent = re.search(r"^Parent requirement:\s*(.+?)\s*$", text, re.MULTILINE)
    return {"criteria": criteria, "requirement": parent.group(1) if parent else None}


def _git_dir(checkout_root):
    """Locate the git directory for a checkout without invoking git."""
    dot_git = checkout_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise PacketInputError(f"cannot read the checkout .git file: {exc}") from exc
        if not text.startswith("gitdir:"):
            raise PacketInputError(
                f"cannot resolve the checkout git directory from {dot_git}"
            )
        target = text[len("gitdir:") :].strip()
        if not target:
            raise PacketInputError("the checkout .git file has no gitdir target")
        path = pathlib.Path(target)
        if not path.is_absolute():
            path = checkout_root / path
        return path
    raise PacketInputError(
        f"the checkout root is not a git working tree (no .git): {checkout_root}"
    )


def _common_git_dir(git_dir):
    """Resolve a linked worktree's common git directory."""
    marker = git_dir / "commondir"
    if not marker.is_file():
        return git_dir
    try:
        text = marker.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise PacketInputError(f"cannot read the checkout commondir: {exc}") from exc
    if not text:
        raise PacketInputError("the checkout commondir file is empty")
    path = pathlib.Path(text)
    if not path.is_absolute():
        path = git_dir / path
    return path


def _read_head_ref(git_dir, common_dir, ref):
    for base in (git_dir, common_dir):
        candidate = base / ref
        if candidate.is_file():
            try:
                return candidate.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise PacketInputError(f"cannot read checkout ref {ref}: {exc}") from exc
    for base in (common_dir, git_dir):
        packed = base / "packed-refs"
        if not packed.is_file():
            continue
        try:
            lines = packed.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise PacketInputError(f"cannot read checkout packed-refs: {exc}") from exc
        for line in lines:
            if not line or line.startswith("#") or line.startswith("^"):
                continue
            parts = line.split(" ", 1)
            if len(parts) == 2 and parts[1] == ref:
                return parts[0].strip()
    return None


def resolve_checkout_head(checkout_root):
    """Read HEAD from the checkout's git files without spawning git."""
    git_dir = _git_dir(checkout_root)
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise PacketInputError(f"cannot read the checkout HEAD: {exc}") from exc
    if SHA_PATTERN.fullmatch(head):
        return head
    if not head.startswith("ref:"):
        raise PacketInputError(
            f"cannot resolve the checkout HEAD commit: unsupported HEAD value {head!r}"
        )
    ref = head[len("ref:") :].strip()
    if not ref:
        raise PacketInputError("cannot resolve the checkout HEAD commit: empty ref")
    value = _read_head_ref(git_dir, _common_git_dir(git_dir), ref)
    if value is None:
        raise PacketInputError(
            f"cannot resolve the checkout HEAD commit: ref {ref} is not present"
        )
    if not SHA_PATTERN.fullmatch(value):
        raise PacketInputError(
            f"cannot resolve the checkout HEAD commit: ref {ref} holds an invalid SHA"
        )
    return value


GIT_LINK_MODE = "160000"
GIT_TREE_MODES = ("40000", "040000")
GIT_BLOB_MODES = ("100644", "100755")
GIT_SYMLINK_MODE = "120000"
GIT_MAX_TREE_DEPTH = 64
GIT_MAX_DELTA_DEPTH = 64
PACK_INDEX_MAGIC = b"\xfftOc"
PACK_KINDS = {1: "commit", 2: "tree", 3: "blob", 4: "tag"}
PACKET_DIGEST_PLACEHOLDER = "0" * 64


def _git_object_dirs(common_dir):
    """List the object directories (including alternates) without git."""
    objects = common_dir / "objects"
    directories = [objects]
    alternates = objects / "info" / "alternates"
    if alternates.is_file():
        try:
            lines = alternates.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise PacketInputError(f"cannot read the git alternates file: {exc}") from exc
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            path = pathlib.Path(line)
            if not path.is_absolute():
                path = objects / path
            directories.append(path)
    return directories


def _inflate_pack_entry(handle, label):
    decompressor = zlib.decompressobj()
    chunks = []
    try:
        while not decompressor.eof:
            chunk = handle.read(65536)
            if not chunk:
                break
            chunks.append(decompressor.decompress(chunk))
    except zlib.error as exc:
        raise PacketInputError(f"cannot inflate git pack entry in {label}: {exc}") from exc
    if not decompressor.eof:
        raise PacketInputError(f"truncated git pack entry in {label}")
    return b"".join(chunks)


def _delta_varint(data, position):
    value = 0
    shift = 0
    while True:
        if position >= len(data):
            raise PacketInputError("malformed git pack delta: truncated integer")
        byte = data[position]
        position += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value, position


def _apply_pack_delta(base, delta):
    base_size, position = _delta_varint(delta, 0)
    if base_size != len(base):
        raise PacketInputError("malformed git pack delta: base size mismatch")
    target_size, position = _delta_varint(delta, position)
    output = bytearray()
    while position < len(delta):
        opcode = delta[position]
        position += 1
        if opcode & 0x80:
            copy_offset = 0
            copy_size = 0
            for bit in range(4):
                if opcode & (1 << bit):
                    if position >= len(delta):
                        raise PacketInputError(
                            "malformed git pack delta: truncated copy offset"
                        )
                    copy_offset |= delta[position] << (8 * bit)
                    position += 1
            for bit in range(3):
                if opcode & (1 << (4 + bit)):
                    if position >= len(delta):
                        raise PacketInputError(
                            "malformed git pack delta: truncated copy size"
                        )
                    copy_size |= delta[position] << (8 * bit)
                    position += 1
            if copy_size == 0:
                copy_size = 0x10000
            if copy_offset + copy_size > len(base):
                raise PacketInputError("malformed git pack delta: copy beyond base")
            output += base[copy_offset : copy_offset + copy_size]
        elif opcode:
            if position + opcode > len(delta):
                raise PacketInputError("malformed git pack delta: truncated insert")
            output += delta[position : position + opcode]
            position += opcode
        else:
            raise PacketInputError("malformed git pack delta: reserved opcode 0")
    if len(output) != target_size:
        raise PacketInputError("malformed git pack delta: target size mismatch")
    return bytes(output)


def _read_pack_entry(pack_path, offset, store, depth=0):
    if depth > GIT_MAX_DELTA_DEPTH:
        raise PacketInputError(f"git pack delta chain is too deep: {pack_path.name}")
    try:
        with open(pack_path, "rb") as handle:
            handle.seek(offset)
            head = handle.read(1)
            if not head:
                raise PacketInputError(f"truncated git pack entry in {pack_path.name}")
            byte = head[0]
            kind_id = (byte >> 4) & 0x07
            size = byte & 0x0F
            shift = 4
            while byte & 0x80:
                more = handle.read(1)
                if not more:
                    raise PacketInputError(f"truncated git pack entry in {pack_path.name}")
                byte = more[0]
                size |= (byte & 0x7F) << shift
                shift += 7
            base_offset = None
            base_sha = None
            if kind_id == 6:
                more = handle.read(1)
                if not more:
                    raise PacketInputError(f"truncated git pack entry in {pack_path.name}")
                byte = more[0]
                distance = byte & 0x7F
                while byte & 0x80:
                    more = handle.read(1)
                    if not more:
                        raise PacketInputError(
                            f"truncated git pack entry in {pack_path.name}"
                        )
                    byte = more[0]
                    distance = ((distance + 1) << 7) | (byte & 0x7F)
                base_offset = offset - distance
            elif kind_id == 7:
                raw = handle.read(20)
                if len(raw) != 20:
                    raise PacketInputError(f"truncated git pack entry in {pack_path.name}")
                base_sha = raw.hex()
            payload = _inflate_pack_entry(handle, pack_path.name)
    except OSError as exc:
        raise PacketInputError(f"cannot read git pack {pack_path}: {exc}") from exc
    # The header size is always the size of the stored (uncompressed) entry
    # data. For OFS_DELTA/REF_DELTA that is the delta instruction stream, not
    # the reconstructed object; the delta header carries the target size.
    if len(payload) != size:
        raise PacketInputError(f"git pack entry size mismatch in {pack_path.name}")
    if kind_id in PACK_KINDS:
        kind, data = PACK_KINDS[kind_id], payload
    elif kind_id == 6:
        kind, base = _read_pack_entry(pack_path, base_offset, store, depth + 1)
        data = _apply_pack_delta(base, payload)
    elif kind_id == 7:
        kind, base = store.read(base_sha)
        data = _apply_pack_delta(base, payload)
    else:
        raise PacketInputError(f"unsupported git pack object type {kind_id}")
    return kind, data


class _PackIndex:
    def __init__(self, index_path):
        self.index_path = index_path
        self.pack_path = index_path.with_suffix(".pack")
        if not self.pack_path.is_file():
            raise PacketInputError(f"git pack index has no pack file: {index_path}")
        try:
            data = index_path.read_bytes()
        except OSError as exc:
            raise PacketInputError(f"cannot read git pack index {index_path}: {exc}") from exc
        self.offsets = self._parse(data)

    def _parse(self, data):
        if data[:4] != PACK_INDEX_MAGIC:
            raise PacketInputError(
                f"unsupported git pack index format: {self.index_path.name}"
            )
        version = int.from_bytes(data[4:8], "big")
        if version != 2:
            raise PacketInputError(
                f"unsupported git pack index version {version}: {self.index_path.name}"
            )
        if len(data) < 8 + 256 * 4:
            raise PacketInputError(f"truncated git pack index: {self.index_path.name}")
        count = int.from_bytes(data[8 + 255 * 4 : 8 + 256 * 4], "big")
        sha_start = 8 + 256 * 4
        sha_end = sha_start + count * 20
        offsets_start = sha_end + count * 4
        offsets_end = offsets_start + count * 4
        if offsets_end > len(data):
            raise PacketInputError(f"truncated git pack index: {self.index_path.name}")
        offsets = {}
        for index in range(count):
            sha = data[sha_start + index * 20 : sha_start + (index + 1) * 20]
            value = int.from_bytes(
                data[offsets_start + index * 4 : offsets_start + (index + 1) * 4], "big"
            )
            if value & 0x80000000:
                start = offsets_end + (value & 0x7FFFFFFF) * 8
                if start + 8 > len(data):
                    raise PacketInputError(
                        f"truncated git pack index: {self.index_path.name}"
                    )
                value = int.from_bytes(data[start : start + 8], "big")
            offsets[sha] = value
        return offsets

    def read(self, sha_bytes, store):
        offset = self.offsets.get(sha_bytes)
        if offset is None:
            return None
        return _read_pack_entry(self.pack_path, offset, store)


class _GitObjectStore:
    """Minimal read-only git object store: loose objects and v2 packs."""

    def __init__(self, common_dir):
        self.object_dirs = _git_object_dirs(common_dir)
        self._packs = None
        self._cache = {}

    def _pack_indexes(self):
        if self._packs is None:
            indexes = []
            for objects in self.object_dirs:
                pack_dir = objects / "pack"
                if not pack_dir.is_dir():
                    continue
                for path in sorted(pack_dir.glob("*.idx")):
                    indexes.append(_PackIndex(path))
            self._packs = indexes
        return self._packs

    def read(self, sha):
        cached = self._cache.get(sha)
        if cached is not None:
            return cached
        sha_bytes = bytes.fromhex(sha)
        found = None
        for objects in self.object_dirs:
            path = objects / sha[:2] / sha[2:]
            if path.is_file():
                found = self._read_loose(path)
                break
        if found is None:
            for pack in self._pack_indexes():
                found = pack.read(sha_bytes, self)
                if found is not None:
                    break
        if found is None:
            raise PacketInputError(
                f"the checkout object store does not contain git object {sha}; "
                "the fixed-SHA tree cannot be verified"
            )
        kind, payload = found
        digest = hashlib.sha1(f"{kind} {len(payload)}\0".encode("ascii") + payload).hexdigest()
        if digest != sha:
            raise PacketInputError(f"git object {sha} is corrupt: content hashes to {digest}")
        self._cache[sha] = (kind, payload)
        return kind, payload

    @staticmethod
    def _read_loose(path):
        try:
            raw = zlib.decompress(path.read_bytes())
        except (OSError, zlib.error) as exc:
            raise PacketInputError(f"cannot read git loose object {path}: {exc}") from exc
        header, _, payload = raw.partition(b"\0")
        parts = header.split(b" ")
        if len(parts) != 2 or not parts[1].isdigit():
            raise PacketInputError(f"malformed git loose object header: {path}")
        if int(parts[1]) != len(payload):
            raise PacketInputError(f"truncated git loose object: {path}")
        return parts[0].decode("ascii", "replace"), payload


def read_commit_tree(store, sha):
    kind, payload = store.read(sha)
    if kind != "commit":
        raise PacketInputError(f"git object {sha} is a {kind}, expected a commit")
    for line in payload.split(b"\n"):
        if line.startswith(b"tree "):
            value = line[len(b"tree ") :].decode("ascii", "replace")
            if SHA_PATTERN.fullmatch(value):
                return value
            break
        if not line.strip():
            break
    raise PacketInputError(f"git commit {sha} does not declare a tree")


def read_tree_entries(store, tree_sha):
    entries = {}
    _walk_tree(store, tree_sha, "", entries, 0)
    return entries


def _walk_tree(store, tree_sha, prefix, entries, depth):
    if depth > GIT_MAX_TREE_DEPTH:
        raise PacketInputError(f"git tree nesting is too deep at {tree_sha}")
    kind, payload = store.read(tree_sha)
    if kind != "tree":
        raise PacketInputError(f"git object {tree_sha} is a {kind}, expected a tree")
    position = 0
    while position < len(payload):
        space = payload.find(b" ", position)
        if space < 0:
            raise PacketInputError(f"malformed git tree object {tree_sha}")
        zero = payload.find(b"\0", space + 1)
        if zero < 0 or zero + 21 > len(payload):
            raise PacketInputError(f"malformed git tree object {tree_sha}")
        mode = payload[position:space].decode("ascii", "replace")
        name = payload[space + 1 : zero].decode("utf-8", "surrogateescape")
        sha = payload[zero + 1 : zero + 21].hex()
        position = zero + 21
        path = f"{prefix}{name}"
        if mode in GIT_TREE_MODES:
            _walk_tree(store, sha, f"{path}/", entries, depth + 1)
        else:
            entries[path] = (mode, sha)


def read_index_entries(index_path):
    try:
        data = index_path.read_bytes()
    except OSError as exc:
        raise PacketInputError(f"cannot read the checkout index: {exc}") from exc
    if len(data) < 12 or data[:4] != b"DIRC":
        raise PacketInputError(f"the checkout index is not a git index file: {index_path}")
    version = int.from_bytes(data[4:8], "big")
    count = int.from_bytes(data[8:12], "big")
    if version not in (2, 3):
        raise PacketInputError(f"unsupported git index version {version}: {index_path}")
    entries = {}
    position = 12
    for _ in range(count):
        start = position
        if position + 62 > len(data):
            raise PacketInputError(f"truncated git index entry: {index_path}")
        mode = int.from_bytes(data[position + 24 : position + 28], "big")
        sha = data[position + 40 : position + 60].hex()
        flags = int.from_bytes(data[position + 60 : position + 62], "big")
        position += 62
        if version == 3 and flags & 0x4000:
            position += 2
        zero = data.find(b"\0", position)
        if zero < 0:
            raise PacketInputError(f"truncated git index entry: {index_path}")
        name = data[position:zero].decode("utf-8", "surrogateescape")
        position = zero + 1
        position += (8 - ((position - start) % 8)) % 8
        stage = (flags >> 12) & 0x03
        if stage:
            raise PacketInputError(
                f"the checkout index has unresolved conflict entries ({name}); "
                "refusing to build the packet from a conflicted checkout"
            )
        entries[name] = (format(mode, "o"), sha)
    return entries


def _scan_worktree(checkout_root, gitlink_dirs):
    files = []
    stack = [""]
    while stack:
        relative = stack.pop()
        directory = checkout_root / relative if relative else checkout_root
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            raise PacketInputError(f"cannot scan the checkout worktree: {exc}") from exc
        for entry in entries:
            path = f"{relative}/{entry.name}" if relative else entry.name
            if not relative and entry.name == ".git":
                continue
            if entry.is_symlink():
                files.append(path)
            elif entry.is_dir(follow_symlinks=False):
                if path in gitlink_dirs:
                    continue
                stack.append(path)
            elif entry.is_file(follow_symlinks=False):
                files.append(path)
    return sorted(files)


def _file_blob_sha(path, size):
    try:
        digest = hashlib.sha1(f"blob {size}\0".encode("ascii"))
        remaining = size
        with open(path, "rb") as handle:
            while remaining:
                chunk = handle.read(min(1 << 20, remaining))
                if not chunk:
                    break
                digest.update(chunk)
                remaining -= len(chunk)
    except OSError as exc:
        raise PacketInputError(f"cannot read checkout file {path}: {exc}") from exc
    if remaining:
        raise PacketInputError(f"checkout file changed while hashing: {path}")
    return digest.hexdigest()


def _ignore_pattern(pattern):
    """Translate one gitignore pattern (without a ! prefix) into a regex."""
    directory_only = pattern.endswith("/")
    if directory_only:
        pattern = pattern[:-1]
    anchored = pattern.startswith("/") or "/" in pattern
    if pattern.startswith("/"):
        pattern = pattern[1:]
    pieces = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if pattern.startswith("**", index):
                after = index + 2
                if after < len(pattern) and pattern[after] == "/":
                    pieces.append("(?:.*/)?")
                    index = after + 1
                else:
                    pieces.append(".*")
                    index = after
            else:
                pieces.append("[^/]*")
                index += 1
        elif char == "?":
            pieces.append("[^/]")
            index += 1
        elif char == "[":
            end = pattern.find("]", index + 1)
            if end < 0:
                pieces.append(re.escape(char))
                index += 1
                continue
            body = pattern[index + 1 : end]
            if body.startswith("!"):
                body = "^" + body[1:]
            elif body.startswith("^"):
                body = "\\" + body
            pieces.append("[" + body + "]")
            index = end + 1
        elif char == "\\" and index + 1 < len(pattern):
            pieces.append(re.escape(pattern[index + 1]))
            index += 2
        else:
            pieces.append(re.escape(char))
            index += 1
    body = "".join(pieces)
    if anchored:
        return re.compile("^" + body + "$"), directory_only
    return re.compile("(?:^|.*/)" + body + "$"), directory_only


class _IgnoreRule:
    __slots__ = ("base", "regex", "negated", "directory_only")

    def __init__(self, base, regex, negated, directory_only):
        self.base = base
        self.regex = regex
        self.negated = negated
        self.directory_only = directory_only

    def matches(self, path, is_dir):
        if self.directory_only and not is_dir:
            return False
        if self.base:
            prefix = self.base + "/"
            if not path.startswith(prefix):
                return False
            relative = path[len(prefix) :]
        else:
            relative = path
        return self.regex.match(relative) is not None


def _parse_ignore_rules(payload, base):
    rules = []
    for raw in payload.split(b"\n"):
        line = raw.decode("utf-8", "surrogateescape")
        if line.endswith("\r"):
            line = line[:-1]
        if not line or line.startswith("#"):
            continue
        line = line.rstrip(" ")
        if not line:
            continue
        negated = False
        if line.startswith("\\!") or line.startswith("\\#"):
            line = line[1:]
        elif line.startswith("!"):
            negated = True
            line = line[1:]
        if not line:
            continue
        regex, directory_only = _ignore_pattern(line)
        rules.append(_IgnoreRule(base, regex, negated, directory_only))
    return rules


class IgnoreRules:
    """Pure-Python subset of the checkout's gitignore rules.

    Only the checkout's own .gitignore files and the repository info/exclude
    are consulted; core.excludesFile and global excludes are not.  Rules are
    evaluated in git's precedence order and a path counts as ignored only when
    a rule positively matches it and no later rule re-includes it, so an
    unreadable rule fails towards treating the path as untracked.
    """

    def __init__(self, checkout_root, common_dir):
        self.root = checkout_root
        self._directory_cache = {}
        info_exclude = common_dir / "info" / "exclude"
        try:
            payload = info_exclude.read_bytes() if info_exclude.is_file() else b""
        except OSError:
            payload = b""
        self._root_rules = _parse_ignore_rules(payload, "") + self._dir_rules("")

    def _dir_rules(self, relative):
        rules = self._directory_cache.get(relative)
        if rules is not None:
            return rules
        path = self.root / relative / ".gitignore" if relative else self.root / ".gitignore"
        try:
            payload = path.read_bytes() if path.is_file() else b""
        except OSError:
            payload = b""
        rules = _parse_ignore_rules(payload, relative)
        self._directory_cache[relative] = rules
        return rules

    def rules_for(self, parent):
        rules = list(self._root_rules)
        if parent:
            parts = parent.split("/")
            for index in range(1, len(parts) + 1):
                rules.extend(self._dir_rules("/".join(parts[:index])))
        return rules

    def _matches(self, candidate, is_dir, parent):
        state = False
        for rule in self.rules_for(parent):
            if rule.matches(candidate, is_dir):
                state = not rule.negated
        return state

    def is_ignored(self, path, is_dir=False):
        """Return whether gitignore rules exclude this worktree path."""
        parts = path.split("/")
        for index in range(1, len(parts)):
            prefix = "/".join(parts[:index])
            if self._matches(prefix, True, "/".join(parts[: index - 1])):
                return True
        return self._matches(path, is_dir, "/".join(parts[:-1]))


def _dirty_error(target_sha, scope, dirty):
    dirty = sorted(dirty)
    preview = "；".join(f"{state} {path}" for path, state in dirty[:5])
    more = f"（另有 {len(dirty) - 5} 项）" if len(dirty) > 5 else ""
    digest = digest_text(canonical_json([[path, state] for path, state in dirty]))
    return (
        f"the checkout {scope} is not clean against the target SHA {target_sha}: "
        f"{len(dirty)} path(s) differ（{preview}{more}）；dirty digest {digest}"
    )


def verify_index_matches(git_dir, tree_entries, target_sha):
    """Fail closed unless the index content equals the target tree."""
    index_path = git_dir / "index"
    if not index_path.is_file():
        raise PacketInputError(
            f"the checkout index is missing ({index_path}); refusing to build the "
            "packet without a verifiable index"
        )
    index_entries = read_index_entries(index_path)
    dirty = []
    for path, (mode, sha) in index_entries.items():
        expected = tree_entries.get(path)
        if expected is None:
            dirty.append((path, "staged-untracked"))
        elif (mode, sha) != expected:
            # Applies to gitlinks too: a staged 160000 entry must still point at
            # the gitlink commit recorded in the target tree.
            dirty.append((path, "staged-mismatch"))
    for path, _ in tree_entries.items():
        if path not in index_entries:
            dirty.append((path, "staged-missing"))
    if dirty:
        raise PacketInputError(_dirty_error(target_sha, "index", dirty))


def verify_worktree_matches(checkout_root, tree_entries, target_sha, git_dir):
    """Fail closed unless every worktree path equals the target tree blob.

    Untracked paths are judged with git's tracked + untracked-not-ignored
    semantics: a path excluded by the checkout's own .gitignore files or
    info/exclude is not dirty, any other untracked path is.  Gitlink
    directories (submodule worktrees) are never scanned; only the index entry
    pointing at the gitlink commit is compared.
    """
    gitlink_dirs = {
        path for path, (mode, _) in tree_entries.items() if mode == GIT_LINK_MODE
    }
    ignores = IgnoreRules(checkout_root, _common_git_dir(git_dir))
    on_disk = _scan_worktree(checkout_root, gitlink_dirs)
    dirty = []
    for path in on_disk:
        if path not in tree_entries and not ignores.is_ignored(path):
            dirty.append((path, "untracked"))
    for path, (mode, sha) in tree_entries.items():
        if mode == GIT_LINK_MODE:
            continue
        full = checkout_root / path
        if mode == GIT_SYMLINK_MODE:
            if not full.is_symlink():
                dirty.append((path, "type" if full.exists() else "missing"))
                continue
            target = os.fsencode(os.readlink(full))
            actual = hashlib.sha1(b"blob %d\0" % len(target) + target).hexdigest()
            if actual != sha:
                dirty.append((path, "content"))
        elif mode in GIT_BLOB_MODES:
            if full.is_symlink() or not full.is_file():
                dirty.append((path, "type" if full.exists() or full.is_symlink() else "missing"))
                continue
            try:
                size = full.stat().st_size
            except OSError as exc:
                raise PacketInputError(f"cannot stat checkout file {full}: {exc}") from exc
            if _file_blob_sha(full, size) != sha:
                dirty.append((path, "content"))
            elif os.access(full, os.X_OK) != (mode == "100755"):
                dirty.append((path, "mode"))
        else:
            dirty.append((path, "unsupported-mode"))
    if dirty:
        raise PacketInputError(_dirty_error(target_sha, "worktree", dirty))


def verify_checkout_head(checkout_root, target_sha):
    """Fail closed unless the checkout is exactly the target commit and clean."""
    git_dir = _git_dir(checkout_root)
    common_dir = _common_git_dir(git_dir)
    head = resolve_checkout_head(checkout_root)
    if head != target_sha:
        raise PacketInputError(
            f"checkout HEAD {head} does not match the target SHA {target_sha}; "
            "refusing to build the packet from a different commit"
        )
    store = _GitObjectStore(common_dir)
    head_tree = read_commit_tree(store, head)
    target_tree = read_commit_tree(store, target_sha)
    if head_tree != target_tree:
        raise PacketInputError(
            f"checkout HEAD {head} has tree {head_tree} but the target SHA {target_sha} "
            f"declares tree {target_tree}; refusing to build the packet from a different tree"
        )
    tree_entries = read_tree_entries(store, target_tree)
    verify_index_matches(git_dir, tree_entries, target_sha)
    verify_worktree_matches(checkout_root, tree_entries, target_sha, git_dir)
    return TrustedCheckout(checkout_root, tree_entries)


def bind_receipt_to_trusted_sources(
    receipt, checkout, risk, manifest_path, checks, problems
):
    """Bind runner, manifest bytes and the risk-selected check set.

    The runner module, its version and the manifest are read from the verified
    checkout and re-hashed against the target tree, so the checkout passed via
    --checkout-root (not the checkout holding this script) is authoritative.
    """
    verification = checkout.verification()
    runner = receipt.get("runner") if isinstance(receipt.get("runner"), dict) else {}
    if runner.get("path") != VERIFY_RUNNER_REL:
        problems.append(
            "receipt runner path is not the checked-in verification entry point"
        )
    else:
        if runner.get("sha256") != checkout.sha256(VERIFY_RUNNER_REL):
            problems.append(
                "receipt runner digest does not match the checked-in verification runner"
            )
    if runner.get("version") != verification.RUNNER_VERSION:
        problems.append("receipt runner version is not the current verification runner")

    manifest = (
        receipt.get("manifest") if isinstance(receipt.get("manifest"), dict) else {}
    )
    if manifest.get("path") != VERIFY_MANIFEST_REL:
        problems.append("receipt manifest path is not the checked-in verification manifest")
        return
    if manifest_path is not None:
        try:
            payload = manifest_path.read_bytes()
        except OSError as exc:
            raise PacketInputError(
                f"the supplied verification manifest cannot be read: {exc}"
            ) from exc
    else:
        payload = checkout.blob_bytes(VERIFY_MANIFEST_REL)
    manifest_sha = hashlib.sha256(payload).hexdigest()
    if manifest.get("sha256") != manifest_sha:
        problems.append(
            "receipt manifest digest does not match the supplied manifest bytes"
        )
        return
    if checkout.blob_bytes(VERIFY_MANIFEST_REL) != payload:
        problems.append(
            "the supplied manifest does not match the verified checkout manifest"
        )
        return
    try:
        specs, parsed_sha = verification.parse_manifest(payload)
        selected = verification.select_checks(specs, risk)
    except verification.VerificationError as exc:
        problems.append("receipt manifest is not a valid trusted manifest: " + str(exc))
        return
    if parsed_sha != manifest_sha:
        problems.append("receipt manifest digest does not recompute from its bytes")
    expected = [
        (
            spec.check_id,
            spec.description,
            list(spec.command),
            spec.timeout_seconds,
            spec.max_output_bytes,
        )
        for spec in selected
    ]
    actual = []
    for check in checks:
        if not isinstance(check, dict):
            actual.append(None)
            continue
        actual.append(
            (
                check.get("id"),
                check.get("description"),
                check.get("command"),
                check.get("timeout_seconds"),
                check.get("max_output_bytes"),
            )
        )
    if actual != expected:
        problems.append(
            "receipt checks do not match the trusted manifest selection for this risk level"
        )


def load_receipt(path, checkout, sha, risk, manifest_path, problems):
    """Validate a verification receipt by recomputing it from its own checks."""
    if is_within(checkout.root, path):
        raise PacketInputError("the receipt must live outside the checkout")
    receipt = read_json(path, "receipt")
    if not isinstance(receipt, dict):
        raise PacketInputError("receipt must be a JSON object")
    verification = checkout.verification()
    try:
        verification.validate_receipt_structure(receipt)
    except verification.VerificationError as exc:
        problems.append(
            "receipt is not a structurally valid verification receipt: "
            + str(exc)
        )
    if receipt.get("risk") != risk:
        problems.append("receipt risk does not match the requested risk level")
    target = receipt.get("target") if isinstance(receipt.get("target"), dict) else {}
    post = (
        target.get("post_check")
        if isinstance(target.get("post_check"), dict)
        else {}
    )
    checks = receipt.get("checks") if isinstance(receipt.get("checks"), list) else []
    summary = (
        receipt.get("summary") if isinstance(receipt.get("summary"), dict) else {}
    )
    stored_sha = target.get("commit")
    if not isinstance(stored_sha, str) or not SHA_PATTERN.fullmatch(stored_sha):
        problems.append("receipt target.commit is not a full lowercase 40-hex SHA")
    elif stored_sha != sha:
        problems.append("receipt target.commit does not match the requested SHA")
    if target.get("clean") is not True:
        problems.append("receipt reports a dirty target")
    if post.get("clean") is not True:
        problems.append("receipt reports a dirty post-check target")
    if target.get("stable_during_run") is not True:
        problems.append("receipt target was not stable during the run")
    if receipt.get("development_mode") is not False:
        problems.append("receipt records a development-mode run")
    if receipt.get("final_gate_eligible") is not True:
        problems.append("receipt is not final-gate eligible")
    if receipt.get("overall_status") != "passed":
        problems.append("receipt overall_status is not passed")
    if not checks:
        problems.append("receipt declares no checks")
    recomputed = {status: 0 for status in CHECK_STATUSES}
    for index, check in enumerate(checks, start=1):
        if not isinstance(check, dict):
            problems.append(f"receipt check #{index} is not an object")
            continue
        status = check.get("status")
        if status not in CHECK_STATUSES:
            problems.append(f"receipt check #{index} has an invalid status")
            continue
        recomputed[status] += 1
        if status != "passed":
            problems.append(f"receipt check {check.get('id')!r} did not pass")
    for status in CHECK_STATUSES:
        if recomputed[status] != summary.get(status):
            problems.append("receipt summary does not recompute from its checks")
            break
    digest = (
        receipt.get("receipt_digest")
        if isinstance(receipt.get("receipt_digest"), dict)
        else {}
    )
    value = digest.get("value")
    if digest.get("algorithm") != "sha256":
        problems.append("receipt digest algorithm must be sha256")
    if not isinstance(value, str) or not DIGEST_PATTERN.fullmatch(value):
        problems.append("receipt digest value is not a 64-hex digest")
    else:
        body = copy.deepcopy(receipt)
        body.pop("receipt_digest", None)
        if digest_text(canonical_json(body)) != value:
            problems.append("receipt digest does not match its contents")
    bind_receipt_to_trusted_sources(
        receipt, checkout, risk, manifest_path, checks, problems
    )
    return {
        "digest": value if isinstance(value, str) else None,
        "passed": recomputed["passed"],
        "failed": recomputed["failed"],
        "timed_out": recomputed["timed_out"],
        "unavailable": recomputed["unavailable"],
        "checks_total": len(checks),
        "clean": target.get("clean"),
        "post_clean": post.get("clean"),
        "stable": target.get("stable_during_run"),
        "development_mode": receipt.get("development_mode"),
        "final_gate_eligible": receipt.get("final_gate_eligible"),
        "overall_status": receipt.get("overall_status"),
    }


def normalize_provider(provider):
    """Normalize a provider identifier before comparing model families."""
    name = str(provider or "").strip().lower()
    if name.startswith("sealed_"):
        name = name[len("sealed_") :]
    return name


def provider_family(provider):
    """Map a normalized provider identifier onto its model family."""
    name = normalize_provider(provider)
    for family, prefixes in (
        ("openai", ("openai", "azure", "chatgpt")),
        ("deepseek", ("deepseek",)),
        ("anthropic", ("anthropic", "claude")),
        ("google", ("google", "gemini")),
    ):
        if name.startswith(prefixes):
            return family
    return name.split("-")[0].split("_")[0] or "unknown"


def _author_identity_from_run(run, sha, source, problems):
    if not isinstance(run, dict):
        problems.append(f"{source} author run record is not an object")
        return None
    for field in AUTHOR_RUN_FIELDS:
        value = run.get(field)
        if not isinstance(value, str) or not value.strip() or "\n" in value:
            problems.append(f"{source} author run record has no valid {field}")
    head_sha = run.get("head_sha")
    if not isinstance(head_sha, str) or not SHA_PATTERN.fullmatch(head_sha):
        problems.append(
            f"{source} author run head_sha is not a full lowercase 40-hex SHA"
        )
    elif head_sha != sha:
        problems.append(
            f"{source} author run head_sha does not match the requested SHA"
        )
    base_sha = run.get("base_sha")
    if not isinstance(base_sha, str) or not SHA_PATTERN.fullmatch(base_sha):
        problems.append(
            f"{source} author run base_sha is not a full lowercase 40-hex SHA"
        )
    prompt_digest = run.get("prompt_digest")
    if not isinstance(prompt_digest, str) or not DIGEST_PATTERN.fullmatch(prompt_digest):
        problems.append(f"{source} author run prompt_digest is not a 64-hex digest")
    if run.get("status") != "succeeded":
        problems.append(f"{source} author run is not a succeeded run")
    identity = run.get("model_identity")
    provider = model = None
    if isinstance(identity, str):
        provider, separator, model = identity.partition("/")
        if not separator or not provider.strip() or not model.strip():
            provider = model = None
    if provider is None or model is None:
        problems.append(
            f"{source} author run model_identity must be a normalized provider/model identity"
        )
    digest = digest_text(
        canonical_json({field: run.get(field) for field in AUTHOR_RUN_FIELDS})
    )
    return {
        "source": source,
        "run_id": run.get("id"),
        "model_identity": identity,
        "provider": normalize_provider(provider) if provider else None,
        "provider_family": provider_family(provider) if provider else None,
        "model": model,
        "identity_digest": digest,
        "head_sha": head_sha,
        "base_sha": base_sha,
    }


def load_author_evidence(path, repo_root, sha, problems):
    """Load the injected DevelopmentRun author evidence bound to the target SHA."""
    if is_within(repo_root, path):
        raise PacketInputError("author identity evidence must live outside the checkout")
    evidence = read_json(path, "author identity evidence")
    if not isinstance(evidence, dict):
        raise PacketInputError("author identity evidence must be a JSON object")
    if evidence.get("schema_version") != AUTHOR_EVIDENCE_SCHEMA_VERSION:
        problems.append("author identity evidence has an unsupported schema_version")
    identity = _author_identity_from_run(
        evidence.get("run"), sha, "author evidence", problems
    )
    stored_digest = evidence.get("digest")
    if stored_digest is not None:
        if not isinstance(stored_digest, str) or not DIGEST_PATTERN.fullmatch(
            stored_digest
        ):
            problems.append("author identity evidence digest is not a 64-hex digest")
        elif identity is not None and stored_digest != identity["identity_digest"]:
            problems.append(
                "author identity evidence digest does not match its run record"
            )
    return identity


def load_author_run_record(db_path, run_id, repo_root, sha, problems):
    """Read the author identity from the control-plane run table when available."""
    if is_within(repo_root, db_path):
        raise PacketInputError("the control database must live outside the checkout")
    if not db_path.is_file():
        problems.append("the control database does not exist")
        return None
    try:
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                "SELECT * FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error as exc:
        problems.append(f"the author run record cannot be read: {exc}")
        return None
    if row is None:
        problems.append("the author run record does not exist in the control database")
        return None
    return _author_identity_from_run(
        dict(row), sha, "control-plane", problems
    )


def load_author_identity(args, repo_root, sha, problems):
    """Resolve the author identity from a trusted, target-SHA-bound source."""
    has_evidence = args.author_evidence is not None
    has_run = args.author_run_id is not None or args.author_control_db is not None
    if has_evidence and has_run:
        raise PacketInputError(
            "provide exactly one author identity source: --author-evidence or "
            "--author-run-id with --author-control-db"
        )
    if has_evidence:
        return load_author_evidence(args.author_evidence, repo_root, sha, problems)
    if has_run:
        if args.author_run_id is None or args.author_control_db is None:
            raise PacketInputError(
                "--author-run-id and --author-control-db must be provided together"
            )
        return load_author_run_record(
            args.author_control_db, args.author_run_id, repo_root, sha, problems
        )
    problems.append(
        "author identity evidence is required (--author-evidence or "
        "--author-run-id with --author-control-db)"
    )
    return None


def i2a_qualification_problem(receipt, checkout):
    """Return why the receipt is not an I2a review, or None.

    I2a proves isolation structurally instead of by vendor: the receipt must
    come from the sealed DSH composition and its recorded composition lock
    digest must equal the canonical digest pinned in the verified checkout.
    That is the same digest the sealed runner refuses to start without, so a
    receipt cannot self-assert a looser composition.
    """
    adapter = receipt.get("adapter")
    if not isinstance(adapter, dict):
        return "the receipt has no adapter identity"
    if adapter.get("name") != "dsh":
        return (
            "the receipt adapter is not the sealed DSH composition; "
            "a cross-vendor review is not R2 evidence"
        )
    lock = adapter.get("composition_lock_sha256")
    if not isinstance(lock, str) or not DIGEST_PATTERN.fullmatch(lock):
        return "the receipt has no composition lock digest"
    try:
        contract = checkout.read_json(
            REVIEW_COMPOSITION_CONTRACT_REL, "DSH composition contract"
        )
    except PacketInputError as exc:
        return f"the sealed composition contract is unreadable ({exc})"
    canonical = None
    if isinstance(contract, dict):
        canonical = contract.get("canonical_composition_sha256")
    if not isinstance(canonical, str) or not DIGEST_PATTERN.fullmatch(canonical):
        return "the sealed composition contract has no canonical composition digest"
    if lock != canonical:
        return "the receipt composition lock is not the pinned canonical composition"
    pinned = (
        ("provider", contract.get("provider")),
        ("model", contract.get("model")),
        ("reasoning_effort", contract.get("reasoning_effort")),
        ("tool_version", contract.get("dsh_version")),
    )
    for name, expected in pinned:
        if adapter.get(name) != expected:
            return f"the receipt adapter {name} does not match the pinned composition"
    expected_binary = contract.get("dsh_sha256")
    if not isinstance(expected_binary, str) or not DIGEST_PATTERN.fullmatch(
        expected_binary
    ):
        return "the sealed composition contract records no binary digest"
    binary = adapter.get("executable_sha256")
    if not isinstance(binary, str) or not DIGEST_PATTERN.fullmatch(binary):
        return "the receipt has no reviewer executable digest"
    if binary != expected_binary:
        return "the receipt executable is not the pinned DSH build"
    return None


def check_review_strength(tier, risk, problems, basis=""):
    """Require at least the tier the risk level mandates."""
    required = REQUIRED_REVIEW[risk]
    if TIER_RANK[tier] < TIER_RANK[required]:
        problems.append(
            f"review tier {tier} is weaker than the required {required} for "
            f"{risk}: {basis}"
        )


def review_tier(receipt, required, checkout):
    """Derive the Review tier a sealed receipt can count for.

    For R0/R1 the sealed review is taken as-is (I1).  For R2 and above the
    receipt must qualify as I2a; an unqualified composition still counts as
    I1, which the strength check then rejects for R2.
    """
    if TIER_RANK[required] < TIER_RANK["I2"]:
        return (
            "I1",
            "isolated-context sealed review; no agent qualification is required "
            "for this risk level",
        )
    problem = i2a_qualification_problem(receipt, checkout)
    if problem is None:
        return (
            "I2a",
            "isolated same-family DSH composition under the pinned sealed lock",
        )
    return "I1", f"unqualified for I2a ({problem})"


def load_review(
    receipt_path,
    report_path,
    checkout,
    risk,
    sha,
    comparison,
    author_identity,
    problems,
):
    """Validate a sealed Review receipt and its report, then derive its tier."""
    if receipt_path is None or report_path is None:
        raise PacketInputError("a sealed Review needs both a receipt and a report")
    for path, label in ((receipt_path, "review receipt"), (report_path, "review report")):
        if is_within(checkout.root, path):
            raise PacketInputError(f"the {label} must live outside the checkout")
    receipt = read_json(receipt_path, "review receipt")
    if not isinstance(receipt, dict):
        raise PacketInputError("review receipt must be a JSON object")
    reviewer = checkout.reviewer()
    try:
        reviewer.validate_receipt(receipt)
    except reviewer.OutputError as exc:
        problems.append(
            "review receipt is not a complete sealed-reviewer receipt: " + str(exc)
        )
        return None
    try:
        report_bytes = report_path.read_bytes()
    except OSError as exc:
        raise PacketInputError(f"review report cannot be read: {exc}") from exc
    try:
        report = json.loads(report_bytes)
    except json.JSONDecodeError as exc:
        raise PacketInputError(f"review report is not valid JSON: {exc}") from exc
    try:
        reviewer.validate_model_output(report)
    except reviewer.OutputError as exc:
        problems.append("review report is not a valid reviewer output: " + str(exc))
        return None

    target = receipt.get("target") if isinstance(receipt.get("target"), dict) else {}
    head_sha = target.get("head_sha")
    if not isinstance(head_sha, str) or not SHA_PATTERN.fullmatch(head_sha):
        problems.append("review target SHA is not a full lowercase 40-hex SHA")
    elif head_sha != sha:
        problems.append("review target SHA does not match the requested SHA")
    for name in ("base_sha", "merge_base_sha"):
        value = target.get(name)
        if not isinstance(value, str) or not SHA_PATTERN.fullmatch(value):
            problems.append(f"review target.{name} is not a full lowercase 40-hex SHA")
        elif value != comparison[name]:
            problems.append(
                f"review target.{name} does not match the supplied comparison"
            )
    if target.get("complete_comparison") is not True:
        problems.append("review did not compare the complete target diff")
    changed_files = target.get("changed_files")
    changed_files_digest = None
    if (
        not isinstance(changed_files, list)
        or not changed_files
        or any(not isinstance(item, str) or not item for item in changed_files)
    ):
        problems.append("review receipt records no changed files")
    else:
        sorted_files = sorted(changed_files)
        if sorted_files != sorted(comparison["changed_files"]):
            problems.append(
                "review changed files do not match the supplied changed-files set"
            )
        changed_files_digest = digest_text(canonical_json(sorted_files))
    if receipt.get("risk") != risk:
        problems.append("review receipt risk does not match the declared risk level")
    if receipt.get("status") != "completed":
        problems.append("review receipt status is not completed")
    run_id = receipt.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        problems.append("review receipt has no run id")

    runner = receipt.get("runner") if isinstance(receipt.get("runner"), dict) else {}
    input_section = (
        receipt.get("input") if isinstance(receipt.get("input"), dict) else {}
    )
    checkout_contract = REVIEW_CONTRACT_REL + "/"
    if runner.get("sha256") != checkout.sha256(REVIEW_RUNNER_REL):
        problems.append(
            "review receipt was not produced by the checked-in sealed Review runner"
        )
    for name, path, label in (
        (
            "request_schema_sha256",
            checkout_contract + "request_schema.json",
            "request schema",
        ),
        (
            "receipt_schema_sha256",
            checkout_contract + "receipt_schema.json",
            "receipt schema",
        ),
    ):
        if runner.get(name) != checkout.sha256(path):
            problems.append(
                f"review receipt {label} digest does not match the verified checkout"
            )
    if input_section.get("output_schema_sha256") != checkout.sha256(
        checkout_contract + "output_schema.json"
    ):
        problems.append(
            "review receipt output schema digest does not match the verified checkout"
        )
    if input_section.get("role_sha256") != checkout.sha256(REVIEW_ROLE_REL):
        problems.append(
            "review receipt role digest does not match the verified checkout"
        )

    result = receipt.get("result") if isinstance(receipt.get("result"), dict) else {}
    stored_report_sha = result.get("report_sha256")
    if result.get("report_written") is not True:
        problems.append("review receipt records no delivered report")
    if not isinstance(stored_report_sha, str) or not DIGEST_PATTERN.fullmatch(
        stored_report_sha
    ):
        problems.append("review report digest is not a 64-hex digest")
    elif stored_report_sha != hashlib.sha256(report_bytes).hexdigest():
        problems.append("review report digest does not match the delivered report bytes")
    report_length = result.get("report_bytes")
    if (
        not isinstance(report_length, int)
        or isinstance(report_length, bool)
        or report_length != len(report_bytes)
    ):
        problems.append("review report byte count does not match the delivered report")
    verdict = report.get("verdict")
    if result.get("verdict") != verdict:
        problems.append("review receipt verdict does not match the review report")
    findings = report.get("findings")
    if not isinstance(findings, list):
        problems.append("review report has no findings list")
        findings = []

    adapter = receipt.get("adapter") if isinstance(receipt.get("adapter"), dict) else {}
    reviewer_provider = normalize_provider(adapter.get("provider"))
    reviewer_model = adapter.get("model")
    reviewer_family = provider_family(reviewer_provider)
    if author_identity is None:
        problems.append(
            "review independence cannot be verified without trusted author identity"
        )
        author_family = None
    else:
        # Under I2a the reviewer is deliberately same-family: independence is
        # the isolated session, the blind input and the read-only composition,
        # not a different vendor.  Record the family so the packet states it.
        author_family = author_identity["provider_family"]

    tier, tier_basis = review_tier(receipt, REQUIRED_REVIEW[risk], checkout)
    check_review_strength(tier, risk, problems, tier_basis)
    return {
        "source": "sealed-review",
        "tier": tier,
        "tier_basis": tier_basis,
        "verdict": verdict,
        "findings": findings,
        "run_id": run_id,
        "target_sha": head_sha,
        "report_digest": stored_report_sha,
        "runner_digest": runner.get("sha256"),
        "reviewer_model": reviewer_model,
        "reviewer_provider": reviewer_provider,
        "reviewer_family": reviewer_family,
        "author_model": author_identity["model_identity"] if author_identity else None,
        "author_provider": author_identity["provider"] if author_identity else None,
        "author_family": author_family,
        "author_run_id": author_identity["run_id"] if author_identity else None,
        "author_identity_digest": (
            author_identity["identity_digest"] if author_identity else None
        ),
        "author_source": author_identity["source"] if author_identity else None,
        "base_sha": target.get("base_sha"),
        "merge_base_sha": target.get("merge_base_sha"),
        "changed_files_digest": changed_files_digest,
        "egress": adapter.get("egress_mode"),
        "read_only": True,
        "author_independent": True,
    }


def finding_identity(finding):
    """Identity of one finding, used to detect a carried-over rerun."""
    if not isinstance(finding, dict):
        return None
    return (finding.get("file"), finding.get("line"), finding.get("title"))


def accept_review_attempts(attempts, problems):
    """Apply the ADR-013 A-plan escalation rules to one or two attempts.

    attempt 1 no_findings      -> I2a stands, one attempt
    attempt 1 findings         -> the same commit must be re-reviewed once
    findings then no_findings  -> I2a stands, carried findings are refused
    findings then findings     -> escalate to an I3 human review
    unavailable                -> neither pass nor failure: retry, then escalate
    """
    final = attempts[-1]
    verdict = final["verdict"]
    rerun = len(attempts) == MAX_REVIEW_ATTEMPTS
    if rerun:
        first = attempts[0]
        if first["verdict"] != "findings":
            problems.append(
                "a second Review attempt is only allowed after the first "
                "reported findings"
            )
        if first["run_id"] == final["run_id"]:
            problems.append(
                "the two Review attempts share a run id; a rerun must be a new run"
            )
        first_ids = {
            identity
            for identity in map(finding_identity, first["findings"])
            if identity
        }
        final_ids = {
            identity
            for identity in map(finding_identity, final["findings"])
            if identity
        }
        if first_ids & final_ids:
            problems.append(
                "the second Review attempt repeated the first attempt's findings; "
                "a blind rerun must not carry them"
            )
    if verdict == "findings":
        if rerun:
            problems.append(
                "both Review attempts reported findings; this is an escalation, "
                "not an I2a pass: record an I3 human review"
            )
        else:
            problems.append(
                "the Review reported findings; the same commit must be "
                "re-reviewed once (attempt 2) before acceptance"
            )
    elif verdict == "unavailable":
        problems.append(
            "the Review was unavailable; that is neither a pass nor a failure: "
            "retry once, then escalate to an I3 human review"
        )
    record = dict(final)
    record["attempts"] = len(attempts)
    record["attempt_verdicts"] = [attempt["verdict"] for attempt in attempts]
    return record


def load_reviews(
    receipts,
    reports,
    checkout,
    risk,
    sha,
    comparison,
    author_identity,
    problems,
):
    """Load the sealed Review attempts for one commit and apply A-plan rules."""
    if len(receipts) != len(reports):
        raise PacketInputError(
            "every --review needs one --review-report, in the same order"
        )
    if not 1 <= len(receipts) <= MAX_REVIEW_ATTEMPTS:
        raise PacketInputError(
            f"a commit accepts between 1 and {MAX_REVIEW_ATTEMPTS} Review attempts"
        )
    attempts = []
    for receipt_path, report_path in zip(receipts, reports):
        attempt = load_review(
            receipt_path,
            report_path,
            checkout,
            risk,
            sha,
            comparison,
            author_identity,
            problems,
        )
        if attempt is None:
            return None
        attempts.append(attempt)
    return accept_review_attempts(attempts, problems)


def load_human_review(path, checkout, sha, comparison, risk, problems):
    """Validate a human I3 Review record anchored to the target and comparison."""
    if is_within(checkout.root, path):
        raise PacketInputError("the human review record must live outside the checkout")
    record = read_json(path, "human review record")
    if not isinstance(record, dict):
        raise PacketInputError("human review record must be a JSON object")
    if record.get("schema_version") != HUMAN_REVIEW_SCHEMA_VERSION:
        problems.append("human review record has an unsupported schema_version")
    reviewer = record.get("reviewer") if isinstance(record.get("reviewer"), dict) else {}
    name = reviewer.get("name")
    if not isinstance(name, str) or not name.strip() or "\n" in name:
        problems.append("human review record has no named reviewer")
        name = None
    role = reviewer.get("role")
    if role is not None and (
        not isinstance(role, str) or not role.strip() or "\n" in role
    ):
        problems.append("human review record has an invalid reviewer role")
        role = None
    approval_ref = record.get("approval_ref")
    if (
        not isinstance(approval_ref, str)
        or not approval_ref.strip()
        or "\n" in approval_ref
    ):
        problems.append("human review record has no stable approval_ref")
        approval_ref = None

    target = record.get("target") if isinstance(record.get("target"), dict) else {}
    head_sha = target.get("head_sha")
    if not isinstance(head_sha, str) or not SHA_PATTERN.fullmatch(head_sha):
        problems.append("human review target SHA is not a full lowercase 40-hex SHA")
    elif head_sha != sha:
        problems.append("human review target SHA does not match the requested SHA")
    for field in ("base_sha", "merge_base_sha"):
        value = target.get(field)
        if not isinstance(value, str) or not SHA_PATTERN.fullmatch(value):
            problems.append(
                f"human review target.{field} is not a full lowercase 40-hex SHA"
            )
        elif value != comparison[field]:
            problems.append(
                f"human review target.{field} does not match the supplied comparison"
            )
    if target.get("complete_comparison") is not True:
        problems.append("human review did not compare the complete target diff")
    changed_files = target.get("changed_files")
    changed_files_digest = None
    if (
        not isinstance(changed_files, list)
        or not changed_files
        or any(not isinstance(item, str) or not item for item in changed_files)
    ):
        problems.append("human review record records no changed files")
    else:
        sorted_files = sorted(changed_files)
        if sorted_files != sorted(comparison["changed_files"]):
            problems.append(
                "human review changed files do not match the supplied changed-files set"
            )
        changed_files_digest = digest_text(canonical_json(sorted_files))
    if record.get("verdict") != "no_findings":
        problems.append("human review verdict is not pass")

    check_review_strength("I3", risk, problems)
    return {
        "source": "human-review",
        "tier": "I3",
        "tier_basis": "human Review record bound to the target SHA and comparison",
        "verdict": "pass",
        "run_id": approval_ref,
        "target_sha": head_sha,
        "report_digest": None,
        "runner_digest": None,
        "reviewer_model": f"human:{name}" if name else None,
        "reviewer_provider": "human",
        "reviewer_family": "human",
        "reviewer_role": role,
        "author_model": None,
        "author_provider": None,
        "author_family": None,
        "author_run_id": None,
        "author_identity_digest": None,
        "author_source": None,
        "base_sha": target.get("base_sha"),
        "merge_base_sha": target.get("merge_base_sha"),
        "changed_files_digest": changed_files_digest,
        "egress": None,
        "read_only": True,
        "author_independent": True,
    }


def load_findings(path, sha, problems):
    data = read_json(path, "findings")
    if not isinstance(data, list):
        raise PacketInputError("findings must be a JSON array")
    seen = set()
    normalized = []
    for index, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            problems.append(f"finding #{index} is not an object")
            continue
        identifier = item.get("id")
        severity = item.get("severity")
        disposition = item.get("disposition")
        evidence = item.get("evidence_ref")
        accepted_by = item.get("accepted_by")
        approval_ref = item.get("approval_ref")
        accepted_sha = item.get("accepted_sha")
        if not isinstance(identifier, str) or not identifier.strip():
            problems.append(f"finding #{index} has no id")
            identifier = f"#{index}"
        elif identifier in seen:
            problems.append(f"duplicate finding id: {identifier}")
        else:
            seen.add(identifier)
        if severity not in SEVERITIES:
            problems.append(f"finding {identifier} has an invalid severity")
        if disposition not in DISPOSITIONS:
            problems.append(f"finding {identifier} has no valid disposition")
        if not isinstance(evidence, str) or not evidence.strip():
            problems.append(f"finding {identifier} has no evidence reference")
        if disposition == "accepted-limitation":
            if not (
                isinstance(accepted_by, str)
                and accepted_by.strip()
                and "\n" not in accepted_by
            ):
                problems.append(
                    f"finding {identifier} is accepted without a named accepting human"
                )
            if not (
                isinstance(approval_ref, str)
                and approval_ref.strip()
                and "\n" not in approval_ref
            ):
                problems.append(
                    f"finding {identifier} is accepted without stable approval evidence"
                )
            if not isinstance(accepted_sha, str) or not SHA_PATTERN.fullmatch(
                accepted_sha
            ):
                problems.append(
                    f"finding {identifier} acceptance is not bound to a target SHA"
                )
            elif accepted_sha != sha:
                problems.append(
                    f"finding {identifier} was accepted for a different SHA"
                )
        if severity in ("P0", "P1") and disposition in UNRESOLVED_DISPOSITIONS:
            problems.append(f"{severity} finding {identifier} is unresolved")
        normalized.append(
            {
                "id": identifier,
                "severity": severity,
                "disposition": disposition,
                "evidence_ref": evidence,
                "accepted_by": accepted_by,
                "approval_ref": approval_ref,
                "accepted_sha": accepted_sha,
                "note": item.get("note"),
            }
        )
    return normalized


def load_coverage(path, criteria, problems):
    data = read_json(path, "coverage")
    if not isinstance(data, dict):
        raise PacketInputError("coverage must be a JSON object")
    declared = {str(item["id"]) for item in criteria}
    for key in data:
        if key not in declared:
            problems.append(f"coverage references unknown criterion {key}")
    normalized = []
    for item in criteria:
        key = str(item["id"])
        entry = data.get(key)
        if not isinstance(entry, dict):
            problems.append(f"criterion {key} has no coverage record")
            continue
        status = entry.get("status")
        evidence = entry.get("evidence")
        if status != "met":
            problems.append(f"criterion {key} is not met (status={status!r})")
        if not isinstance(evidence, str) or not evidence.strip():
            problems.append(f"criterion {key} has no evidence reference")
        normalized.append(
            {"id": item["id"], "text": item["text"], "status": status, "evidence": evidence}
        )
    return normalized


def collect_facts(args):
    if not SHA_PATTERN.fullmatch(args.sha):
        raise PacketInputError("--sha must be a full lowercase 40-hex commit SHA")
    if args.risk not in REQUIRED_REVIEW:
        raise PacketInputError(f"unsupported risk level: {args.risk}")
    if not args.rollback.strip():
        raise PacketInputError("a rollback note is required")
    for label, value in (("--issue", args.issue), ("--work-graph", args.work_graph)):
        if not PACKET_ID_PATTERN.fullmatch(value):
            raise PacketInputError(
                f"{label} must be a stable non-empty reference such as '#29'"
            )
    explicit = args.checkout_root is not None
    root = args.checkout_root if explicit else pathlib.Path.cwd()
    checkout = verify_checkout_head(root, args.sha)
    problems = []
    issue = parse_issue_body(args.issue_body)
    if not issue["requirement"]:
        raise PacketInputError(
            "the issue body must declare a 'Parent requirement:' reference"
        )
    receipt = load_receipt(
        args.receipt,
        checkout,
        args.sha,
        args.risk,
        args.manifest,
        problems,
    )
    review = None
    comparison = None
    if args.review or args.human_review is not None:
        if args.review and args.human_review is not None:
            raise PacketInputError(
                "provide exactly one Review artifact: --review or --human-review"
            )
        if args.review and not args.review_report:
            problems.append("a sealed Review requires --review-report")
        if args.human_review is not None and args.review_report:
            problems.append("--review-report requires --review")
        if (
            args.base_sha is None
            or args.merge_base_sha is None
            or not args.changed_files
        ):
            problems.append(
                "an independent Review requires --base-sha, --merge-base-sha and "
                "--changed-files to bind the compared diff"
            )
        else:
            for name, value in (
                ("--base-sha", args.base_sha),
                ("--merge-base-sha", args.merge_base_sha),
            ):
                if not SHA_PATTERN.fullmatch(value):
                    raise PacketInputError(
                        f"{name} must be a full lowercase 40-hex commit SHA"
                    )
            if len(set(args.changed_files)) != len(args.changed_files):
                problems.append("--changed-files contains duplicate paths")
            if any(not item.strip() for item in args.changed_files):
                problems.append("--changed-files contains an empty path")
            comparison = {
                "base_sha": args.base_sha,
                "merge_base_sha": args.merge_base_sha,
                "changed_files": list(args.changed_files),
            }
        if args.human_review is not None:
            if comparison is not None:
                review = load_human_review(
                    args.human_review,
                    checkout,
                    args.sha,
                    comparison,
                    args.risk,
                    problems,
                )
        else:
            author_identity = load_author_identity(
                args, checkout.root, args.sha, problems
            )
            if (
                comparison is not None
                and args.review_report
                and author_identity is not None
            ):
                review = load_reviews(
                    args.review,
                    args.review_report,
                    checkout,
                    args.risk,
                    args.sha,
                    comparison,
                    author_identity,
                    problems,
                )
    else:
        if args.review_report:
            problems.append("--review-report requires --review")
        if REQUIRED_REVIEW[args.risk] != "I0":
            problems.append(f"a review artifact is required for {args.risk}")
    findings = load_findings(args.findings, args.sha, problems)
    coverage = load_coverage(args.coverage, issue["criteria"], problems)
    if problems:
        raise PacketValidationError(problems)
    residual = []
    for finding in findings:
        if finding["disposition"] == "fixed":
            continue
        detail = finding.get("note") or finding.get("evidence_ref")
        if finding["disposition"] == "accepted-limitation":
            detail = (
                f"{detail}; 接受人 {finding['accepted_by']};"
                f" 批准证据 {finding['approval_ref']};"
                f" 目标 SHA {finding['accepted_sha']}"
            )
        residual.append(
            {
                "source": f"finding {finding['id']} ({finding['severity']})",
                "detail": f"{DISPOSITIONS[finding['disposition']]}: {detail}",
            }
        )
    deviation = args.deviation.strip() if args.deviation else None
    if deviation:
        residual.append({"source": "deviation", "detail": deviation})
    facts = {
        "risk": args.risk,
        "required_review": REQUIRED_REVIEW[args.risk],
        "sha": args.sha,
        "requirement": issue["requirement"],
        "issue": args.issue,
        "work_graph": args.work_graph,
        "receipt": receipt,
        "review": review,
        "criteria": coverage,
        "findings": findings,
        "deviation": deviation,
        "residual_risks": residual,
        "rollback": args.rollback.strip(),
        "checkout_root": str(checkout.root),
        "checkout_root_explicit": explicit,
    }
    return facts


def finalize_packet(facts):
    """Render the packet once and bind its digest to the written Markdown bytes.

    The final Markdown text is rendered exactly once; every output sink
    (--output file, stdout, and the --json summary) is derived from that same
    buffer, so the digest cannot describe a different document than the one
    written.
    """
    sealed = dict(facts)
    sealed["packet_digest"] = PACKET_DIGEST_PLACEHOLDER
    body = render_packet(sealed)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    sealed["packet_digest"] = digest
    markdown = render_packet(sealed)
    if packet_digest_of(markdown) != digest:
        raise PacketValidationError(
            [
                "the packet digest does not recompute from the written Markdown "
                "bytes; the rendered document changed after hashing"
            ]
        )
    sealed["packet_sha256"] = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    return markdown, sealed


def packet_digest_of(markdown):
    """Recompute the packet digest from the written Markdown bytes."""
    normalized = re.sub(
        r"(Packet digest: `)[0-9a-f]{64}(`)",
        lambda match: match.group(1) + PACKET_DIGEST_PLACEHOLDER + match.group(2),
        markdown,
        count=1,
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def render_packet(facts):
    lines = ["# Acceptance Packet", ""]
    lines.append(
        f"- Requirement: {_cell(facts['requirement'])}（{_cell(facts['issue'])}）"
        f"；Work Graph: {_cell(facts['work_graph'])}"
    )
    required = facts["required_review"]
    lines.append(f"- Risk: {facts['risk']}（所需 Review: {required}）；Target SHA: `{facts['sha']}`")
    lines.append(f"- Receipt digest: `{facts['receipt']['digest']}`；Packet digest: `{facts['packet_digest']}`")
    explicit = facts.get("checkout_root_explicit")
    origin = (
        "显式 --checkout-root"
        if explicit
        else "缺省值（未提供 --checkout-root，取当前工作目录）"
    )
    lines.append(
        f"- 内容来源: 已验证 checkout `{_cell(facts.get('checkout_root'))}`（{origin}；"
        "HEAD 与 Target SHA 一致，且 tree、index 与工作树均已由纯 Python 读取 .git 对象"
        "（松散对象与 v2 packfile）逐项核对，未调用 git 子进程）。"
    )
    lines.append(
        "- 本地可信来源: verify_repo.py 模块、验证清单、Review runner/契约/schema 与 I2a 组合契约"
        "均从上述 checkout 读取，并按 target tree 中的 blob SHA-1 逐字节复核；脚本所在 checkout"
        "的同名文件不参与，且不存在回退路径。"
    )
    lines.append(
        "- dirty 判定: 工作树只按 tracked + untracked-not-ignored 语义扫描；被该 checkout 的"
        ".gitignore 或 .git/info/exclude 排除的文件不计为 untracked（仅此子集，不读取"
        " core.excludesFile/全局忽略，读取失败按未忽略处理）。"
    )
    lines.append(
        "- gitlink: index 中 mode 160000 的条目必须与 target tree 记录的 gitlink commit 一致；"
        "子模块工作树内容不参与校验（目录整体跳过，不读取其内部文件）。"
    )
    lines.append(
        "- 输出与 digest: 最终 Markdown 只渲染一次，--output 文件与 stdout 写出同一 UTF-8 缓冲，"
        "--json 摘要携带该缓冲的 packet_sha256；Packet digest 覆盖本文件全部 Markdown 字节"
        "（将上面 64 位摘要替换为 64 个 0 后计算 SHA-256）。"
    )
    lines.extend(["", "## 门禁结果", "", "| 项目 | 结果 |", "|---|---|"])
    receipt = facts["receipt"]
    lines.append(f"| overall_status | {receipt['overall_status']} |")
    lines.append(f"| passed/failed/timed_out/unavailable | {receipt['passed']} / {receipt['failed']} / {receipt['timed_out']} / {receipt['unavailable']} |")
    lines.append(f"| checks 重算 | {receipt['checks_total']} 项，全部 passed |")
    lines.append(f"| final_gate_eligible / clean / stable | {receipt['final_gate_eligible']} / {receipt['clean']} / {receipt['stable']} |")
    lines.extend(["", "## Review", ""])
    review = facts["review"]
    if review is None:
        lines.append("R0 仅要求 I0 作者 diff 自检，未提供独立 Review。")
    elif review.get("source") == "human-review":
        lines.extend([
            f"- 执行层级: {review['tier']}（{_cell(review['tier_basis'])}）；结论: pass",
            f"- 人工 Reviewer: {_cell(review['reviewer_model'])}（role {_cell(review.get('reviewer_role'))}；approval_ref {_cell(review['run_id'])}）",
            "- 独立性: 人工 Review 直接检查真实 diff，不依赖与作者同族的自动模型",
            f"- 目标 SHA: `{review['target_sha']}`",
            f"- comparison: base `{review['base_sha']}`；merge-base `{review['merge_base_sha']}`；changed-files digest `{review['changed_files_digest']}`",
        ])
    else:
        lines.extend([
            f"- 执行层级: {review['tier']}（{_cell(review['tier_basis'])}）；结论: pass",
            f"- 执行器/模型: {_cell(review['reviewer_model'])}（provider {_cell(review['reviewer_provider'])}，家族 {_cell(review['reviewer_family'])}）",
            f"- 作者身份（自报，见自报项）: {_cell(review['author_model'])}（provider {_cell(review['author_provider'])}，家族 {_cell(review['author_family'])}；"
            f"来源 {_cell(review['author_source'])}；run {_cell(review['author_run_id'])}；identity_digest `{review['author_identity_digest']}`）",
            f"- 独立性: I2a 由隔离 session、盲输入与密封只读组合保障；同族不是否决项，provider 家族仅作记录；只读: 回执 boundaries.sandbox=read-only；egress: {_cell(review['egress'])}",
            f"- run_id: {_cell(review['run_id'])}；report_digest: {review['report_digest']}",
            f"- reviewer SHA: {review['runner_digest']}；目标 SHA: `{review['target_sha']}`",
            f"- comparison: base `{review['base_sha']}`；merge-base `{review['merge_base_sha']}`；changed-files digest `{review['changed_files_digest']}`",
        ])
    lines.extend(["", "## 验收项覆盖", "", "| # | 验收项 | 状态 | 证据 |", "|---|---|---|---|"])
    for criterion in facts["criteria"]:
        lines.append(
            f"| {_cell(criterion['id'])} | {_cell(criterion['text'])} |"
            f" {_cell(criterion['status'])} | {_cell(criterion['evidence'])} |"
        )
    lines.extend(["", "## Finding 处置", ""])
    if facts["findings"]:
        lines.extend(
            [
                "| ID | 严重度 | 处置 | 证据 | 接受人 | 批准证据 | 说明 |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for finding in facts["findings"]:
            note = finding.get("note") or ""
            lines.append(
                f"| {_cell(finding['id'])} | {_cell(finding['severity'])} |"
                f" {_cell(DISPOSITIONS.get(finding['disposition'], finding['disposition']))} |"
                f" {_cell(finding['evidence_ref'])} | {_cell(finding.get('accepted_by'))} |"
                f" {_cell(finding.get('approval_ref'))} | {_cell(note)} |"
            )
    else:
        lines.append("无录入 finding。")
    lines.extend(["", "## 自报项（self-reported，需人工锚定）", ""])
    lines.append(
        "- 本 packet 只做一致性与锚定校验，不构成对下列外部事实的机器验证；"
        "真实性由人工 approval_ref 与最终验收决定。"
    )
    if review is not None and review.get("source") == "sealed-review":
        lines.append(
            "- 作者身份：来自调用方注入的 author evidence / 控制平面 run 记录"
            f"（run {_cell(review.get('author_run_id'))}），脚本只校验字段完整性与回执 adapter 的组合摘要，"
            "无法独立证明该身份真实；若被伪造，独立性结论不成立。"
        )
    lines.append(
        "- Finding 处置：fixed 为作者自报，本脚本与独立 Review 均未做回归验证；"
        "人工需核对 evidence_ref 指向的提交与测试。"
    )
    lines.append(
        "- Review 结论、验收项覆盖映射与 Issue 合同摘录由调用方提供；人工需对照原始 Issue、"
        "Review 输出与回执锚定后再签收。"
    )
    lines.extend(["", "## 偏离", ""])
    if facts["deviation"]:
        lines.append(_quoted_block(facts["deviation"]))
    else:
        lines.append("无偏离。")
    lines.extend(["", "## 剩余风险", ""])
    if facts["residual_risks"]:
        for risk in facts["residual_risks"]:
            lines.append(
                f"- {_cell(risk['source'])}：{_cell(risk['detail'])}"
            )
    else:
        lines.append("无已知残留风险。")
    lines.extend(["", "## 回滚", "", _quoted_block(facts["rollback"]), ""])
    lines.extend(["## 签收", "", "- [ ] 工程师验收：____（日期）", ""])
    return "\n".join(lines)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issue-body", required=True, type=pathlib.Path)
    parser.add_argument("--receipt", required=True, type=pathlib.Path)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--risk", required=True, choices=tuple(REQUIRED_REVIEW))
    parser.add_argument(
        "--review",
        type=pathlib.Path,
        action="append",
        metavar="RECEIPT",
        help="sealed Review receipt; repeat once per attempt (max 2)",
    )
    parser.add_argument("--human-review", type=pathlib.Path)
    parser.add_argument(
        "--review-report",
        type=pathlib.Path,
        action="append",
        metavar="REPORT",
        help="sealed Review report, paired with --review in the same order",
    )
    parser.add_argument("--base-sha")
    parser.add_argument("--merge-base-sha")
    parser.add_argument("--changed-files", nargs="+")
    parser.add_argument("--author-evidence", type=pathlib.Path)
    parser.add_argument("--author-run-id")
    parser.add_argument("--author-control-db", type=pathlib.Path)
    parser.add_argument("--findings", required=True, type=pathlib.Path)
    parser.add_argument("--coverage", required=True, type=pathlib.Path)
    parser.add_argument("--deviation")
    parser.add_argument("--rollback", required=True)
    parser.add_argument("--issue", required=True)
    parser.add_argument("--work-graph", required=True)
    parser.add_argument("--manifest", type=pathlib.Path)
    parser.add_argument(
        "--checkout-root",
        "--repo-root",
        dest="checkout_root",
        type=pathlib.Path,
        default=None,
        help=(
            "checkout to verify; every trusted source (verify_repo module, "
            "manifest, Review runner and composition contract) is read from it. "
            "Defaults to the current working directory."
        ),
    )
    parser.add_argument("--output", type=pathlib.Path)
    parser.add_argument("--json", action="store_true")
    return parser


def effective_review_tier(facts):
    if facts["review"] is not None:
        return facts["review"]["tier"]
    return "I0" if facts["risk"] == "R0" else None


def summary_of(facts):
    return {
        "status": "built",
        "sha": facts["sha"],
        "risk": facts["risk"],
        "requirement": facts["requirement"],
        "issue": facts["issue"],
        "work_graph": facts["work_graph"],
        "receipt_digest": facts["receipt"]["digest"],
        "packet_digest": facts["packet_digest"],
        "packet_sha256": facts.get("packet_sha256"),
        "checkout_root": facts.get("checkout_root"),
        "checkout_root_explicit": facts.get("checkout_root_explicit"),
        "review_tier": effective_review_tier(facts),
        "criteria": {
            "total": len(facts["criteria"]),
            "met": sum(1 for item in facts["criteria"] if item["status"] == "met"),
        },
        "findings": len(facts["findings"]),
        "residual_risks": len(facts["residual_risks"]),
    }


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        facts = collect_facts(args)
    except PacketInputError as exc:
        print(f"acceptance packet input error: {exc}", file=sys.stderr)
        return 2
    except PacketValidationError as exc:
        for problem in exc.problems:
            print(f"acceptance packet rejected: {problem}", file=sys.stderr)
        return 1
    markdown, facts = finalize_packet(facts)
    payload = markdown.encode("utf-8")
    if args.output is not None:
        args.output.write_bytes(payload)
    if args.json:
        sys.stdout.write(json.dumps(summary_of(facts), sort_keys=True) + "\n")
    else:
        # Re-emit exactly the bytes hashed above; no trailing newline is added.
        sys.stdout.write(markdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
