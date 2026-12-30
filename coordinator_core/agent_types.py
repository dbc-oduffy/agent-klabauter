"""coordinator_core.agent_types -- which agent types a Claude session has loaded, and the
substitute an emitter names when the type it wanted is not usable there.

`loaded_agent_types(session_id)` reads the session transcript's `agent_listing_delta` attachment
records (newest `isInitial` listing, then later deltas); `lean_agents_available(session_id)` is
true only when every `lean-*` definition under the plugin root is loaded;
`substitute_agent_type(...)` walks a fixed chain to the first usable type. Claude-family emits
only. No subprocess; a missing or unreadable transcript answers None / False / the on-disk
fallback, never raises.
"""

from __future__ import annotations

import json
import mmap
import re
from pathlib import Path
from typing import Container, Dict, Iterable, Optional, Tuple

__all__ = ["DefinedAgentTypes", "loaded_agent_types", "lean_agents_available", "substitute_agent_type"]

_PREFIX = "coordinator:"
_LEAN = _PREFIX + "lean-"
_EXECUTOR = _PREFIX + "executor"
_NEVER = frozenset({"general-purpose", "claude"})
_NO_SUBSTITUTE = frozenset({_EXECUTOR, _PREFIX + "git-commit-agent"})
_RELAY_PAIR = {
    _PREFIX + "queue-grind-op-runner": _PREFIX + "op-relay",
    _PREFIX + "op-relay": _PREFIX + "queue-grind-op-runner",
}
_REVIEW_SUFFIXES = ("reviewer", "judge")
_MARKER = b'"attachment":{"type":"agent_listing_delta"'
_TOOLS_LINE = re.compile(r"^tools:\s*(.*)$", re.MULTILINE)

_TRANSCRIPT_MEMO_CAP = 32
_transcript_memo: Dict[Tuple[str, int, int], Optional[frozenset]] = {}


def _parse_delta(line: bytes) -> Optional[dict]:
    """The attachment of a main-thread `agent_listing_delta` line, else None."""
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict) or record.get("isSidechain"):
        return None
    attachment = record.get("attachment")
    if not isinstance(attachment, dict) or attachment.get("type") != "agent_listing_delta":
        return None
    return attachment


def _names(attachment: dict, key: str) -> frozenset:
    value = attachment.get(key)
    return frozenset(v for v in value if isinstance(v, str)) if isinstance(value, list) else frozenset()


def _line_at(buf: mmap.mmap, pos: int) -> bytes:
    start = buf.rfind(b"\n", 0, pos) + 1
    end = buf.find(b"\n", pos)
    return buf[start : end if end != -1 else len(buf)]


def _scan_transcript(path: Path) -> Optional[frozenset]:
    try:
        with path.open("rb") as handle:
            if path.stat().st_size == 0:
                return None
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as buf:
                deltas = []
                pos = len(buf)
                while True:
                    pos = buf.rfind(_MARKER, 0, pos)
                    if pos == -1:
                        return None
                    attachment = _parse_delta(_line_at(buf, pos))
                    if attachment is None:
                        continue
                    deltas.append(attachment)
                    if attachment.get("isInitial") is True:
                        break
    except (OSError, ValueError):
        return None
    loaded = set()
    for attachment in reversed(deltas):
        if attachment.get("isInitial") is True:
            loaded = set()
        loaded -= _names(attachment, "removedTypes")
        loaded |= _names(attachment, "addedTypes")
    return frozenset(loaded)


def loaded_agent_types(session_id: str, *, projects_root: Optional[Path] = None) -> Optional[frozenset]:
    """Agent types the session has loaded, from its newest transcript; None when unproven."""
    try:
        from coordinator_core.group_em.human_entry import _claude_transcript_paths

        paths = _claude_transcript_paths(session_id, projects_root)
        newest = max(paths, key=lambda p: p.stat().st_mtime_ns, default=None)
        if newest is None:
            return None
        stat = newest.stat()
    except (OSError, ValueError):
        return None
    key = (str(newest), stat.st_size, stat.st_mtime_ns)
    if key not in _transcript_memo:
        for stale in [k for k in _transcript_memo if k[0] == key[0]]:
            del _transcript_memo[stale]
        if len(_transcript_memo) >= _TRANSCRIPT_MEMO_CAP:
            _transcript_memo.clear()
        _transcript_memo[key] = _scan_transcript(newest)
    return _transcript_memo[key]


