"""Warm-base discovery and delta planning for a diff-scaled klabauter publish.

The destination's own history records the source head and transform signature of the last
complete round (publish trailers). A round is warm only when that record is intact and nothing
that changes transform output moved since; otherwise it is cold with a named reason. Everything
here reads git objects in process: zero spawns.
"""

from __future__ import annotations

import functools
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple, Union

from coordinator_core.git.git_dir import resolve_git_common_dir, resolve_git_dir
from coordinator_core.git.git_objects import read_object
from coordinator_core.git.git_state import (
    _parse_tree_entries,
    diff_commit_trees,
    head_sha,
    parse_publish_trailers,
    read_commit,
)
from percolate.round_derived import EXPECTED_MANIFEST_REL, blob_sha, is_peer_merge_derived

TRANSFORM_RULE_PATHS: Tuple[str, ...] = (
    "setup/percolate-hooks/",
    "setup/publish-targets.portable",
    "setup/publish-allowlist-declarations.yaml",
    "coordinator/bin/publish.py",
    "coordinator/lib/percolate/",
    "coordinator_core/percolate/",
    "coordinator_core/ops/percolate_run.py",
)
TRANSFORM_RULE_BASENAMES: FrozenSet[str] = frozenset({".percolate-ignore"})

_TREE = 0o40000


@dataclass(frozen=True)
class PublishBase:
    dest_commit: str
    source_head: str
    signature: str


@dataclass(frozen=True)
class ColdReason:
    """`code` is one of: no-stamp, foreign-commit, partial-round, object-unreadable,
    base-bytes-differ, signature-changed, rule-path-changed, multi-source-toplevel,
    sync-module-lacks-only-paths, requested."""

    code: str
    detail: str


@dataclass(frozen=True)
class WarmPlan:
    base: PublishBase
    changed: Mapping[str, FrozenSet[str]]
    deleted: Mapping[str, FrozenSet[str]]


def find_publish_base(dest_repo_root: Path) -> Union[PublishBase, ColdReason]:
    """Classify destination HEAD alone: a commit with source-head and signature trailers is the
    base; a round-only commit is `partial-round`; any other commit is `foreign-commit`."""
    sha = head_sha(dest_repo_root)
    if sha is None:
        return ColdReason("no-stamp", "destination has no HEAD")
    info = read_commit(dest_repo_root, sha)
    if info is None:
        return ColdReason("object-unreadable", sha[:12])
    t = parse_publish_trailers(info.message)
    if t.source_head and t.signature:
        differs = _base_bytes_differ(dest_repo_root, info.tree)
        if differs is not None:
            return differs
        return PublishBase(sha, t.source_head, t.signature)
    if t.round_id:
        return ColdReason("partial-round", sha[:12])
    subject = info.message.strip().split("\n", 1)[0]
    return ColdReason("foreign-commit", f"{sha[:12]} {subject}")


def _tree_blob_shas(common: Path, tree_sha: str) -> Optional[Dict[str, str]]:
    """Every non-tree entry of `tree_sha` as `{path: sha}`; None when an object is unreadable."""
    out: Dict[str, str] = {}
    stack = [("", tree_sha)]
    while stack:
        prefix, sha = stack.pop()
        obj = read_object(common, sha)
        entries = _parse_tree_entries(obj[1]) if obj is not None and obj[0] == "tree" else None
        if entries is None:
            return None
        for name, (mode, entry_sha) in entries.items():
            if mode == _TREE:
                stack.append((f"{prefix}{name}/", entry_sha))
            else:
                out[f"{prefix}{name}"] = entry_sha
    return out


_AUTO_NONPRINTABLE = bytes([*range(1, 8), 11, *range(14, 27), *range(28, 32), 127])
_LONE_CR_RE = re.compile(rb"\r(?!\n)")
_LF_TO_CRLF_RE = re.compile(rb"(?<!\r)\n")
_BUILTIN_MACROS: Mapping[str, Tuple[str, ...]] = {"binary": ("-diff", "-merge", "-text")}


def _auto_looks_binary(data: bytes) -> bool:
    if b"\x00" in data or _LONE_CR_RE.search(data):
        return True
    nonprintable = len(data) - len(data.translate(None, _AUTO_NONPRINTABLE))
    if data.endswith(b"\x1a"):
        nonprintable -= 1
    printable = len(data) - nonprintable - data.count(b"\n") - data.count(b"\r")
    return (printable >> 7) < nonprintable


