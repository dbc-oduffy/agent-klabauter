"""muse writer: a fixed key set merged into <muse home>/settings.json, every other key kept.

apply() sets each REQUIRED key path and writes only when a value differs, atomically, under
`settings.json.lock` (O_EXCL create plus an advisory lock; a held lock skips with a note and writes
nothing). A missing file starts as {"schema_version": 1}. A file that is unreadable, not a JSON
object, or holds a non-object where a key path needs one is reported malformed and left
byte-identical. verify() lists the key paths that are missing or wrong. Works with no muse binary
on the box: the home comes from host_registry.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from coordinator_core.agent_pipe import model_tiers
from coordinator_core.install import host_registry
from coordinator_core.install.host_install_agy import HostInstallRefused
from coordinator_core.install.host_install_grok import _try_lock, _unlock
from coordinator_core.install.write_surface import StaticClause, WriteSurfaceDeclaration, WriteSurfaceEntry

SETTINGS_FILE = "settings.json"
LOCK_FILE = "settings.json.lock"

_MODEL = model_tiers.PROVIDER_TIER_MODELS["muse"]["sonnet"] or "muse-wonder-1.0"

# external-constraint: segment names are the muse 1.4.25 settings keys. "auto" is the on value of the
# two run modes. Muse has no per-role effort key: reasoning_effort is the session default and
# model_reasoning_efforts.<model> the per-model value. A key path is a segment tuple because a model
# id carries dots.
REQUIRED: tuple[tuple[tuple[str, ...], Any], ...] = (
    (("contributor_mode_enabled",), False),
    (("permissions", "schema_version"), 1),  # external-constraint: muse 1.4.25 rejects a permissions block without it
    (("permissions", "default_profile"), ":unrestricted"),
    (("local_session_messaging", "enabled"), True),
    (("run", "workflow_trigger_mode"), "auto"),
    (("run", "subagent_delegation_mode"), "auto"),
    (("reasoning_effort",), model_tiers.MUSE_EM_EFFORT),
    (("model_reasoning_efforts", _MODEL), model_tiers.MUSE_EXECUTE_EFFORT),
)

MCP_WRITTEN = "written"
MCP_CURRENT = "current"
MCP_WOULD_WRITE = "would-write"
MCP_MALFORMED = "malformed"
MCP_SKIPPED = "skipped"

_MISSING = object()


@dataclass(frozen=True)
class MuseApply:
    """Outcome of one apply(): the status, the file it targets, and human-readable notes."""

    mcp: str
    config_path: Path
    notes: tuple[str, ...] = field(default_factory=tuple)


def dotted(key_path: tuple[str, ...]) -> str:
    """A key path as the dotted name reported to the operator."""
    return ".".join(key_path)


def settings_path(
    home: Optional[Path] = None, env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None
) -> Path:
    """<muse home>/settings.json; `home` is the user home unless MUSE_HOME is set in env."""
    env = os.environ if env is None else env
    plat = platform or sys.platform
    spec = host_registry.spec("muse")
    if home is not None and not (spec.home_env and env.get(spec.home_env)):
        muse_dir = Path(home) / spec.home_default
    else:
        muse_dir = host_registry.home(spec, env, plat)
    return muse_dir / SETTINGS_FILE


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _read(path: Path, notes: list[str]) -> Optional[dict[str, Any]]:
    """The settings object ({"schema_version": 1} when absent or blank), or None (note appended)."""
    if not path.exists():
        return {"schema_version": 1}
    try:
        raw = path.read_bytes()
        if not raw.strip():
            return {"schema_version": 1}
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        notes.append(f"{path}: unreadable or not valid JSON ({exc}); left untouched")
        return None
    if not isinstance(doc, dict):
        notes.append(f"{path}: top level is not an object; left untouched")
        return None
    return doc


def _get(doc: dict[str, Any], key_path: tuple[str, ...]) -> Any:
    node: Any = doc
    for seg in key_path:
        if not isinstance(node, dict) or seg not in node:
            return _MISSING
        node = node[seg]
    return node


def _merge(doc: dict[str, Any], notes: list[str]) -> bool:
    """Set every REQUIRED key path in doc; True when a value changed, _Blocked when a parent is not an object."""
    plan: list[tuple[tuple[str, ...], Any]] = []
    for key_path, value in REQUIRED:
        node: Any = doc
        for seg in key_path[:-1]:
            if not isinstance(node, dict):
                break
            node = node.get(seg, {})
        if not isinstance(node, dict):
            notes.append(f"{dotted(key_path)}: a parent key is not an object; left untouched")
            raise _Blocked
        current = _get(doc, key_path)
        if current is _MISSING or current != value or type(current) is not type(value):
            plan.append((key_path, value))
    for key_path, value in plan:
        node = doc
        for seg in key_path[:-1]:
            node = node.setdefault(seg, {})
        node[key_path[-1]] = value
    return bool(plan)


class _Blocked(Exception):
    pass


def _render(doc: dict[str, Any]) -> bytes:
    return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def apply(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    check: bool = False,
    platform: Optional[str] = None,
) -> MuseApply:
    """Merge REQUIRED into muse's settings.json; check=True writes nothing."""
    path = settings_path(home, env, platform)
    notes: list[str] = []
    doc = _read(path, notes)
    if doc is None:
        return MuseApply(MCP_MALFORMED, path, tuple(notes))
    try:
        changed = _merge(doc, notes)
    except _Blocked:
        return MuseApply(MCP_MALFORMED, path, tuple(notes))
    if not changed:
        return MuseApply(MCP_CURRENT, path, tuple(notes))
    if check:
        return MuseApply(MCP_WOULD_WRITE, path, tuple(notes))

    from coordinator_core.install import substrate as _substrate_mod

    # Trap: muse's own state dir, outside the install territory, so the machine-mutation switch
    # must reach it before the lock is created; temp paths are allowed (tests root home in tmp_path).
    blocked = _substrate_mod._refuse_machine_mutation(str(path), what="muse settings write", check_temp_path=False)
    if blocked:
        raise HostInstallRefused(blocked)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.parent / LOCK_FILE
    created = False
    try:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR)
            created = True
        except FileExistsError:
            fd = os.open(lock, os.O_RDWR)
    except OSError as exc:
        notes.append(f"deferred: cannot take {lock} ({exc}); {SETTINGS_FILE} not written")
        return MuseApply(MCP_SKIPPED, path, tuple(notes))
    if not _try_lock(fd):
        os.close(fd)
        if created:
            lock.unlink(missing_ok=True)
        notes.append(f"deferred: {lock} is held; {SETTINGS_FILE} not written (rerun setup to retry)")
        return MuseApply(MCP_SKIPPED, path, tuple(notes))
    try:
        # Re-read under the lock: a writer that held it before us may have changed the file.
        notes_locked: list[str] = []
        doc = _read(path, notes_locked)
        if doc is None:
            return MuseApply(MCP_MALFORMED, path, tuple(notes + notes_locked))
        try:
            changed = _merge(doc, notes_locked)
        except _Blocked:
            return MuseApply(MCP_MALFORMED, path, tuple(notes + notes_locked))
        if not changed:
            return MuseApply(MCP_CURRENT, path, tuple(notes))
        data = _render(doc)
        if path.exists() and path.read_bytes() == data:
            return MuseApply(MCP_CURRENT, path, tuple(notes))
        _atomic_write(path, data)
    finally:
        _unlock(fd)
        os.close(fd)
        # Trap: unlinking a lock another process has already opened lets a third writer create a fresh
        # lock and enter alongside it; _atomic_write keeps the file whole, a lost merge is redone next run.
        if created:
            lock.unlink(missing_ok=True)
    return MuseApply(MCP_WRITTEN, path, tuple(notes))


def verify(
    home: Optional[Path] = None, env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None
) -> list[str]:
    """Dotted key paths in REQUIRED that are missing or wrong in settings.json; an unreadable file
    returns one entry naming the file."""
    path = settings_path(home, env, platform)
    notes: list[str] = []
    doc = _read(path, notes)
    if doc is None:
        return [f"{path}: unreadable or not a JSON object"]
    if not path.exists():
        return [dotted(k) for k, _ in REQUIRED]
    bad: list[str] = []
    for key_path, value in REQUIRED:
        got = _get(doc, key_path)
        if got is _MISSING or got != value or type(got) is not type(value):
            bad.append(dotted(key_path))
    return bad


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="host-install-muse",
    source_module="coordinator_core.install.host_install_muse",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(kind="file-path", path="<home>/.config/muse/settings.json", reason="apply: (under $MUSE_HOME when set) sets the REQUIRED key paths, every other key kept"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.config/muse/settings.json.lock", reason="apply: advisory lock held across the write; the file is removed after only when apply created it"),
            ),
        ),
    ),
)
