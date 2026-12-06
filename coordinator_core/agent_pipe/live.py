"""agent_pipe.live -- map a live agy or codex TUI (by pid or cwd) to its conversation id.

One `ps` spawn plus one `lsof` spawn per call; no scan of conversation or rollout files.
agy: the TUI holds `.../brain/<conversation-id>` open (pid-exact). codex: the TUI holds no
thread file; the managed app-server daemon holds `thread-writer-locks/<id>.lock` and the
rollout, so pid -> TUI cwd -> threads whose rollout `payload.cwd` matches (not pid-exact when
several threads share a cwd; such rows carry `ambiguous: true`).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Optional

_TIMEOUT_S = 5
_BRAIN = re.compile(r"/brain/([0-9A-Za-z][0-9A-Za-z-]{7,})(?:/|$)")
_LOCK = re.compile(r"/thread-writer-locks/([^/]+)\.lock$")
_ROLLOUT = re.compile(r"/rollout-[^/]*?-([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\.jsonl$")
_VIBE_LOCK = re.compile(r"/logs/session/active/([0-9a-fA-F-]{8,})\.lock$")


def _unsupported(reason: str) -> dict[str, Any]:
    return {"sessions": [], "unsupported": reason}


def _classify(args: str) -> Optional[str]:
    """'agy', 'codex' (TUI), 'daemon' (managed app-server), 'mistral' (vibe TUI) or
    'mistral-server' (vibe-app-server) for a ps args string, else None."""
    parts = args.split()
    if not parts:
        return None
    name = os.path.basename(parts[0])
    if name == "agy":
        return "agy"
    if name == "codex":
        if "app-server" in parts:
            return "daemon" if "--managed-daemon" in parts else None
        return "codex"
    if name in ("vibe", "vibe-rs"):
        # vibe is a python console script wrapping the vibe-rs binary; the TUI shows as vibe-rs.
        return "mistral"
    if name == "vibe-app-server":
        return "mistral-server"
    return None


def _parse_ps(text: str) -> list[tuple[int, str, str]]:
    rows = []
    for line in text.splitlines():
        fields = line.split(None, 2)
        if len(fields) < 3 or not fields[0].isdigit():
            continue
        kind = _classify(fields[2])
        if kind is None:
            continue
        if kind not in ("daemon", "mistral-server") and fields[1] in ("??", "?", "-"):
            continue
        rows.append((int(fields[0]), kind, fields[1]))
    return rows


def _parse_lsof(text: str) -> dict[int, dict[str, Any]]:
    """{pid: {"cwd": str | None, "names": [path, ...]}} from `lsof -Fpfn` output."""
    out: dict[int, dict[str, Any]] = {}
    pid: Optional[int] = None
    fd = ""
    for line in text.splitlines():
        if not line:
            continue
        tag, value = line[0], line[1:]
        if tag == "p" and value.isdigit():
            pid = int(value)
            out[pid] = {"cwd": None, "names": []}
        elif tag == "f":
            fd = value
        elif tag == "n" and pid is not None:
            if fd == "cwd":
                out[pid]["cwd"] = value
            else:
                out[pid]["names"].append(value)
    return out


def _agy_conversation(names: list[str], home: Path) -> Optional[str]:
    ids: list[str] = []
    for name in names:
        m = _BRAIN.search(name)
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
    if not ids:
        return None
    if len(ids) == 1:
        return ids[0]
    brain = home / ".gemini" / "antigravity-cli" / "brain"

    def mtime(conv: str) -> float:
        try:
            return (brain / conv).stat().st_mtime
        except OSError:
            return 0.0

    return max(ids, key=mtime)


def _codex_home(home: Path) -> Path:
    env = os.environ.get("CODEX_HOME")
    return Path(env) if env else home / ".codex"


def _rollout_cwd(path: Path) -> Optional[str]:
    try:
        with path.open("r", encoding="utf-8") as fh:
            first = fh.readline()
        payload = json.loads(first).get("payload")
    except (OSError, ValueError, AttributeError):
        return None
    cwd = payload.get("cwd") if isinstance(payload, dict) else None
    return cwd if isinstance(cwd, str) else None


def _codex_threads(daemon_names: list[str], codex_home: Path) -> dict[str, Optional[str]]:
    """{thread_id: cwd} for live threads: daemon-held locks, else the lock directory listing."""
    threads: dict[str, Optional[str]] = {}
    rollouts: dict[str, Path] = {}
    for name in daemon_names:
        m = _LOCK.search(name)
        if m and m.group(1).startswith("."):
            continue
        if m:
            threads.setdefault(m.group(1), None)
            continue
        r = _ROLLOUT.search(name)
        if r:
            rollouts[r.group(1)] = Path(name)
    if not threads:
        lock_dir = codex_home / "thread-writer-locks"
        try:
            for entry in lock_dir.iterdir():
                if entry.suffix == ".lock" and not entry.name.startswith("."):
                    threads.setdefault(entry.stem, None)
        except OSError:
            pass
    for tid in threads:
        path = rollouts.get(tid)
        if path is None:
            matches = list((codex_home / "sessions").glob(f"*/*/*/rollout-*-{tid}.jsonl"))
            path = matches[0] if matches else None
        if path is not None:
            threads[tid] = _rollout_cwd(path)
    return threads


def _vibe_conversations(names: list[str]) -> list[str]:
    """Session ids held open under ~/.vibe/logs/session/active/<id>.lock (duplicates removed)."""
    ids: list[str] = []
    for name in names:
        m = _VIBE_LOCK.search(name)
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
    return ids


def _agy_root(home: Path) -> Path:
    env = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    return Path(env) if env else home / ".gemini" / "antigravity-cli"


def _settings_home(home: Path) -> Path:
    env = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if env:
        return Path(env)
    new, legacy = home / ".agent-coordinator-settings", home / ".coordinator-claude-settings"
    return legacy if legacy.exists() and not new.exists() else new


def _lock_held(path: Path) -> bool:
    """True while another process holds the presence lock `path` (Windows byte-range lock)."""
    try:
        import msvcrt
        with path.open("r+b") as fh:
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except (ImportError, OSError, AttributeError):
        return False
    return False


def _leg_records(dirs: list[Path]) -> dict[str, dict[str, Any]]:
    """{conversation: record} from `agy-legs/*.json` under each dir; unreadable files are skipped."""
    out: dict[str, dict[str, Any]] = {}
    for d in dirs:
        try:
            entries = sorted(d.glob("*.json"))
        except OSError:
            continue
        for entry in entries:
            try:
                rec = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(rec, dict):
                out.setdefault(str(rec.get("conversation") or entry.stem), rec)
    return out


def _find_live_windows(
    pid: Optional[int], cwd: Optional[str], home: Path, held: Callable[[Path], bool]
) -> dict[str, Any]:
    """Agy sessions whose `<root>/presence/<conv>.lock` is held; pid and cwd come from the matching
    `agy-legs/<conv>.json` record (None when none). No process is spawned."""
    root = _agy_root(home)
    presence = root / "presence"
    try:
        locks = sorted(e for e in presence.iterdir() if e.suffix == ".lock" and not e.name.startswith("."))
    except OSError:
        return {"sessions": []}
    legs = _leg_records([root / "agy-legs", _settings_home(home) / "unimatrix" / "agy-legs"])
    sessions: list[dict[str, Any]] = []
    for lock in locks:
        if not held(lock):
            continue
        rec = legs.get(lock.stem, {})
        agy_pid = next((rec[k] for k in ("agy_pid", "pid")
                        if type(rec.get(k)) is int and rec[k] > 0), None)
        rec_cwd = rec.get("cwd") if isinstance(rec.get("cwd"), str) else None
        if (pid is not None and agy_pid != pid) or (cwd is not None and rec_cwd != cwd):
            continue
        sessions.append({"agent": "antigravity", "pid": agy_pid, "cwd": rec_cwd, "conversation": lock.stem})
    return {"sessions": sorted(sessions, key=lambda s: (s["pid"] or 0, s["conversation"]))}


def find_live(
    pid: Optional[int] = None,
    cwd: Optional[str] = None,
    *,
    run: Callable[..., Any] = subprocess.run,
    home: Optional[Path] = None,
    held: Callable[[Path], bool] = _lock_held,
) -> dict[str, Any]:
    """Live agy/codex TUIs matching `pid` and/or `cwd` (both None -> all), as
    `{"sessions": [{agent, pid, cwd, conversation}], "unsupported"?: reason}`.
    Never raises on a missing/failed `ps` or `lsof`: returns `unsupported` instead.
    On win32 only agy is listed, from presence locks and agy-legs records (`held` probes a lock)."""
    home = Path(home) if home is not None else Path.home()
    if sys.platform == "win32":
        return _find_live_windows(pid, cwd, home, held)
    try:
        ps = run(["ps", "-axo", "pid=,tty=,args="], capture_output=True, text=True, timeout=_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        return _unsupported(f"ps unavailable: {exc}")
    if ps.returncode != 0:
        return _unsupported(f"ps exited {ps.returncode}")
    rows = _parse_ps(ps.stdout or "")
    wanted = [(p, k) for p, k, _ in rows if k not in ("daemon", "mistral-server") and (pid is None or p == pid)]
    if not wanted:
        return {"sessions": []}
    daemon_pids = [p for p, k, _ in rows if k == "daemon"]
    server_pids = [p for p, k, _ in rows if k == "mistral-server"]
    probe = [p for p, _ in wanted]
    if any(k == "codex" for _, k in wanted):
        probe += daemon_pids
    if any(k == "mistral" for _, k in wanted):
        probe += server_pids
    try:
        lsof = run(
            ["lsof", "-p", ",".join(str(p) for p in probe), "-Fpfn"],
            capture_output=True, text=True, timeout=_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _unsupported(f"lsof unavailable: {exc}")
    files = _parse_lsof(lsof.stdout or "")
    if not files and lsof.returncode not in (0, 1):
        return _unsupported(f"lsof exited {lsof.returncode}")

    sessions: list[dict[str, Any]] = []
    codex_tuis = [(p, files.get(p, {}).get("cwd")) for p, k in wanted if k == "codex"]
    if codex_tuis:
        daemon_names = [n for d in daemon_pids for n in files.get(d, {}).get("names", [])]
        threads = _codex_threads(daemon_names, _codex_home(home))
        for tpid, tcwd in codex_tuis:
            same = [t for t, c in threads.items() if tcwd is not None and c == tcwd]
            peers = sum(1 for _, c in codex_tuis if c == tcwd)
            for tid in same:
                row = {"agent": "codex", "pid": tpid, "cwd": tcwd, "conversation": tid}
                if peers != len(same):
                    row["ambiguous"] = True
                sessions.append(row)
    for apid, kind in wanted:
        if kind != "agy":
            continue
        info = files.get(apid, {"cwd": None, "names": []})
        conv = _agy_conversation(info["names"], home)
        if conv is not None:
            sessions.append({"agent": "antigravity", "pid": apid, "cwd": info["cwd"], "conversation": conv})
    mistral_tuis = [(p, k) for p, k in wanted if k == "mistral"]
    if mistral_tuis:
        tty_by_pid = {p: t for p, _, t in rows}
        # The TUI itself usually holds only a log file; its vibe-app-server child holds the
        # active/<sid>.lock. Pair TUI -> server by shared tty; with one global lock, use it.
        server_locks = {p: _vibe_conversations(files.get(p, {}).get("names", [])) for p in server_pids}
        own_locks = {p: _vibe_conversations(files.get(p, {}).get("names", [])) for p, _ in mistral_tuis}
        global_ids = sorted({c for ids in server_locks.values() for c in ids}
                            | {c for ids in own_locks.values() for c in ids})
        for tpid, _ in mistral_tuis:
            info = files.get(tpid, {"cwd": None, "names": []})
            ids = own_locks[tpid]
            paired = bool(ids)
            if not ids:
                tty = tty_by_pid.get(tpid)
                ids = sorted({c for p in server_pids
                              if tty not in (None, "?", "-") and tty_by_pid.get(p) == tty
                              for c in server_locks[p]})
                paired = bool(ids)
            if not ids:
                ids = list(global_ids)
            if not ids:
                continue  # fail safe: no lock observed, do not guess
            for conv in ids:
                row: dict[str, Any] = {"agent": "mistral", "pid": tpid, "cwd": info["cwd"], "conversation": conv}
                if len(ids) > 1 or not paired:
                    row["ambiguous"] = True
                sessions.append(row)
    if cwd is not None:
        sessions = [s for s in sessions if s["cwd"] == cwd]
    return {"sessions": sorted(sessions, key=lambda s: (s["pid"], s["conversation"]))}
