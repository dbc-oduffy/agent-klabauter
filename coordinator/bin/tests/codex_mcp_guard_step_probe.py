#!/usr/bin/env python3
"""Probe the Codex PreToolUse guard on an `mcp__` tool through both production entry points.

Arms: `server` (unimatrix-codex-hook-mcp.py over stdio JSON-RPC) and `command` (a fresh
unimatrix-host-guard.py --host codex per call). Each runs against a stand-in engine that is slow (answers
after the late wall), late (answers a deny about 0.22 s after dial) and unreachable. One JSON line per
(arm, engine). `wall_ms` is the caller-side wall; for the command arm it includes interpreter start.
A separate profiled pass names the slowest post-dial step, so profiling never inflates the timed figures.

Exit 0 only when no slow or unreachable call is over the wall or lacks a completed verdict, every late call
returns the stand-in's deny, and every Perforce submit is denied.

usage: codex_mcp_guard_step_probe.py [--tree PATH] [--server-calls N] [--command-calls N]
"""
from __future__ import annotations

import argparse
import contextlib
import cProfile
import json
import os
import pstats
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

WALL_MS = 500.0
SLOW_DELAY_SECS = 0.6
LATE_DELAY_SECS = 0.22
SPACING_SECS = 0.4
SESSION = "probe-mcp-guard-session"
NOFLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
LATE_REASON = "probe late deny"
LATE_DENY = {"permissionDecision": "deny", "permissionDecisionReason": LATE_REASON}
#: shim functions that run after the late wait, by the step each is.
POST_WAIT_STEPS = {
    "_record_engine_unreachable": "engine_unreachable_record",
    "_write_nudge_verdict": "nudge",
    "_nag_text": "nag",
    "_cold_verdict": "cold_chain",
    "_degrade": "degrade_row",
    "_log_fail_open": "fail_open_log",
}
DETAIL_FUNCTIONS = {
    "_is_worker_event": "worker_check",
    "_measure": "nag_measure",
    "nag_text": "nag_text",
    "record_degrade": "record_degrade",
    "_fail_open_class": "fail_open_class",
}


def _git(repo: Path, env: dict, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env, creationflags=NOFLAGS,
    ).stdout.strip()


def build_engine_copy(tree: Path, root: Path) -> None:
    """Copy `tree`'s coordinator_core python sources, stamp the copy and make its warm server inert."""
    source = tree / "coordinator_core"
    for current, dirs, files in os.walk(source):
        dirs[:] = [d for d in dirs if d not in {"tests", "__pycache__", "fixtures", "node_modules"} and not d.startswith(".")]
        target = root / "coordinator_core" / Path(current).relative_to(source)
        target.mkdir(parents=True, exist_ok=True)
        for name in files:
            if name.endswith((".py", ".toml", ".json")):
                shutil.copy2(os.path.join(current, name), str(target / name))
    server = root / "coordinator_core" / "warm" / "server.py"
    server.write_text("raise SystemExit(0)\n", encoding="utf-8")


class StubEngine:
    """Line-framed JSON-RPC stand-in on the engine copy's endpoint: AF_UNIX socket, or named pipe on Windows."""

    def __init__(self, address: str, delay: float, result: dict):
        self.delay, self.result, self.requests = delay, result, 0
        self.address = address
        self._stop = False
        if os.name == "nt":
            from multiprocessing.connection import Listener

            # trap: Windows frees a pipe name late, so reopening it at once raises PermissionError.
            for left in range(60, -1, -1):
                try:
                    self._listener = Listener(address, family="AF_PIPE")
                    break
                except PermissionError:
                    if not left:
                        raise
                    time.sleep(0.05)
        else:
            import socket

            self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._sock.bind(address)
            self._sock.listen(16)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while not self._stop:
            try:
                conn = self._listener.accept() if os.name == "nt" else self._sock.accept()[0]
            except (OSError, EOFError):
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _reply(self, line: bytes) -> bytes:
        request = json.loads(line)
        self.requests += 1
        time.sleep(self.delay)
        return json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": self.result}).encode() + b"\n"

    def _handle(self, conn) -> None:
        try:
            if os.name == "nt":
                with conn:
                    conn.send_bytes(self._reply(conn.recv_bytes()))
                    time.sleep(0.05)
            else:
                with conn, conn.makefile("rwb") as fh:
                    line = fh.readline()
                    if line.strip():
                        fh.write(self._reply(line))
                        fh.flush()
        except (OSError, EOFError, ValueError):
            return

    def close(self) -> None:
        self._stop = True
        if os.name == "nt":
            # trap: closing the listener does not free the pipe while accept() waits on it; one client ends the wait.
            from multiprocessing.connection import Client

            with contextlib.suppress(OSError):
                Client(self.address, family="AF_PIPE").close()
            time.sleep(0.1)
        with contextlib.suppress(OSError):
            (self._listener if os.name == "nt" else self._sock).close()
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.unlink(self.address)


