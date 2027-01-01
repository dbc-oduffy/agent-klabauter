"""Locate the Workflow `wf_` run dirs of a run (COMPUTE_ONLY, spawn-free)."""

from __future__ import annotations

import json
import os
import re
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

DEFAULT_AGENT_DESCRIPTIONS = ("commit", "halt-commit")
_PARAMS_TAIL = "terminal-commit-params.json"
_HEAD_BYTES = 8192
_RUN_STAMP = re.compile(r"\d{8}T\d{6}")
_FLOOR_MARGIN_S = 86400


def projects_root(env: Optional[dict] = None) -> Path:
    """Claude projects root: `$CLAUDE_CONFIG_DIR`, else `$CLAUDE_HOME`, else `~/.claude`, plus `projects`."""
    env = os.environ if env is None else env
    base = env.get("CLAUDE_CONFIG_DIR") or env.get("CLAUDE_HOME")
    root = Path(base) if base else Path.home() / ".claude"
    return root / "projects"


def session_dir_for(session_id: str, root: Optional[Path] = None) -> Optional[Path]:
    """`<root>/<slug>/<session_id>` for the one slug dir that holds the session; None when absent or ambiguous."""
    if not session_id or Path(session_id).name != session_id:
        return None
    root = projects_root() if root is None else Path(root)
    hits = []
    try:
        with os.scandir(root) as it:
            for entry in it:
                cand = Path(entry.path) / session_id
                if entry.is_dir() and cand.is_dir():
                    hits.append(cand)
    except OSError:
        return None
    return hits[0] if len(hits) == 1 else None


def codex_sessions_root(env: Optional[dict] = None) -> Path:
    """Codex session store: `$CODEX_HOME/sessions`, else `~/.codex/sessions`."""
    env = os.environ if env is None else env
    base = env.get("CODEX_HOME")
    return (Path(base) if base else Path.home() / ".codex") / "sessions"


def codex_session_file(session_id: str, root: Optional[Path] = None) -> Optional[Path]:
    """The one `rollout-*-<session_id>.jsonl` under the Codex session store; None when absent or ambiguous."""
    if not session_id or Path(session_id).name != session_id or any(c in session_id for c in "*?[]"):
        return None
    root = codex_sessions_root() if root is None else Path(root)
    try:
        hits = list(root.glob(f"*/*/*/rollout-*-{session_id}.jsonl"))
    except OSError:
        return None
    return hits[0] if len(hits) == 1 and hits[0].is_file() else None


def _unsettled_agent_ids(journal: Path) -> set:
    started, settled = set(), set()
    try:
        text = journal.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    for line in text.splitlines():
        if '"agentId"' not in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        agent_id = ev.get("agentId")
        kind = ev.get("type")
        if not agent_id:
            continue
        if kind == "started":
            started.add(agent_id)
        elif kind in ("result", "failed"):
            settled.add(agent_id)
    return started - settled


def _head(path: Path, nbytes: int) -> str:
    try:
        with open(path, "rb") as handle:
            return handle.read(nbytes).decode("utf-8", errors="replace")
    except OSError:
        return ""