def _agents_dir(plugin_root: Optional[str]) -> Optional[Path]:
    if plugin_root is None:
        try:
            from coordinator_core.subagent_sandbox.plugin_root import resolve_plugin_root

            plugin_root = resolve_plugin_root()
        except (OSError, ValueError, RuntimeError, ImportError):
            return None
    return Path(plugin_root) / "agents" if plugin_root else None


def lean_agents_available(
    session_id: str, *, plugin_root: Optional[str] = None, projects_root: Optional[Path] = None
) -> bool:
    """True only when every `lean-*.md` under the plugin root's agents/ (at least one) is loaded."""
    directory = _agents_dir(plugin_root)
    if directory is None:
        return False
    try:
        stems = sorted(p.stem for p in directory.glob("lean-*.md"))
    except OSError:
        return False
    if not stems:
        return False
    loaded = loaded_agent_types(session_id, projects_root=projects_root)
    return loaded is not None and all(_PREFIX + stem in loaded for stem in stems)


class DefinedAgentTypes(Container):
    """The `coordinator:<stem>` types with a definition in `directory`, asked for by name; the folder is never listed."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name.startswith(_PREFIX) and (
            self._directory / f"{name[len(_PREFIX):]}.md").is_file()


def _lists_web_search(agent_type: str, plugin_root: Optional[str]) -> bool:
    directory = _agents_dir(plugin_root)
    if directory is None:
        return False
    try:
        text = (directory / f"{agent_type[len(_PREFIX):]}.md").read_text(encoding="utf-8")
    except OSError:
        return False
    head = text.split("\n---", 2)[0]
    match = _TOOLS_LINE.search(head)
    return bool(match and "WebSearch" in match.group(1))


def _chain(agent_type: str, plugin_root: Optional[str]) -> Tuple[str, ...]:
    if agent_type.startswith(_LEAN):
        if _lists_web_search(agent_type, plugin_root):
            return (_PREFIX + "spike-worker", _EXECUTOR)
        return (_EXECUTOR,)
    if agent_type in _NO_SUBSTITUTE:
        return ()
    if agent_type in _RELAY_PAIR:
        return (_RELAY_PAIR[agent_type], _EXECUTOR)
    stem = agent_type[len(_PREFIX):]
    if stem.endswith(_REVIEW_SUFFIXES) and agent_type != _PREFIX + "code-reviewer":
        return (_PREFIX + "code-reviewer", _EXECUTOR)
    return (_EXECUTOR,)


def substitute_agent_type(
    agent_type: str,
    *,
    on_disk: Container[str],
    loaded: Optional[Iterable[str]],
    plugin_root: Optional[str] = None,
) -> Optional[str]:
    """`agent_type` when usable, else the first usable type of its chain, else None.

    Usable is membership in `loaded` when known. With `loaded` None a `coordinator:lean-*` type is
    unusable and any other coordinator type must be in `on_disk`; harness types (no namespace) are
    usable. `general-purpose` and `claude` are never returned, and `enricher` is never a chain
    member. `executor` and `git-commit-agent` have no substitute."""
    known = None if loaded is None else frozenset(loaded)

    def usable(name: str) -> bool:
        if name in _NEVER:
            return False
        if known is not None:
            return name in known
        if name.startswith(_LEAN):
            return False
        return name in on_disk or not name.startswith(_PREFIX)

    if usable(agent_type):
        return agent_type
    if not agent_type.startswith(_PREFIX):
        return None
    return next((c for c in _chain(agent_type, plugin_root) if usable(c)), None)