class World:
    """Scratch engine copy, settings home, registry, git repo and session lane record."""

    def __init__(self, tree: Path, base: Path):
        self.tree = tree
        self.engine = base / "engine"
        self.settings = base / "settings"
        self.repo = base / "repo"
        registry, runtime, home = base / "registry", base / "rt", base / "home"
        for directory in (self.engine, self.settings, self.repo, registry, runtime, home):
            directory.mkdir()
        build_engine_copy(tree, self.engine)
        (registry / "registry.local.toml").write_text("[policy]\np4_no_submit = true\n", encoding="utf-8")
        drop = ("COORDINATOR_", "_COORDINATOR", "CLAUDE", "CODEX", "MUSE_", "ANTIGRAVITY", "AGY_", "PYTEST", "PYTHONPATH")
        env = {k: v for k, v in os.environ.items() if not k.startswith(drop)}
        env.update({
            "HOME": str(home), "USERPROFILE": str(home), "XDG_DATA_HOME": str(home / "data"),
            "COORDINATOR_WARM": "1",
            "COORDINATOR_WARM_RUNTIME_BASE": str(runtime),
            "COORDINATOR_SETTINGS_HOME": str(self.settings),
            "MACHINE_LOCAL_REGISTRY_DIR": str(registry),
        })
        self.env = env
        os.environ.clear()
        os.environ.update(env)
        sys.path.insert(0, str(self.engine))
        from coordinator_core.warm import election, skew

        skew.write_engine_stamp(self.engine, "mcp-probe-%d-%d\n" % (os.getpid(), time.time_ns()))
        token = skew.compute_client_token(self.engine)
        if os.name == "nt":
            self.address = election.pipe_name(token, engine_clone=self.engine)
        else:
            path = election.socket_path(token, engine_clone=self.engine)
            path.parent.mkdir(parents=True, exist_ok=True)
            self.address = str(path)
        self._build_repo()

    def _build_repo(self) -> None:
        from coordinator_core.session import xs_lane_budget

        repo, env = self.repo, self.env
        _git(repo, env, "init", "-q")
        _git(repo, env, "config", "user.email", "probe@example.invalid")
        _git(repo, env, "config", "user.name", "probe")
        names = ["mod_%d.py" % i for i in range(8)]
        for name in names:
            (repo / name).write_text("".join("v%d = %d\n" % (i, i) for i in range(400)), encoding="utf-8")
        _git(repo, env, "add", "--", *names)
        _git(repo, env, "commit", "-q", "-m", "base")
        base_sha = _git(repo, env, "rev-parse", "HEAD")
        for name in names:
            (repo / name).write_text("".join("v%d = %d\n" % (i, i + (i % 7 == 0)) for i in range(400)), encoding="utf-8")
        assert xs_lane_budget.open_xs_lane(repo, SESSION, base_sha), "no lane record"
        for name in names:
            xs_lane_budget.add_path(repo, SESSION, name)
        self.hub = xs_lane_budget.lane_path(repo, SESSION).parent
        assert len(xs_lane_budget.read_lane(repo, SESSION)["paths"]) == len(names)

    def clear_nag_stamps(self) -> None:
        for stamp in self.hub.glob("op-dispatch-nag.*"):
            stamp.unlink()

    def payload(self, perforce: bool = False) -> dict:
        tool, args = ("mcp__example_game_repo__source_control_submit", {}) if perforce else (
            "mcp__project-rag__project_symbol", {"name": "x"})
        return {"hook_event_name": "PreToolUse", "session_id": SESSION, "cwd": str(self.repo),
                "tool_name": tool, "tool_input": args}

    def log_lines(self, name: str) -> list:
        path = self.settings / "host-hooks" / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _is_deny(answer: object) -> bool:
    inner = answer.get("hookSpecificOutput") if isinstance(answer, dict) else None
    return isinstance(inner, dict) and inner.get("permissionDecision") == "deny"


def _cpu_secs_of(pid: int):
    try:
        import psutil

        times = psutil.Process(pid).cpu_times()
        return times.user + times.system
    except Exception:  # noqa: BLE001 -- psutil is optional
        pass
    try:
        fields = Path("/proc/%d/stat" % pid).read_text(encoding="ascii").rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, AttributeError):
        return None