def run_stamp(run_id: str) -> Optional[datetime]:
    """The `YYYYMMDDTHHMMSS` stamp a run id carries, read as UTC. None when it carries none."""
    m = _RUN_STAMP.search(run_id)
    if m is None:
        return None
    try:
        return datetime.strptime(m.group(0), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _run_floor(run_id: str) -> Optional[float]:
    """Epoch seconds before which no wf_ dir can belong to the run: the run id's stamp less a day
    (any timezone). None when the id carries no stamp."""
    stamp = run_stamp(run_id)
    return None if stamp is None else stamp.timestamp() - _FLOOR_MARGIN_S


def run_sessions(record_dir: Path, session_ids: Iterable[str] = ()) -> list[str]:
    """`session_ids` plus the session, submitter and drivers in `record_dir`'s run-stage.json, each once."""
    try:
        stage = json.loads((record_dir / "run-stage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stage = None
    found = list(session_ids)
    if isinstance(stage, dict):
        drivers = stage.get("driver_session_ids")
        found += [stage.get("session_id"), stage.get("submitter_session_id")]
        found += drivers if isinstance(drivers, list) else []
    return list(dict.fromkeys(s for s in found if isinstance(s, str) and s))


_UNKNOWN = "unknown"
_MAX_RECORD_BYTES = 8 << 20
_MAX_LOCAL_BYTES = 1 << 20
_MAX_REGISTRY_ENTRIES = 4096
_REGISTRY_CPU_NS = 40_000_000
_VERSION_FIELDS = ("engine_head", "source_stamp", "plugin_version")
_SHA = re.compile(r"[0-9a-fA-F]{7,40}")
_FIRE_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")


def _identity_json(path: Path | str, needle: bytes | None = None, size: int | None = None) -> dict | None:
    """None means an unrelated registry object, an empty dict means unreadable."""
    try:
        if size is not None and size > _MAX_RECORD_BYTES:
            return {}
        with open(path, "rb") as stream:
            raw = stream.read((size if size is not None else _MAX_LOCAL_BYTES) + 1)
        if (size is not None and len(raw) != size) or (size is None and len(raw) > _MAX_LOCAL_BYTES):
            return {}
        # An escaped ASCII character could hide a second matching run.
        if needle and needle not in raw and b"\\u00" not in raw and b"\x00" not in raw:
            return None if raw.lstrip().startswith(b"{") and raw.rstrip().endswith(b"}") else {}
        data = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _fire_id(value: object) -> bool:
    return isinstance(value, str) and value != _UNKNOWN and len(value) <= 128 and bool(_FIRE_ID.fullmatch(value))


def _identity_path(value: str, root: Path) -> Path:
    path = Path(value.replace("\\", "/"))
    return (root / path).resolve()


def _fire_names_run(record: dict, run_id: str, owner: Path) -> bool:
    emitted = record.get("emitted_root")
    if isinstance(emitted, dict) and emitted.get("run_id") == run_id:
        script = emitted.get("script_path")
        if isinstance(script, str) and _identity_path(script, owner) == (
            owner / "scratch" / "warp" / f"{run_id}.workflow.mjs"
        ).resolve():
            return True
    if record.get("run_id") == run_id:
        return True
    children = record.get("child_workflows")
    if not isinstance(children, list) or not children:
        return False
    expected = (owner / "scratch" / "warp" / f"{run_id}.workflow.mjs").resolve()
    return any(
        isinstance(child, str) and _identity_path(child, owner) == expected
        for child in children
    )


def _version_values(rows: list[dict]) -> dict:
    values = {}
    for key in _VERSION_FIELDS:
        found = {row.get(key, _UNKNOWN) for row in rows}
        values[key] = next(iter(found)) if len(found) == 1 else _UNKNOWN
    return values


def _observation(row: dict) -> Optional[dict]:
    stage = row.get("stage_id")
    if not isinstance(stage, str) or not stage.strip():
        return None
    observation = {"stage_id": stage, "plugin_version": _UNKNOWN}
    for key in ("engine_head", "source_stamp"):
        value = row.get(key)
        observation[key] = value if isinstance(value, str) and _SHA.fullmatch(value) else _UNKNOWN
    if isinstance(row.get("ts"), str):
        observation["ts"] = row["ts"]
    if _fire_id(row.get("fire_id")):
        observation["fire_id"] = row["fire_id"]
    return observation


def _receipt_versions(record_dir: Path, run_id: str) -> list[dict]:
    """Only the current run's own receipts establish loaded versions."""
    from coordinator_core.ops.dispatch_emit.engine_identity import RECEIPT_FILE

    observations = []
    path = record_dir / RECEIPT_FILE
    try:
        if path.is_symlink() or not path.is_file():
            return []
        with path.open("rb") as stream:
            limit = min(_MAX_RECORD_BYTES, _MAX_LOCAL_BYTES)
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            return []
        for count, line in enumerate(raw.splitlines()):
            if count >= _MAX_REGISTRY_ENTRIES:
                return []
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict) and row.get("run_id") == run_id:
                if (observation := _observation(row)) is not None:
                    observations.append(observation)
    except OSError:
        return []
    return observations


def _registry_fires(hub: Path, run_id: str, hints: set[str]) -> tuple[set[str], bool, bool]:
    """Return verified fires, history completeness and conflicting evidence about this run."""
    from coordinator_core.session_hub_path import hub_for_root

    registry = hub / "workflow-fires"
    owners: dict[str, Optional[Path]] = {}
    found: set[str] = set()
    disputed = False

    needle = run_id.encode("ascii")

    def consider(fire_id: str, path: Path | str, size: int | None = None) -> bool:
        nonlocal disputed
        try:
            if size is None:
                info = os.lstat(path)
                if not stat.S_ISREG(info.st_mode):
                    return False
                size = info.st_size
            record = _identity_json(path, needle, size)
            if record is None:
                return fire_id not in hints
            repo = record.get("repo_root")
            children = record.get("child_workflows")
            emitted = record.get("emitted_root")
            direct = record.get("run_id") == run_id or (
                isinstance(emitted, dict) and emitted.get("run_id") == run_id
            )
            if not isinstance(repo, str) or not repo or record.get("fire_id") != fire_id:
                disputed |= direct
                return False
            if children and (not isinstance(children, list) or len(children) > 128):
                disputed |= direct
                return False
            if not direct and not children:
                return fire_id not in hints
            if repo not in owners:
                owner = Path(repo.replace("\\", "/"))
                owner_hub = hub_for_root(str(owner)) if owner.is_absolute() else None
                owners[repo] = owner.resolve() if owner_hub == hub else None
            owner = owners[repo]
            if owner is None:
                return False
            if not _fire_names_run(record, run_id, owner):
                return fire_id not in hints
            script = record.get("script_path")
            if script is not None and (not isinstance(script, str) or not _identity_path(script, owner).is_relative_to(owner)):
                disputed = True
                return False
            artifact = registry / "headless" / fire_id
            for key, expected in (("artifact_dir", artifact), ("journal_path", artifact / "journal.jsonl")):
                if key in record and (
                    not isinstance(record[key], str) or _identity_path(record[key], owner) != expected.resolve()
                ):
                    disputed = True
                    return False
            found.add(fire_id)
            return True
        except (OSError, ValueError, RuntimeError):
            return False

    complete = True
    deadline = time.thread_time_ns() + _REGISTRY_CPU_NS
    try:
        if registry.is_symlink():
            return found, False, disputed
        before = registry.stat().st_mtime_ns
        for fire_id in hints:
            if not consider(fire_id, registry / f"{fire_id}.json"):
                complete = False
        recent = []
        with os.scandir(registry) as entries:
            for count, entry in enumerate(entries):
                if count >= _MAX_REGISTRY_ENTRIES or time.thread_time_ns() >= deadline:
                    complete = False
                    break
                if not entry.name.endswith(".json") or entry.name[:-5] in hints:
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    complete = False
                    continue
                if not stat.S_ISREG(info.st_mode):
                    complete = False
                    continue
                recent.append((info.st_mtime_ns, entry.name, entry.path, info.st_size))
        for _, name, path, size in sorted(recent, reverse=True):
            if time.thread_time_ns() >= deadline:
                complete = False
                break
            if not _fire_id(name[:-5]) or not consider(name[:-5], path, size):
                complete = False
        complete = complete and registry.stat().st_mtime_ns == before
    except (OSError, ValueError, RuntimeError):
        complete = False
    return found, complete, disputed


def unknown_identity() -> dict:
    """An identity with no associated evidence; safe to write on every terminal path."""
    return {"fire_id": _UNKNOWN, "fires_complete": False, "fires": [], "engine_receipts": [],
            "identity_provenance": None, **{key: _UNKNOWN for key in _VERSION_FIELDS}}


def run_identity(root: Path, record_dir: Path, run_id: str) -> dict:
    """Resolve exact run membership in the repo's shared fire registry, without launching a process."""
    from coordinator_core.session_hub_path import hub_for_root

    identity = unknown_identity()

    def direct(name: str) -> dict:
        path = record_dir / name
        return (_identity_json(path) or {}) if not path.is_symlink() and path.is_file() else {}

    stage = direct("run-stage.json")
    stage_fire = stage.get("fire_id") if stage.get("run_id", run_id) == run_id else None
    intake = direct("fire-intake.json")
    intake_fire = intake.get("fire_id") if intake.get("run_id") == run_id else None
    hints = {value for value in (stage_fire, intake_fire) if _fire_id(value)}
    hub = hub_for_root(str(root)) if (root / ".git").exists() else None
    provenance = {"run_id": run_id, "repo_scope": str((hub or root).resolve())}
    identity["identity_provenance"] = provenance
    fire_ids, complete, disputed = set(), False, False
    if hub is not None:
        fire_ids, complete, disputed = _registry_fires(hub, run_id, hints)
    identity["fires_complete"] = complete
    observations = _receipt_versions(record_dir, run_id)
    bound: dict[str, list[dict]] = {}
    for row in observations:
        if row.get("fire_id") not in fire_ids:
            row.pop("fire_id", None)
        else:
            bound.setdefault(row["fire_id"], []).append(row)
    identity["engine_receipts"] = observations
    for fire_id in sorted(fire_ids):
        identity["fires"].append({"fire_id": fire_id, **_version_values(bound.get(fire_id, []))})
    if len(fire_ids) == 1 and not disputed and (hints == fire_ids if hints else complete):
        identity["fire_id"] = next(iter(fire_ids))
    # Stage-start receipts can omit later stages. Retain individual observations
    # even when an aggregate for the whole run cannot be proven.
    return identity


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return float("-inf")


def run_dirs(session_ids: Iterable[str], run_id: str, root: Optional[Path] = None) -> list[Path]:
    """Every `wf_` dir of those sessions whose journal is not older than the run, sorted per session.

    Candidates only: a dir here may hold no agent of the run (agent_usage.own_agents decides).
    A session with no single session dir contributes nothing."""
    if not run_id or Path(run_id).name != run_id:
        return []
    floor = _run_floor(run_id)
    found: list[Path] = []
    for session_id in dict.fromkeys(s for s in session_ids if isinstance(s, str)):
        session_dir = session_dir_for(session_id, root)
        if session_dir is None:
            continue
        try:
            with os.scandir(session_dir / "subagents" / "workflows") as it:
                wf_dirs = sorted(Path(e.path) for e in it if e.name.startswith("wf_") and e.is_dir())
        except OSError:
            continue
        found.extend(wf for wf in wf_dirs if floor is None or _mtime(wf / "journal.jsonl") >= floor)
    return found


#: (wf_root, run_id, descriptions) -> the wf dir this process resolved. Process-local: a new
#: process starts empty and scans once. Re-verified on every hit, never trusted.
_FOUND: dict = {}


def _names_run(wf: Path, needle: str, agent_descriptions: tuple) -> bool:
    """True when `wf` holds an unsettled agent of a listed description whose transcript head names `needle`."""
    for agent_id in sorted(_unsettled_agent_ids(wf / "journal.jsonl")):
        if not isinstance(agent_id, str) or Path(agent_id).name != agent_id:
            continue
        try:
            meta = json.loads((wf / f"agent-{agent_id}.meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict) or meta.get("description") not in agent_descriptions:
            continue
        head = _head(wf / f"agent-{agent_id}.jsonl", _HEAD_BYTES).replace("\\\\", "/").replace("\\/", "/")
        if needle in head:
            return True
    return False


def locate_run_dir(
    session_dir: Path,
    run_id: str,
    *,
    agent_descriptions: tuple = DEFAULT_AGENT_DESCRIPTIONS,
    wf_id: Optional[str] = None,
) -> Optional[Path]:
    """The wf_ dir whose unsettled agent (journal `started`, no `result`/`failed`) has a
    `description` in agent_descriptions and a transcript head naming
    `scratch/warp/<run_id>/terminal-commit-params.json`. None when absent or ambiguous.

    A keyed lookup reads one journal and no other run's: `wf_id` (a `wf_` dir name the caller
    recorded for the run; speculative: no caller passes it yet) and, failing that, the dir this process already resolved for the run
    are each verified in place and returned or refused, never widened to a scan. Without a key
    the journal gates the reads (metas and transcripts open only for unsettled agents), and a run
    id carrying a timestamp skips, on a stat alone, every dir whose journal predates the run."""
    if not run_id or Path(run_id).name != run_id:
        return None
    needle = f"scratch/warp/{run_id}/{_PARAMS_TAIL}"
    wf_root = Path(session_dir) / "subagents" / "workflows"
    memo_key = (str(wf_root), run_id, agent_descriptions)
    if wf_id is not None:
        keyed = wf_root / wf_id if wf_id.startswith("wf_") and Path(wf_id).name == wf_id else None
        return keyed if keyed is not None and _names_run(keyed, needle, agent_descriptions) else None
    known = _FOUND.get(memo_key)
    if known is not None:
        if _names_run(known, needle, agent_descriptions):
            return known
        _FOUND.pop(memo_key, None)
    try:
        wf_dirs = [Path(e.path) for e in os.scandir(wf_root) if e.name.startswith("wf_") and e.is_dir()]
    except OSError:
        return None
    floor = _run_floor(run_id)
    matches = [
        wf for wf in wf_dirs
        if (floor is None or _mtime(wf / "journal.jsonl") >= floor) and _names_run(wf, needle, agent_descriptions)
    ]
    if len(matches) != 1:
        return None
    _FOUND[memo_key] = matches[0]
    return matches[0]
