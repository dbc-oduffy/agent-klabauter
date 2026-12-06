"""Stop, restart and undo the coordinator's own services around the settings-home rename.

`stop_owned` runs before the rename: it stops each recognised definition (launchctl bootout,
systemctl --user stop, schtasks /End), then terminates, bounded-waits for and kills the owned pids,
and raises CutoverError if one survives (a survivor holds the old path, and a supervisor would
respawn it from the old home). Each stopped definition is journaled in `journal["agents"]` with
`"owned": True`; the definition files themselves are backed up by `_backup_all`. `start_owned` runs
after the rewrite and relaunches only through those definitions. `undo_owned` stops, lets the caller
restore the definition files, then starts from the old home.

The cutover module imports this one, so its names are imported inside the functions.
"""

from __future__ import annotations

import os
import signal
import time
from pathlib import Path
from typing import Any, Callable, Optional

TERM_WAIT_S = 10.0
KILL_WAIT_S = 5.0
TRANSIENT_WAIT_S = 30.0
POLL_S = 0.01


def _cutover() -> Any:
    from coordinator_core.install import settings_home_cutover

    return settings_home_cutover


def _pids_of(services: list) -> list:
    seen: list = []
    for s in services:
        for pid in s.pids:
            if pid not in seen:
                seen.append(pid)
    return seen


def _default_alive(ctx: Any, pids: list) -> set:
    if ctx.platform == "win32":
        r = _cutover()._spawn(ctx, ["tasklist", "/NH", "/FO", "CSV"])
        text = (r.stdout if r and r.returncode == 0 else "") or ""
        live = set()
        for line in text.splitlines():
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) > 1 and parts[1].isdigit():
                live.add(int(parts[1]))
        return live & set(pids)
    live = set()
    for pid in pids:
        try:
            os.kill(pid, 0)
            live.add(pid)
        except ProcessLookupError:
            pass
        except PermissionError:
            live.add(pid)
        except OSError:
            pass
    return live


def _alive(ctx: Any, pids: list) -> set:
    hook = ctx.hooks.get("alive")
    return set(hook(ctx, list(pids))) if hook else _default_alive(ctx, pids)


def _signal(ctx: Any, pids: list, force: bool) -> None:
    hook = ctx.hooks.get("signal")
    for pid in pids:
        if hook:
            hook(ctx, pid, "KILL" if force else "TERM")
        elif ctx.platform == "win32":
            argv = ["taskkill", "/PID", str(pid), "/T"] + (["/F"] if force else [])
            _cutover()._spawn(ctx, argv)
        else:
            try:
                os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
            except OSError:
                pass


def _wait_gone(ctx: Any, pids: list, limit: float) -> set:
    sleep: Callable = ctx.hooks.get("sleep") or time.sleep
    deadline = ctx.clock() + limit
    live = _alive(ctx, pids)
    while live and ctx.clock() < deadline:
        sleep(POLL_S)
        live = _alive(ctx, list(live))
    return live


def _stop_definition(ctx: Any, svc: Any) -> Optional[dict]:
    cut = _cutover()
    if svc.kind == "launchd":
        r = cut._spawn(ctx, ["launchctl", "bootout", f"{cut._domain(ctx)}/{svc.label}"])
        return {"kind": "launchd", "label": svc.label, "plist": svc.launch_definition,
                "booted_out": bool(r and r.returncode == 0)}
    if svc.kind == "systemd":
        unit = Path(svc.launch_definition).name
        r = cut._spawn(ctx, ["systemctl", "--user", "stop", unit])
        return {"kind": "systemd", "unit": unit,
                "booted_out": bool(r and r.returncode == 0)}
    if svc.kind == "schtask":
        r = cut._spawn(ctx, ["schtasks", "/End", "/TN", svc.launch_definition])
        return {"kind": "schtask", "task": svc.launch_definition,
                "booted_out": bool(r and r.returncode == 0)}
    return None


def stop_owned(ctx: Any, journal: dict, services: list) -> None:
    """Stop every owned service and verify its pids are gone, before the rename.

    Definitions are stopped first (so a supervisor cannot respawn), then each owned pid is
    terminated, waited on for TERM_WAIT_S, killed, waited on for KILL_WAIT_S. Transient-lifecycle pids
    are first polled for TRANSIENT_WAIT_S and only survivors join the signal path. A survivor raises
    CutoverError so apply undoes. Journal `agents` gains one entry per stopped definition
    (`"owned": True`) and one `"kind": "process"` entry per stopped pid; an entry already present is
    not repeated.
    """
    cut = _cutover()
    agents = journal["agents"]

    def key_of(a: dict) -> tuple:
        return a["kind"], a.get("label") or a.get("unit") or a.get("task")

    for svc in services:
        if svc.kind == "process":
            continue
        entry = _stop_definition(ctx, svc)
        if entry is None:
            continue
        existing = [a for a in agents if key_of(a) == key_of(entry)]
        if existing:
            for a in existing:
                a["owned"] = True
            continue
        entry["owned"] = True
        agents.append(entry)
    pids = _pids_of(services)
    for pid in pids:
        if not any(a["kind"] == "process" and a.get("pid") == pid for a in agents):
            agents.append({"kind": "process", "pid": pid, "booted_out": False, "owned": True})
    cut._save_journal(ctx, journal)
    transient = _pids_of([s for s in services if s.kind == "process" and s.lifecycle == "transient"])
    if transient:
        _wait_gone(ctx, transient, TRANSIENT_WAIT_S)
    live = _alive(ctx, pids) if pids else set()
    if live:
        _signal(ctx, sorted(live), force=False)
        live = _wait_gone(ctx, sorted(live), TERM_WAIT_S)
    if live:
        _signal(ctx, sorted(live), force=True)
        live = _wait_gone(ctx, sorted(live), KILL_WAIT_S)
    if live:
        raise cut.CutoverError(f"owned service pids survived the stop: {sorted(live)}")