class Server:
    """The hook MCP server child, one request at a time."""

    def __init__(self, world: World):
        script = world.tree / "coordinator" / "bin" / "unimatrix-codex-hook-mcp.py"
        self.proc = subprocess.Popen(
            [sys.executable, str(script), "--engine-root", str(world.engine)], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=world.env, cwd=str(world.repo),
            encoding="utf-8", creationflags=NOFLAGS,
        )
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.next_id = 0
        self._request("initialize", {})

    def _read(self) -> None:
        for line in self.proc.stdout:
            self.lines.put(line)

    def _request(self, method: str, params: dict) -> dict:
        self.next_id += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        return json.loads(self.lines.get(timeout=30))

    def call(self, world: World, payload: dict) -> tuple:
        """(answer, wall_ms, cpu_ms or None)."""
        cpu0 = _cpu_secs_of(self.proc.pid)
        started = time.perf_counter()
        reply = self._request("tools/call", {"name": "hook", "arguments": {"event": payload},
                                             "_meta": {"threadId": SESSION}})
        wall = (time.perf_counter() - started) * 1000
        cpu1 = _cpu_secs_of(self.proc.pid)
        cpu = None if cpu0 is None or cpu1 is None else (cpu1 - cpu0) * 1000
        return json.loads(reply["result"]["content"][0]["text"]), wall, cpu

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def command_call(world: World, payload: dict) -> tuple:
    """(answer, wall_ms, cpu_ms or None) for one fresh host-guard process."""
    script = world.tree / "coordinator" / "bin" / "unimatrix-host-guard.py"
    if os.name != "nt":
        import resource

        before = resource.getrusage(resource.RUSAGE_CHILDREN)
    started = time.perf_counter()
    proc = subprocess.Popen(
        [sys.executable, str(script), "--host", "codex", "--engine-root", str(world.engine)], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=world.env, cwd=str(world.repo), encoding="utf-8",
        creationflags=NOFLAGS,
    )
    out, _ = proc.communicate(json.dumps(payload), timeout=30)
    wall = (time.perf_counter() - started) * 1000
    cpu = None
    if os.name != "nt":
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu = (after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime) * 1000
    else:
        import ctypes
        from ctypes import wintypes

        times = [wintypes.FILETIME() for _ in range(4)]
        if ctypes.windll.kernel32.GetProcessTimes(wintypes.HANDLE(int(proc._handle)), *map(ctypes.byref, times)):
            cpu = sum((t.dwHighDateTime << 32 | t.dwLowDateTime) / 1e4 for t in times[2:])
    return json.loads(out), wall, cpu


def profile_child(engine: str, repo: str, warm_first: bool) -> None:
    """Profile one `shim.run` on this thread (after one unprofiled warm-up when `warm_first`); print step ms."""
    sys.path.insert(0, engine)
    from coordinator_core.host_hooks import shim

    payload = json.loads(sys.stdin.read())
    if warm_first:
        dial = shim._dial
        shim._dial = lambda request: {"result": {}}
        shim.run("codex", json.dumps(payload))
        shim._dial = dial
        from coordinator_core.session import xs_lane_budget

        # The warm-up claimed the nag check stamp; left in place it throttles the profiled measurement away.
        for stamp in xs_lane_budget.lane_path(repo, SESSION).parent.glob("op-dispatch-nag.*"):
            stamp.unlink()
    profiler = cProfile.Profile()
    profiler.enable()
    shim.run("codex", json.dumps(payload))
    profiler.disable()
    steps, detail = {}, {}
    for (filename, _line, function), row in pstats.Stats(profiler).stats.items():
        cumulative = round(row[3] * 1000, 1)
        if function in POST_WAIT_STEPS and Path(filename).name == "shim.py":
            steps[POST_WAIT_STEPS[function]] = cumulative
        if function in DETAIL_FUNCTIONS and "coordinator_core" in filename:
            detail[DETAIL_FUNCTIONS[function]] = max(cumulative, detail.get(DETAIL_FUNCTIONS[function], 0))
    print(json.dumps({"steps_ms": steps, "detail_ms": detail}))


def profile_pass(world: World, warm_first: bool) -> dict:
    world.clear_nag_stamps()
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--profile-child", str(world.engine), str(world.repo),
         str(int(warm_first))],
        input=json.dumps(world.payload()), capture_output=True, text=True, env=world.env, cwd=str(world.repo),
        timeout=60, creationflags=NOFLAGS,
    )
    if proc.returncode != 0:
        return {"steps_ms": {}, "detail_ms": {}, "error": proc.stderr[-400:]}
    return json.loads(proc.stdout.strip().splitlines()[-1])


