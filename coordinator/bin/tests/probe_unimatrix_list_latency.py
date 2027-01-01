#!/usr/bin/env python3
"""Wall time of the SendMessage failure hook's roster command, and where the live path spends it.

Default subject is the installed `unimatrix-send.py --list` (on Windows the `bin/unimatrix-send.exe`
launcher when present). Prints one `list runs=... PASS|FAIL` line and exits 0 on PASS, 1 on FAIL.
`--profile` adds one `step <name>: <ms>` line per step of the live path. Read-only: the live router
gets `ping` and `list` only, and the in-process Router gets a temporary state dir.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix import paths  # noqa: E402

LIMIT_MS = 250.0
RUN_TIMEOUT_SECONDS = 120
CACHED_PREFIX = "cached listing, "
NOT_CALLED = "not called by this listing"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def hook_command(script=None) -> list:
    """The argv the hook runs, or the same `--list` call against `script`."""
    if script:
        return [sys.executable, str(script), "--list"]
    if sys.platform == "win32":
        exe = paths.settings_home() / "bin" / "unimatrix-send.exe"
        if exe.is_file():
            return [str(exe), "--list"]
    return [sys.executable, str(paths.state_dir() / "unimatrix-send.py"), "--list"]


def parse_listing(stdout: str) -> list:
    """Rows as the hook reads them: dicts keyed by the header whose first tab cell is NAME."""
    header, rows = None, []
    for line in stdout.splitlines():
        cells = line.split("\t")
        if header is None:
            if len(cells) >= 2 and cells[0] == "NAME":
                header = cells
        elif len(cells) >= 2:
            rows.append(dict(zip(header, cells)))
    return rows


def _spawn(argv) -> tuple:
    """`(wall ms from before spawn to exit, return code or None on timeout, stdout)`."""
    start = time.perf_counter()
    try:
        done = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=RUN_TIMEOUT_SECONDS, creationflags=_NO_WINDOW)
        code, out = done.returncode, done.stdout
    except subprocess.TimeoutExpired:
        code, out = None, ""
    return (time.perf_counter() - start) * 1000.0, code, out


def measure(argv, runs) -> tuple:
    """`(summary line, passed)` for `runs` runs of `argv`."""
    times, counts, cached, violations = [], [], 0, 0
    for _ in range(runs):
        ms, code, out = _spawn(argv)
        rows = parse_listing(out) if code == 0 else []
        times.append(ms)
        counts.append(len(rows))
        cached += any(line.startswith(CACHED_PREFIX) for line in out.splitlines())
        violations += sum(1 for r in rows if r.get("THIS-BOX") == "no" and r.get("ALIVE") == "yes")
    passed = max(times) <= LIMIT_MS and min(counts) > 0 and violations == 0
    return (f"list runs={runs} p50_ms={math.ceil(statistics.median(times))} max_ms={math.ceil(max(times))} "
            f"rows={min(counts)} cached_runs={cached} alive_violations={violations} "
            f"{'PASS' if passed else 'FAIL'}"), passed


def _load(path, name) -> "ModuleType":
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _timed(steps, name, fn):
    """Run `fn`, record its wall ms (or its error) under `name`, return its result or None."""
    start = time.perf_counter()
    try:
        result = fn()
    except Exception as exc:  # one failed step must not hide the others
        steps.append((name, None, f"{type(exc).__name__}: {exc}"))
        return None
    steps.append((name, (time.perf_counter() - start) * 1000.0, ""))
    return result


class _Replay:
    """Stands in for the router module in `_list_agents`: answers with one captured list reply."""

    def __init__(self, resp) -> None:
        self.resp = resp

    def request_line(self, _endpoint, _request) -> dict:
        return self.resp


def _router_compute(steps, router) -> None:
    contract = router._contract()
    try:
        loaded = contract.load_peers(router.default_peers_file(), unsupported=[])
        peers = [p for p in loaded if router._is_em_row(p)]
    except FileNotFoundError:
        peers = []
    with tempfile.TemporaryDirectory() as state:
        live = router.Router(peers, state_dir=state)
        # discovered peers are not in the peers file, so this Router holds fewer faces than the live one
        snapshot = _timed(steps, "host_session_snapshot", live._host_session_snapshot)
        ready = _timed(steps, "peer_readiness", live.peer_readiness)
        if snapshot is not None and ready is not None:
            _timed(steps, "roster_rows", lambda: live.roster_rows("cli", ready, snapshot=snapshot))


def live_path_steps(subject_dir) -> list:
    """`(step, ms or None, note)` for the in-process steps of the live path; run in a fresh interpreter."""
    sys.path.insert(0, str(subject_dir))
    steps = []
    router = _timed(steps, "import_router",
                    lambda: _load(Path(subject_dir) / "unimatrix-peer-router.py", "unimatrix_peer_router"))
    if router is None:
        return steps
    send = _load(Path(subject_dir) / "unimatrix-send.py", "unimatrix_send_probed")
    ctl = router.endpoint_path(router.ROUTER_ENDPOINT_SEED, None)
    _timed(steps, "router_ping", lambda: router.request_line(ctl, {"op": "ping"}))
    resp = _timed(steps, "router_list", lambda: router.request_line(ctl, {"op": "list", "as": "cli"}))

    def member_hosts() -> list:
        roster = send._sibling("unimatrix-roster.py", "unimatrix_roster_send")
        membership = send._sibling("unimatrix-membership.py", "unimatrix_membership_send")
        return [m["host"] for m in membership.verified_members(roster.settings_home())]

    hosts, resolved = [], {}
    try:
        hosts = member_hosts()
    except Exception as exc:
        steps.append(("resolve_hosts", None, f"{type(exc).__name__}: {exc}"))
    else:
        resolved = _timed(steps, "resolve_hosts",
                          lambda: send._resolve_hosts(hosts, send._IP_HOSTS_WAIT_SECONDS)) or {}
    down = _timed(steps, "down_bridges", send._down_bridges) or []
    if isinstance(resp, dict) and resp.get("ok"):
        asked = []
        send._resolve_hosts = lambda _hosts, _wait: asked.append(1) or resolved
        send._down_bridges = lambda: down

        def render() -> None:
            with contextlib.redirect_stdout(io.StringIO()):
                send._list_agents(_Replay(resp), ctl)

        _timed(steps, "render_rest", render)
        if not asked:
            steps = [(n, ms, NOT_CALLED if n == "resolve_hosts" else note) for n, ms, note in steps]
    _router_compute(steps, router)
    return steps


def profile(argv, script) -> list:
    """`step ...` lines for the live path, ending with the largest timed step."""
    script = Path(script) if script else paths.state_dir() / "unimatrix-send.py"
    steps = []
    steps.append(("interpreter_start", _spawn([sys.executable, "-c", "pass"])[0], ""))
    _timed(steps, "compile_send", lambda: compile(script.read_bytes(), str(script), "exec"))
    before = os.times()
    _spawn(argv)
    after = os.times()
    cpu = (after.children_user + after.children_system - before.children_user - before.children_system) * 1000.0
    client_cpu = (("client_cpu", None, "unavailable on this OS") if sys.platform == "win32"
                  else ("client_cpu", cpu, "one run, CPU not wall"))
    child = _spawn([sys.executable, str(Path(__file__).resolve()), "--steps-in", str(script.parent)])
    try:
        steps += [tuple(step) for step in json.loads(child[2].strip().splitlines()[-1])]
    except (ValueError, IndexError):
        steps.append(("live_path_steps", None, f"child failed rc={child[1]}"))
    lines = []
    for name, ms, note in [client_cpu, *steps]:
        value = "-" if ms is None else f"{ms:.1f} ms"
        lines.append(f"step {name}: {value}" + (f" ({note})" if note else ""))
    timed = [(ms, name) for name, ms, note in steps if ms is not None and note != NOT_CALLED]
    if timed:
        ms, name = max(timed)
        lines.append(f"largest: {name} {ms:.1f} ms")
    return lines


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    p.add_argument("--runs", type=int, default=20)
    p.add_argument("--script", help="measure this unimatrix-send.py instead of the installed one")
    p.add_argument("--profile", action="store_true", help="also time the live path step by step")
    p.add_argument("--steps-in", help=argparse.SUPPRESS)
    a = p.parse_args(argv)
    if a.steps_in:
        print(json.dumps(live_path_steps(a.steps_in)))
        return 0
    if a.runs < 1:
        p.error("--runs must be at least 1")
    command = hook_command(a.script)
    line, passed = measure(command, a.runs)
    print(line)
    if a.profile:
        for step in profile(command, a.script):
            print(step)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