def _start_entries(ctx: Any, entries: list, check_rewritten: bool) -> None:
    cut = _cutover()
    if check_rewritten:
        for a in entries:
            path = a.get("plist") if a["kind"] == "launchd" else None
            if a["kind"] == "systemd":
                path = str(Path(ctx.base) / ".config" / "systemd" / "user" / a["unit"])
            if not path:
                continue
            try:
                text = Path(path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if cut._OLD.search(text):
                raise cut.CutoverError(f"{path} still names {ctx.old}; not starting {a.get('label') or a.get('unit')}")
    if any(a["kind"] == "systemd" for a in entries):
        cut._spawn(ctx, ["systemctl", "--user", "daemon-reload"])
    for a in entries:
        if a["kind"] == "launchd":
            r = cut._spawn(ctx, ["launchctl", "bootstrap", cut._domain(ctx), a["plist"]])
            if not (r and r.returncode == 0):
                loaded = cut._spawn(ctx, ["launchctl", "print", f"{cut._domain(ctx)}/{a['label']}"])
                if not (loaded and loaded.returncode == 0):
                    raise cut.CutoverError(f"could not boot {a['label']} back in")
        elif a["kind"] == "systemd":
            r = cut._spawn(ctx, ["systemctl", "--user", "start", a["unit"]])
            if not (r and r.returncode == 0):
                raise cut.CutoverError(f"could not start {a['unit']}")
        elif a["kind"] == "schtask":
            r = cut._spawn(ctx, ["schtasks", "/Run", "/TN", a["task"]])
            if not (r and r.returncode == 0):
                raise cut.CutoverError(f"could not run scheduled task {a['task']}")


def _owned_entries(journal: dict) -> list:
    return [
        a for a in journal.get("agents", [])
        if a.get("owned") and a.get("booted_out") and a["kind"] in ("launchd", "systemd", "schtask")
    ]


def start_owned(ctx: Any, journal: dict) -> None:
    """Relaunch each journaled owned service from its rewritten definition (after `_rewrite`).

    A launchd label already loaded counts as started (`register_login_agent` may have bootstrapped
    it). A launchd plist or systemd unit that still names the old home raises CutoverError instead
    of relaunching from it. A schtask is started with `schtasks /Run`.
    """
    _start_entries(ctx, _owned_entries(journal), check_rewritten=True)


def undo_owned_stop(ctx: Any, journal: dict) -> None:
    """Stop the owned services the apply started, before the definition files are restored."""
    cut = _cutover()
    for a in _owned_entries(journal):
        if a["kind"] == "launchd":
            cut._spawn(ctx, ["launchctl", "bootout", f"{cut._domain(ctx)}/{a['label']}"])
        elif a["kind"] == "systemd":
            cut._spawn(ctx, ["systemctl", "--user", "stop", a["unit"]])
        elif a["kind"] == "schtask":
            cut._spawn(ctx, ["schtasks", "/End", "/TN", a["task"]])


def undo_owned_start(ctx: Any, journal: dict) -> None:
    """Start the owned services from the restored (old-home) definitions."""
    _start_entries(ctx, _owned_entries(journal), check_rewritten=False)


def undo_owned(ctx: Any, journal: dict, restore: Optional[Callable[[], None]] = None) -> None:
    """Stop owned services, run `restore` (puts the definition files back), start from the old home."""
    undo_owned_stop(ctx, journal)
    if restore:
        restore()
    undo_owned_start(ctx, journal)


def plan_owned(services: list) -> list:
    """Dry-run lines: `would stop` and `would start` for each owned definition, and each pid."""
    lines = []
    for s in services:
        if s.kind == "process" and s.lifecycle == "on-demand":
            lines.append(f"would stop {s.label} (on-demand, respawns from the new home)")
        elif s.kind == "process" and s.lifecycle == "transient":
            lines.append(f"would wait out {s.label} (transient child)")
        elif s.kind == "process":
            lines.append(f"would stop {s.label} (started by {s.launch_definition})")
        else:
            lines.append(f"would stop {s.kind} {s.label}")
    for s in services:
        if s.kind != "process":
            lines.append(f"would start {s.kind} {s.label} from the new home")
    return lines