@functools.lru_cache(maxsize=512)
def _compile_attr_pattern(pattern: str, anchored: bool) -> re.Pattern[str]:
    pat = pattern.lstrip("/") if anchored else pattern
    out: List[str] = [r"\A"]
    i = 0
    n = len(pat)
    while i < n:
        if anchored and pat[i:] == "**":
            out.append(".*")
            break
        if anchored and pat[i : i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
            continue
        if anchored and pat[i : i + 2] == "**":
            out.append(".*")
            i += 2
            continue
        ch = pat[i]
        if ch == "*":
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "\\" and i + 1 < n:
            out.append(re.escape(pat[i + 1]))
            i += 2
        elif ch == "[":
            j = i + 1
            if j < n and pat[j] in ("!", "^"):
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape("["))
                i += 1
            else:
                body = pat[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append(r"\Z")
    try:
        return re.compile("".join(out), re.DOTALL)
    except re.error:
        return re.compile(r"\A" + re.escape(pat) + r"\Z", re.DOTALL)


def _attr_pattern_matches(pattern: str, rel_to_attrs_dir: str) -> bool:
    if not pattern or pattern.endswith("/"):
        return False
    anchored = "/" in pattern
    target = rel_to_attrs_dir if anchored else rel_to_attrs_dir.rpartition("/")[2]
    return bool(_compile_attr_pattern(pattern, anchored).match(target))


def _parse_attr_lines(raw: Optional[bytes]) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
    if raw is None:
        return ()
    text = raw.decode("utf-8", errors="replace")
    parsed: List[Tuple[str, Tuple[str, ...]]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith('"'):
            end = stripped.find('"', 1)
            if end > 0:
                pattern = stripped[1:end]
                rest = stripped[end + 1 :].split()
            else:
                parts = stripped.split()
                pattern, rest = parts[0], parts[1:]
        else:
            parts = stripped.split()
            pattern, rest = parts[0], parts[1:]
        if pattern.startswith(("\\#", "\\!")):
            pattern = pattern[1:]
        elif pattern.startswith("!") and not pattern.startswith("[attr]"):
            continue
        if pattern and rest:
            parsed.append((pattern, tuple(rest)))
    return tuple(parsed)


class GitAttributesCheckin:
    """In-process `.gitattributes` checkin normalization and `eol=crlf` smudge equivalence."""

    def __init__(
        self,
        read_attr: Callable[[str], Optional[bytes]],
        info_attributes_path: Optional[Path] = None,
    ) -> None:
        self._read_attr = read_attr
        self._info_path = info_attributes_path
        self._cache: Dict[str, Tuple[Tuple[str, Tuple[str, ...]], ...]] = {}
        self._info_lines: Optional[Tuple[Tuple[str, Tuple[str, ...]], ...]] = None

    @classmethod
    def from_tree(
        cls, repo_root: Path, common: Path, tree_shas: Mapping[str, str]
    ) -> "GitAttributesCheckin":
        """Build a resolver reading `.gitattributes` blobs from `tree_shas` plus `info/attributes`."""

        def read_from_tree(attr_rel: str) -> Optional[bytes]:
            sha = tree_shas.get(attr_rel)
            if sha is None:
                return None
            obj = read_object(common, sha)
            return obj[1] if obj is not None and obj[0] == "blob" else None

        return cls(read_from_tree, resolve_git_dir(repo_root) / "info" / "attributes")

    def _load(self, attr_rel: str) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
        cached = self._cache.get(attr_rel)
        if cached is None:
            cached = _parse_attr_lines(self._read_attr(attr_rel))
            self._cache[attr_rel] = cached
        return cached

    def _load_info(self) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
        if self._info_lines is None:
            raw: Optional[bytes] = None
            if self._info_path is not None:
                try:
                    raw = self._info_path.read_bytes()
                except OSError:
                    raw = None
            self._info_lines = _parse_attr_lines(raw)
        return self._info_lines

    def resolve_pin(self, rel: str) -> Tuple[str, Optional[str]]:
        """Return `(text_state, eol)` for `rel` per gitattributes(5) shallow-to-deep + info/attributes."""
        normalized = rel.replace("\\", "/").lstrip("/")
        parts = normalized.split("/")
        dir_parts = parts[:-1]
        sources: List[Tuple[str, Tuple[Tuple[str, Tuple[str, ...]], ...]]] = []
        for depth in range(len(dir_parts) + 1):
            attr_rel = ".gitattributes" if depth == 0 else "/".join(dir_parts[:depth]) + "/.gitattributes"
            lines = self._load(attr_rel)
            if lines:
                sources.append(("/".join(parts[depth:]), lines))
        info_lines = self._load_info()
        if info_lines:
            sources.append((normalized, info_lines))

        macros: Dict[str, Tuple[str, ...]] = dict(_BUILTIN_MACROS)
        text_state = "unspecified"
        eol: Optional[str] = None
        for rel_to_dir, lines in sources:
            for pattern, tokens in lines:
                if pattern.startswith("[attr]"):
                    macros[pattern[6:]] = tokens
                    continue
                if not _attr_pattern_matches(pattern, rel_to_dir):
                    continue
                stack = list(reversed(tokens))
                seen_macros = set()
                while stack:
                    tok = stack.pop()
                    if tok in macros and tok not in seen_macros:
                        seen_macros.add(tok)
                        stack.extend(reversed(macros[tok]))
                    elif tok in ("text", "crlf"):
                        text_state = "set"
                    elif tok in ("-text", "-crlf"):
                        text_state = "unset"
                    elif tok == "text=auto":
                        text_state = "auto"
                    elif tok in ("!text", "!crlf"):
                        text_state = "unspecified"
                    elif tok in ("eol=crlf", "eol=lf"):
                        eol = tok.split("=", 1)[1]
                    elif tok in ("-eol", "!eol"):
                        eol = None
        return text_state, eol

    def checkin_bytes(self, rel: str, data: bytes) -> bytes:
        """Return `data` normalized by `.gitattributes` checkin rules (`text`, `text=auto`, `eol=*`, `-text`)."""
        if b"\r" not in data:
            return data
        text_state, eol = self.resolve_pin(rel)
        if text_state == "unset":
            return data
        if text_state == "set" or (text_state == "unspecified" and eol in ("lf", "crlf")):
            return data.replace(b"\r\n", b"\n")
        if text_state == "auto":
            return data if _auto_looks_binary(data) else data.replace(b"\r\n", b"\n")
        return data

    def is_crlf_smudged_match(
        self, rel: str, common: Path, tree_blob_sha: str, listed_sha: str
    ) -> bool:
        """True when `rel` has `eol=crlf` and smudging the LF blob at `tree_blob_sha` hashes to `listed_sha`."""
        text_state, eol = self.resolve_pin(rel)
        if text_state == "unset" or eol != "crlf":
            return False
        obj = read_object(common, tree_blob_sha)
        if obj is None or obj[0] != "blob":
            return False
        raw = obj[1]
        if text_state == "auto" and _auto_looks_binary(raw):
            return False
        return blob_sha(_LF_TO_CRLF_RE.sub(b"\r\n", raw)) == listed_sha


def _base_bytes_differ(dest_repo_root: Path, tree_sha: str) -> Optional[ColdReason]:
    """`base-bytes-differ` naming the first path where the base tree disagrees with its own
    `.coordinator/expected-manifest.json`; None when they agree or the base has no manifest.
    Round-derived paths (the manifest, the regenerated stamp files) are exempt on both sides."""
    common = resolve_git_common_dir(dest_repo_root)
    tree = _tree_blob_shas(common, tree_sha)
    if tree is None:
        return ColdReason("object-unreadable", f"tree {tree_sha[:12]}")
    manifest_sha = tree.get(EXPECTED_MANIFEST_REL)
    if manifest_sha is None:
        return None
    obj = read_object(common, manifest_sha)
    try:
        listed = json.loads(obj[1].decode("utf-8"))["paths"] if obj is not None else None
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        listed = None
    if not isinstance(listed, dict):
        return ColdReason("base-bytes-differ", f"{EXPECTED_MANIFEST_REL} unreadable")
    attrs = GitAttributesCheckin.from_tree(dest_repo_root, common, tree)
    for rel in sorted(set(listed) | set(tree)):
        if is_peer_merge_derived(rel):
            continue
        listed_sha = listed.get(rel)
        tree_blob = tree.get(rel)
        if listed_sha != tree_blob:
            if (
                listed_sha is not None
                and tree_blob is not None
                and attrs.is_crlf_smudged_match(rel, common, tree_blob, listed_sha)
            ):
                continue
            return ColdReason("base-bytes-differ", rel)
    return None


def _under(path: str, prefix: str) -> bool:
    p = prefix.strip("/")
    return not p or path == p or path.startswith(p + "/")


def _is_rule_path(path: str) -> bool:
    if path.rsplit("/", 1)[-1] in TRANSFORM_RULE_BASENAMES:
        return True
    if "tests" in path.split("/")[:-1]:
        return False
    for rule in TRANSFORM_RULE_PATHS:
        if rule.endswith("/"):
            if path.startswith(rule):
                return True
        elif path == rule:
            return True
    return False


def plan_publish_round(
    *,
    source_toplevel: Path,
    head_sha: str,
    base: Union[PublishBase, ColdReason],
    signature: str,
    row_source_prefixes: Mapping[str, Tuple[str, ...]],
) -> Union[WarmPlan, ColdReason]:
    """Warm plan: per row, changed (A/M/T) and deleted (D) source paths within its prefixes.
    A path inside several rows' prefixes lands in each of those rows."""
    if isinstance(base, ColdReason):
        return base
    if base.signature != signature:
        return ColdReason(
            "signature-changed", f"{base.signature[:12]} -> {signature[:12]}"
        )
    changes = diff_commit_trees(source_toplevel, base.source_head, head_sha)
    if changes is None:
        return ColdReason("object-unreadable", f"{base.source_head[:12]}..{head_sha[:12]}")
    for c in changes:
        if _is_rule_path(c.path):
            return ColdReason("rule-path-changed", c.path)
    changed: Dict[str, set] = {row: set() for row in row_source_prefixes}
    deleted: Dict[str, set] = {row: set() for row in row_source_prefixes}
    for c in changes:
        bucket = deleted if c.status == "D" else changed
        for row, prefixes in row_source_prefixes.items():
            if any(_under(c.path, p) for p in prefixes):
                bucket[row].add(c.path)
    return WarmPlan(
        base,
        {r: frozenset(v) for r, v in changed.items()},
        {r: frozenset(v) for r, v in deleted.items()},
    )


def _lookup(common: Path, tree_sha: str, rel: str) -> Optional[Tuple[int, str]]:
    cur = tree_sha
    parts = rel.split("/")
    for i, name in enumerate(parts):
        obj = read_object(common, cur)
        if obj is None:
            raise RuntimeError(f"publish_delta: tree {cur} on the path to {rel} unreadable")
        if obj[0] != "tree":
            return None
        entries = _parse_tree_entries(obj[1])
        entry = entries.get(name) if entries else None
        if entry is None:
            return None
        if i == len(parts) - 1:
            return entry
        if entry[0] != _TREE:
            return None
        cur = entry[1]
    return None


def materialize_paths(
    source_toplevel: Path, sha: str, paths: Iterable[str], into: Path
) -> Dict[str, int]:
    """Write each named blob of commit `sha` under `into` at its rel path; return rel -> git
    mode. Symlinks become files holding the link text. Paths absent at `sha` raise."""
    info = read_commit(source_toplevel, sha)
    if info is None:
        raise RuntimeError(f"publish_delta: commit {sha} unreadable")
    common = resolve_git_common_dir(source_toplevel)
    modes: Dict[str, int] = {}
    for rel in paths:
        entry = _lookup(common, info.tree, rel)
        if entry is None or entry[0] == _TREE:
            raise RuntimeError(f"publish_delta: {rel} is not a blob at {sha[:12]}")
        obj = read_object(common, entry[1])
        if obj is None:
            raise RuntimeError(f"publish_delta: blob {entry[1]} for {rel} unreadable")
        target = Path(into) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(obj[1])
        modes[rel] = entry[0]
    return modes


def materialize_subtree(source_toplevel: Path, sha: str, rel: str, into: Path) -> Dict[str, int]:
    """`rel` (a blob or a tree) of commit `sha` written under `into` at its rel path, nothing
    else of the commit read; return rel -> git mode for every blob written. Absent at `sha`
    raises."""
    info = read_commit(source_toplevel, sha)
    if info is None:
        raise RuntimeError(f"publish_delta: commit {sha} unreadable")
    common = resolve_git_common_dir(source_toplevel)
    entry = _lookup(common, info.tree, rel)
    if entry is None:
        raise RuntimeError(f"publish_delta: {rel} is absent at {sha[:12]}")
    if entry[0] != _TREE:
        return materialize_paths(source_toplevel, sha, [rel], into)
    modes: Dict[str, int] = {}
    stack = [(rel, entry[1])]
    while stack:
        prefix, tree_sha = stack.pop()
        obj = read_object(common, tree_sha)
        entries = _parse_tree_entries(obj[1]) if obj is not None and obj[0] == "tree" else None
        if entries is None:
            raise RuntimeError(f"publish_delta: tree {tree_sha} for {prefix} unreadable")
        for name, (mode, child) in entries.items():
            child_rel = f"{prefix}/{name}"
            if mode == _TREE:
                stack.append((child_rel, child))
                continue
            blob = read_object(common, child)
            if blob is None:
                raise RuntimeError(f"publish_delta: blob {child} for {child_rel} unreadable")
            target = Path(into) / child_rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob[1])
            modes[child_rel] = mode
    return modes
