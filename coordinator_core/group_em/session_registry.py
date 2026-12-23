"""coordinator_core.group_em.session_registry -- shared reader for the harness session registry
(``~/.claude/sessions/*.json``).

Ported from coordinator-content-repo `coordinator/bin/lib/session_registry.py` (W2-C1,
`docs/plans/2026-09-18-doe-holds-no-scripts.md`), which that module's own docstring records was
consolidated out of `group-em-nomination.py`, `resolve-peer-address.py` and `statusline.py`, each
of which carried a near-identical copy.

Purpose: every caller that needs to know which sessions are live on this machine -- and whether a
given `pid` is one of them -- reads the same on-disk shape. Keeping one copy means a schema change
(e.g. the `sessionId`/`session_id` key drift already observed between callers) is fixed once, not
N times. `coordinator_core.group_em` already has its own liveness reader
(`coordinator_core.session.harness_registry`); this module is the ported primitive DoE's own
holder-record callers (`atomic_record`-based) key against, kept as a DIRECT port -- not folded into
`harness_registry` -- because the two read different registries by design: this module's
`registry_dir()` resolves `$CLAUDE_CONFIG_DIR` (or `~/.claude`) `/sessions`, the harness's own
per-session record directory, which is a different on-disk location and shape question than
whatever `coordinator_core.session.harness_registry` snapshots for its own callers.

NEGATIVE SPEC:

  - It caches no answer. Every `read_rows` lists the directory afresh and re-reads any file whose
    (mtime, size) moved; only the parse of an unchanged file is reused, because the harness leaves
    dead sessions' files behind and the hook path asks on every tool call.
  - It does NOT decide liveness policy beyond "is this pid a running process" -- what a dead pid
    or missing registry row MEANS to a caller (not-live, no-nomination, etc.) is the caller's call.

`find_registry_row` and `is_live` carry DoE's own negative spec unchanged by the move: a record's
own `pid` field is never a liveness signal -- a pid written by a CLI subprocess is that
subprocess's own, dead on exit -- so liveness comes ONLY from joining a record's `session_id`
against THIS registry's own published `pid` for that session, fresh on every call, never cached
at any layer.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import NamedTuple, Optional


class RegistryRow(NamedTuple):

    session_id: str
    name: str
    pid: int
    cwd: str
    status: str
    path: Optional[Path] = None
    name_source: Optional[str] = None


def registry_dir() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    root = Path(override) if override else Path.home() / ".claude"
    return root / "sessions"


def parse_row(path: Path) -> Optional[RegistryRow]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        # Trap: the harness rewrites in place without truncating, so a shorter
        # rewrite leaves a junk tail (e.g. a stray `}`) after one valid object.
        try:
            data, _ = json.JSONDecoder().raw_decode(text.lstrip())
        except ValueError:
            return None
    if not isinstance(data, dict):
        return None
    session_id = data.get("sessionId") or data.get("session_id")
    if not session_id:
        return None
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    return RegistryRow(
        session_id=str(session_id),
        name=str(data.get("name") or ""),
        pid=pid,
        cwd=str(data.get("cwd") or ""),
        status=str(data.get("status") or ""),
        path=path,
        name_source=str(data["nameSource"]) if data.get("nameSource") else None,
    )


#: `{directory: {file name: ((mtime_ns, size), row)}}`, holding the last listing only. An unreadable or
#: half-written file is never stored.
_PARSED: dict[str, dict] = {}
_PARSED_DIRS_MAX = 8


def _directory_rows(directory: Path) -> list[RegistryRow]:
    key = str(directory)
    prior = _PARSED.get(key) or {}
    kept: dict = {}
    rows: list[RegistryRow] = []
    try:
        with os.scandir(directory) as it:
            entries = sorted((e for e in it if e.name.endswith(".json")), key=lambda e: e.name)
    except OSError:
        return rows
    for entry in entries:
        try:
            st = entry.stat()
        except OSError:
            continue
        sig = (st.st_mtime_ns, st.st_size)
        hit = prior.get(entry.name)
        row = hit[1] if hit is not None and hit[0] == sig else parse_row(directory / entry.name)
        if row is not None:
            kept[entry.name] = (sig, row)
            rows.append(row)
    if key not in _PARSED and len(_PARSED) >= _PARSED_DIRS_MAX:
        _PARSED.clear()
    _PARSED[key] = kept
    return rows


def read_rows(directory: Optional[Path] = None) -> list[RegistryRow]:
    include_external = directory is None
    rows = _directory_rows(Path(directory or registry_dir()))
    if include_external:
        from coordinator_core.session import host_session_registry
        known = {row.session_id for row in rows}
        for sid, record in host_session_registry.snapshot().items():
            if sid not in known:
                rows.append(RegistryRow(sid, str(record.get("name") or ""), record["pid"], record["cwd"], ""))
    return rows


def _pid_alive_windows(pid: int) -> bool:
    """invariant: access denied (another user's pid) is doubt and reads alive, never dead."""
    from coordinator_core.ask_spool.record import win_pid_state

    state = win_pid_state(pid)
    return True if state is None else state


def _pid_alive_posix(pid: int) -> bool:
    """Signal 0 probes only and kills nothing. Trap: on Windows `os.kill(pid, 0)` calls
    TerminateProcess, so `pid_alive` routes `nt` to `_pid_alive_windows` and never here."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def pid_alive(pid) -> bool:
    """The one cross-platform liveness probe; a non-numeric or non-positive pid reads dead."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    arm = _pid_alive_windows if os.name == "nt" else _pid_alive_posix
    return arm(pid)


def find_registry_row(
    session_id: str, directory: Optional[Path] = None
) -> Optional[RegistryRow]:
    for row in read_rows(directory):
        if row.session_id == session_id:
            return row
    return None


def is_live(
    record: dict, registry_dir: Optional[Path] = None
) -> tuple[bool, Optional[RegistryRow]]:
    session_id = str(record.get("session_id") or "")
    if not session_id:
        return False, None
    row = find_registry_row(session_id, registry_dir)
    if row is None:
        return False, None
    return pid_alive(row.pid), row


def liveness_annotation(
    record: dict, registry_dir: Optional[Path] = None
) -> tuple[bool, str, str]:
    live, row = is_live(record, registry_dir)
    if live:
        return True, "live", "live"
    if row is None:
        return False, "no_registry_record", "not live (no registry record for this session)"
    return False, "pid_not_running", "not live (registry record present, process not running)"