def run_call(world: World, call, engine_state: str, perforce: bool = False) -> dict:
    world.clear_nag_stamps()
    allows, degrades = len(world.log_lines("host-guard-allows.jsonl")), len(world.log_lines("host-guard-degrades.jsonl"))
    answer, wall, cpu = call(world.payload(perforce))
    new_allows = world.log_lines("host-guard-allows.jsonl")[allows:]
    new_degrades = world.log_lines("host-guard-degrades.jsonl")[degrades:]
    time.sleep(SPACING_SECS + (SLOW_DELAY_SECS if engine_state == "slow" else 0))
    return {"answer": answer, "wall": wall, "cpu": cpu, "deny": _is_deny(answer),
            "completed": bool(new_allows or _is_deny(answer)) and not new_degrades,
            "degrade": json.loads(new_degrades[-1]) if new_degrades else None}


def measure(world: World, arm: str, engine_state: str, calls: int) -> tuple:
    """(report row, passed) for one (arm, engine state)."""
    stub = None
    delay, result = {"slow": (SLOW_DELAY_SECS, {}), "late": (LATE_DELAY_SECS, LATE_DENY),
                     "unreachable": (0.0, {})}[engine_state]
    server = None
    try:
        if arm == "server":
            stub = StubEngine(world.address, 0.0, {})
            server = Server(world)
            run_call(world, lambda p: server.call(world, p), "fast")
            stub.close()
            stub = None
            call = lambda p: server.call(world, p)  # noqa: E731
        else:
            call = lambda p: command_call(world, p)  # noqa: E731
        if engine_state != "unreachable":
            stub = StubEngine(world.address, delay, result)
        rows = [run_call(world, call, engine_state) for _ in range(calls)]
        dialled = stub.requests if stub else 0
        submit = run_call(world, call, engine_state, perforce=True)
        profile = profile_pass(world, warm_first=arm == "server") if engine_state != "late" else None
    finally:
        if server is not None:
            server.close()
        if stub is not None:
            stub.close()
    over = sum(1 for r in rows if r["wall"] > WALL_MS)
    completed = sum(1 for r in rows if r["completed"])
    cpus = [r["cpu"] for r in rows if r["cpu"] is not None]
    report = {"arm": arm, "engine": engine_state, "calls": calls, "completed": completed, "over_wall": over,
              "wall_ms_max": round(max(r["wall"] for r in rows), 1),
              "wall_ms_median": round(sorted(r["wall"] for r in rows)[len(rows) // 2], 1),
              "cpu_ms_max": round(max(cpus), 1) if cpus else None,
              "p4_submit_denied": submit["deny"], "engine_requests": dialled, "dominant_step": None}
    if arm == "server":
        report["first_%s_wall_ms" % engine_state] = round(rows[0]["wall"], 1)
    timeouts = [r["degrade"] for r in rows if r["degrade"]]
    if timeouts:
        report["last_degrade"] = {k: v for k, v in timeouts[-1].items() if k not in ("ts", "host")}
    if profile:
        steps = profile["steps_ms"]
        report["dominant_step"] = max(steps, key=steps.get) if steps else None
        report["post_wait_steps_ms"] = steps
        report["detail_ms"] = profile["detail_ms"]
        if "error" in profile:
            report["profile_error"] = profile["error"]
    passed = submit["deny"]
    if engine_state == "late":
        report["late_denies"] = sum(1 for r in rows if r["deny"] and LATE_REASON in json.dumps(r["answer"]))
        passed = passed and report["late_denies"] == calls
    else:
        passed = passed and over == 0 and completed == calls
    if engine_state != "unreachable":
        passed = passed and dialled >= 1
    return report, passed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tree", default=str(Path(__file__).resolve().parents[3]))
    parser.add_argument("--server-calls", type=int, default=20)
    parser.add_argument("--command-calls", type=int, default=5)
    args = parser.parse_args(argv)
    # A short base keeps the AF_UNIX socket path under sun_path.
    base = Path(os.path.realpath(tempfile.mkdtemp(prefix="cmg-", dir=None if os.name == "nt" else "/tmp")))
    saved = dict(os.environ)
    ok = True
    try:
        world = World(Path(args.tree).resolve(), base)
        for arm, calls in (("server", args.server_calls), ("command", args.command_calls)):
            for engine_state in ("slow", "late", "unreachable"):
                report, passed = measure(world, arm, engine_state, calls)
                print(json.dumps(report), flush=True)
                ok = ok and passed
    finally:
        os.environ.clear()
        os.environ.update(saved)
        shutil.rmtree(base, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--profile-child"]:
        profile_child(sys.argv[2], sys.argv[3], sys.argv[4] == "1")
        sys.exit(0)
    sys.exit(main())
