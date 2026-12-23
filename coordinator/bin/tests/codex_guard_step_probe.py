"""Latency probe for the Codex shell-command guard against this repository's real records. Not collected by pytest.

One JSON line per arm (`replay`, `server`, `cli`): calls, completed, over_wall, wall_ms_p50, wall_ms_max,
cpu_ms_max, dominant_step (largest self time among the wrapped functions) and `steps` (self/total wall and CPU;
wall minus CPU is waiting). Exit 1 when any call is over its limit or lacks a completed verdict, the denied
command is not denied, the replay does not run, or the replayed session's lane directory changed.

replay  in process: cold_chain.shell_write_advisory on the session with the most cold Bash rows in
        door-fail-open.log, every writer stubbed and any other file write refused. Limit: the guard wall minus
        the late-verdict wall. `under_load` repeats the calls while other threads contend for the GIL; it is
        reported beside the idle numbers and never decides the exit code.
startup-baseline  a child that imports what the e2e wrapper imports and exits; reported, never subtracted or judged.
server  unimatrix-codex-hook-mcp.py over stdio, engine answering after 1 s, scratch settings home.
cli     unimatrix-host-guard.py --host codex, same engine and home.
server:<tool>, cli:<tool>  the same two paths for each non-Bash tool of Codex's hook matcher; `Edit` is a rename,
        `Edit-ordinary` is not.

Step times in the e2e arms are uncapped: a shim worker abandoned at the wall is let finish first (that wait is
taken out of the cli wall). `engine._run_check:<guard>` rows time each write guard.
"""
from __future__ import annotations

import argparse
import atexit
import collections
import cProfile
import functools
import hashlib
import importlib.abc
import importlib.util
import json
import os
import pstats
import re
import runpy
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SELF = Path(__file__).resolve()
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ENGINE_DELAY_SECS = 1.0
CHILD_TIMEOUT_SECS = 60
SERVER_CALLS, CLI_CALLS, REPLAY_CALLS = 20, 5, 5
SERVER_TOOL_CALLS, CLI_TOOL_CALLS = 5, 3
LOAD_THREADS = 2
TARGET = "coordinator/bin/probe-target.py"
WRITE_CMD = "printf x > coordinator/bin/probe-target.py"
HARMLESS_CMD = "git status"
DENIED_CMD = "git stash clear"
# Arm label -> tool_name sent, where they differ. Labels reach file names, so no ':'.
TOOL_NAMES = {"Edit-ordinary": "Edit"}
BASELINE_CALLS = 5
GUARD_STEP = "engine._run_check:"
CLI_SCRIPT = "unimatrix-host-guard.py"

STEPS = {
    "coordinator_core.host_hooks.shim": ("_write_nudge_verdict", "_nag_text", "_cold_verdict", "_late_response"),
    "coordinator_core.host_hooks.tool_policy": ("evaluate",),
    "coordinator_core.write_guards.engine": ("_discover_guards",),
    "coordinator_core.session.engine_route_state": ("is_non_em_worker_payload",),
    "coordinator_core.hooks._em_write_budget": ("hand_write_deny", "advised_deny_envelope", "shell_write_budget",
                                               "prose_edit_nag"),
    "coordinator_core.hooks._em_post_fire": ("fired", "has_terminal_prior_fires"),
    "coordinator_core.bash_guards.guard_xs_lane_shell_write": ("_check", "_ceremony_owed_paths", "verdict"),
    "coordinator_core.warp_live": ("live_run_for_session",),
    "coordinator_core.ops.baton_pm_turns": ("archived_log_path",),
    "coordinator_core.session.worker_pointers": ("backfill_once",),
    "coordinator_core.host_hooks.cold_chain": ("shell_write_advisory", "evaluate"),
    "coordinator_core.session.op_dispatch_nag": ("advisory_for_dispatch",),
    "coordinator_core.host_hooks.backstop": ("match",),
}
# Every store the replayed call path writes: a replay session is real and may be live.
REPLAY_STUBS = {
    "coordinator_core.session.xs_lane_budget": {"_write": None, "_create_exclusive": False},
    "coordinator_core.guard_advisory_counter": {"record_advisory_fire": None},
    "coordinator_core.hooks.dispatch_escape": {"_take_escape": False},
    "coordinator_core.ops.dispatch_emit.run_token": {"consume": None},
    "coordinator_core.session.worker_pointers": {"write_pointer": None, "_replace_text": None},
    "coordinator_core.session.op_dispatch_nag": {"_claim": False, "_mark": None},
}


class Steps:
    """Per-function wall and thread-CPU accounting; self time excludes wrapped callees. A call still running
    when the table is read (a worker abandoned at the wall) counts its wall so far."""

    def __init__(self):
        self.rows = {}
        self.local = threading.local()
        self.stacks = []
        self.raised = []

    def wrap(self, name, fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            stack = self.local.__dict__.get("stack")
            if stack is None:
                stack = self.local.stack = []
                self.stacks.append(stack)
            wall, cpu = time.perf_counter(), time.thread_time()
            stack.append([0.0, 0.0, name, wall])
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                self.raised.append("%s %s" % (name, type(exc).__name__))
                raise
            finally:
                wall, cpu = time.perf_counter() - wall, time.thread_time() - cpu
                child_wall, child_cpu = stack.pop()[:2]
                if stack:
                    stack[-1][0] += wall
                    stack[-1][1] += cpu
                row = self.rows.setdefault(name, [0, 0.0, 0.0, 0.0])
                row[0] += 1
                row[1] += wall - child_wall
                row[2] += wall
                row[3] += cpu - child_cpu
        return wrapper

    def table(self):
        rows = {name: list(row) for name, row in self.rows.items()}
        now = time.perf_counter()
        for stack in list(self.stacks):
            inner = 0.0
            for child_wall, _child_cpu, name, start in reversed(list(stack)):
                row = rows.setdefault(name, [0, 0.0, 0.0, 0.0])
                row[0] += 1
                row[1] += now - start - child_wall - inner
                row[2] += now - start
                inner = now - start
        ordered = sorted(rows.items(), key=lambda item: -item[1][1])
        return {name: {"calls": r[0], "self_ms": round(r[1] * 1000, 1), "total_ms": round(r[2] * 1000, 1),
                       "self_cpu_ms": round(r[3] * 1000, 1)} for name, r in ordered}


class PostImport(importlib.abc.MetaPathFinder):
    """Runs `patch(module)` right after each named module executes, before any importer binds its names."""

    def __init__(self, patches):
        self.patches = patches

    def find_spec(self, name, path=None, target=None):
        if name not in self.patches:
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(name, path, target)
            if spec is not None and spec.loader is not None:
                real = spec.loader.exec_module

                def exec_module(module, real=real, patch=self.patches[name]):
                    real(module)
                    patch(module)

                spec.loader.exec_module = exec_module
                return spec
        return None


def time_each_guard(steps, engine):
    """Wrap `engine._run_check` so each write guard gets its own step row."""
    real = engine._run_check
    engine._run_check = lambda guard, payload: steps.wrap(GUARD_STEP + guard.name, real)(guard, payload)


def track_shim_runs(shim, done_path, finished):
    """Append one line to `done_path` and set `finished` each time `shim.run` returns or raises."""
    real = shim.run

    def run(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            with open(done_path, "a", encoding="utf-8") as handle:
                handle.write("done\n")
            finished.set()

    shim.run = run


def install_patches(steps, stubs, slow_engine, track=None):
    patches = collections.defaultdict(list)
    patches["coordinator_core.write_guards.engine"].append(lambda m: time_each_guard(steps, m))
    if track is not None:
        patches["coordinator_core.host_hooks.shim"].append(lambda m: track_shim_runs(m, *track))
    for modname, values in stubs.items():
        for attr, value in values.items():
            patches[modname].append(lambda m, a=attr, v=value: setattr(m, a, lambda *x, **k: v))
    for modname, names in STEPS.items():
        for attr in names:
            label = "%s.%s" % (modname.rsplit(".", 1)[-1], attr)
            patches[modname].append(lambda m, a=attr, n=label: setattr(m, a, steps.wrap(n, getattr(m, a))))
    if slow_engine:
        patches["coordinator_core.warm.client"].append(
            lambda m: setattr(m, "try_warm_dispatch", lambda *a, **k: time.sleep(ENGINE_DELAY_SECS)))
    sys.meta_path.insert(0, PostImport(
        {name: (lambda m, fs=fs: [f(m) for f in fs]) for name, fs in patches.items()}))


def refuse_writes(blocked):
    """Audit hook: any file create, write, rename or delete raises PermissionError and is listed in `blocked`."""
    flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
    events = {"os.rename", "os.remove", "os.mkdir", "os.rmdir", "os.link", "os.symlink", "os.truncate"}

    def hook(event, args):
        writing = event == "open" and isinstance(args[2], int) and args[2] & flags
        if not (writing or event in events) or not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        target = os.fsdecode(args[0])
        if target == os.devnull or (event == "os.mkdir" and os.path.isdir(target)):
            return
        blocked.append("%s %s" % (event, target))
        raise PermissionError("probe replay is read-only: %s" % target)

    sys.addaudithook(hook)


def engine_event(session_id, command):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
            "session_id": session_id, "cwd": str(REPO), "env": {}}


def lane_snapshot(tree_root, session_id):
    from coordinator_core.session import xs_lane_budget

    directory = xs_lane_budget.lane_path(tree_root, session_id).parent
    if not directory.is_dir():
        return {}
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.iterdir() if p.is_file()}


def timed_calls(steps, call, calls):
    """Wall, process CPU and calling-thread CPU ms per call, plus completed and advisory counts."""
    out = {"walls": [], "cpus": [], "thread_cpus": [], "completed": 0, "advisories": 0}
    for _ in range(calls):
        wall, cpu, thread = time.perf_counter(), time.process_time(), time.thread_time()
        raised = len(steps.raised)
        try:
            result = call()
            # The advisory path swallows errors and returns None, so a returned call alone proves nothing.
            out["completed"] += len(steps.raised) == raised
            out["advisories"] += result is not None
        except Exception:  # noqa: BLE001 -- counted as not completed
            pass
        out["walls"].append((time.perf_counter() - wall) * 1000)
        out["cpus"].append((time.process_time() - cpu) * 1000)
        out["thread_cpus"].append((time.thread_time() - thread) * 1000)
    return out


def under_load(steps, call, calls):
    """`timed_calls` while LOAD_THREADS busy threads contend for the GIL. CPU is the calling thread's only,
    since process CPU would count the busy threads."""
    stop = threading.Event()

    def spin():
        while not stop.is_set():
            sum(range(1000))

    threads = [threading.Thread(target=spin, daemon=True) for _ in range(LOAD_THREADS)]
    for thread in threads:
        thread.start()
    try:
        run = timed_calls(steps, call, calls)
    finally:
        stop.set()
        for thread in threads:
            thread.join()
    return {"threads": LOAD_THREADS, "calls": calls, "completed": run["completed"],
            "wall_ms_p50": round(statistics.median(run["walls"]), 1), "wall_ms_max": round(max(run["walls"]), 1),
            "thread_cpu_ms_max": round(max(run["thread_cpus"]), 1)}


def child_replay(session_id, calls, tree):
    """Body of the replay child: timed calls, then one profiled call, then the neighbouring steps."""
    steps, blocked = Steps(), []
    sys.dont_write_bytecode = True
    install_patches(steps, REPLAY_STUBS, slow_engine=False)
    started = time.perf_counter()
    from coordinator_core.bash_guards import guard_xs_lane_shell_write  # noqa: F401
    from coordinator_core.host_hooks import cold_chain, shim
    from coordinator_core.hooks import _em_post_fire, _em_write_budget  # noqa: F401
    from coordinator_core.session import op_dispatch_nag

    import_ms = (time.perf_counter() - started) * 1000
    limit = (load_guard_budget(tree) - shim.LATE_VERDICT_WALL_SECS) * 1000
    before = lane_snapshot(REPO, session_id)
    # Trap: gettempdir writes a trial file once; refused, it retries thousands of names and fakes the cost.
    tempfile.gettempdir()
    refuse_writes(blocked)
    event = engine_event(session_id, WRITE_CMD)
    idle = timed_calls(steps, lambda: cold_chain.shell_write_advisory(event), calls)
    table = steps.table()
    profiler = cProfile.Profile()
    wall, cpu = time.perf_counter(), time.process_time()
    profiler.runcall(cold_chain.shell_write_advisory, event)
    profiled = {"wall_ms": round((time.perf_counter() - wall) * 1000, 1),
                "cpu_ms": round((time.process_time() - cpu) * 1000, 1)}
    stats = sorted(pstats.Stats(profiler).stats.items(), key=lambda item: -item[1][3])
    profiled["top_cumulative"] = ["%s:%s calls=%d cum_ms=%.1f self_ms=%.1f" % (
        os.path.basename(k[0]), k[2], v[1], v[3] * 1000, v[2] * 1000) for k, v in stats[:20]]
    neighbours = {}
    for label, call in (("cold_chain.evaluate", lambda: cold_chain.evaluate(dict(event))),
                        ("op_dispatch_nag.advisory_for_dispatch",
                         lambda: op_dispatch_nag.advisory_for_dispatch(str(REPO), session_id, dict(os.environ)))):
        wall = time.perf_counter()
        try:
            call()
            outcome = "returned"
        except Exception as exc:  # noqa: BLE001
            outcome = type(exc).__name__
        neighbours[label] = {"wall_ms": round((time.perf_counter() - wall) * 1000, 1), "outcome": outcome}
    loaded = under_load(steps, lambda: cold_chain.shell_write_advisory(event), calls)
    print(json.dumps({"walls": idle["walls"], "cpus": idle["cpus"], "completed": idle["completed"],
                      "advisories": idle["advisories"], "under_load": loaded,
                      "idle_thread_cpu_ms_max": round(max(idle["thread_cpus"]), 1),
                      "limit_ms": limit, "import_ms": round(import_ms, 1), "steps": table, "profile": profiled,
                      "neighbours": neighbours, "blocked_writes": sorted(set(blocked))[:20],
                      "raised": sorted(set(steps.raised))[:20],
                      "session_dir_unchanged": before == lane_snapshot(REPO, session_id)}))


def load_guard_budget(tree):
    path = tree / "coordinator" / "bin" / "unimatrix-host-guard.py"
    spec = importlib.util.spec_from_file_location("probe_host_guard", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.DEFAULT_BUDGET_SECS


def child_entry(script, steps_out, stubbed_session, rest):
    """Body of an e2e child: the production script under the slow stand-in engine, step times dumped at exit."""
    steps = Steps()
    finished = threading.Event()
    install_patches(steps, REPLAY_STUBS if stubbed_session else {}, slow_engine=True,
                    track=(steps_out + ".done", finished))
    atexit.register(lambda: Path(steps_out).write_text(json.dumps(steps.table()), encoding="utf-8"))
    sys.argv = [script, *rest]
    sys.path[0] = str(Path(script).parent)
    try:
        runpy.run_path(script, run_name="__main__")
    finally:
        if Path(script).name == CLI_SCRIPT:
            # Trap: must run before interpreter shutdown, where the worker can no longer start a thread.
            started = time.perf_counter()
            # Half the parent's limit: a guard that never reaches `shim.run` must not time the parent out.
            finished.wait(CHILD_TIMEOUT_SECS / 2)
            waited = (time.perf_counter() - started) * 1000
            Path(steps_out + ".waited").write_text(str(waited), encoding="utf-8")


def child_argv(tree, *args):
    return [sys.executable, str(SELF), "--tree", str(tree), *args]


def cpu_ms_of(process):
    """CPU ms the process has used so far (Windows, Linux); None where the platform gives no cheap read."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        times = [wintypes.FILETIME() for _ in range(4)]
        if not ctypes.windll.kernel32.GetProcessTimes(wintypes.HANDLE(int(process._handle)),
                                                      *[ctypes.byref(t) for t in times]):
            return None
        return sum((t.dwHighDateTime << 32) + t.dwLowDateTime for t in times[2:]) / 10000.0
    try:
        fields = Path("/proc/%d/stat" % process.pid).read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) * 1000.0 / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


def read_rows(path):
    try:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError):
        return []


def verdict_of(home, before, answer_text):
    """(completed, denied, degrade rows) for one call from the rows it appended to the scratch home."""
    allows, degrades = log_rows(home)
    new_allows, new_degrades = allows[before[0]:], degrades[before[1]:]
    denied = '"deny"' in answer_text or '\\"deny\\"' in answer_text
    return bool(denied or new_allows) and not new_degrades, denied, new_degrades


def log_rows(home):
    return (read_rows(home / "host-hooks" / "host-guard-allows.jsonl"),
            read_rows(home / "host-hooks" / "host-guard-degrades.jsonl"))


def command_plan(total):
    """One denied command, the rest alternating a product write and a harmless command."""
    return [(WRITE_CMD, HARMLESS_CMD)[i % 2] for i in range(total - 1)] + [DENIED_CMD]


def tool_inputs():
    """One product-write or spawn input per non-Bash matcher tool; only ever sent to the guard, never run."""
    path = str(REPO / TARGET)
    return {"apply_patch": {"command": "*** Begin Patch\n*** Add File: %s\n+x\n*** End Patch\n" % TARGET},
            "Edit": {"file_path": path, "old_string": "x", "new_string": "y"},
            "Edit-ordinary": {"file_path": path, "old_string": "x = 1\n",
                              "new_string": "x = load_limit(config, default=3)\nprint(x)\n"},
            "Write": {"file_path": path, "content": "x\n"},
            "spawn_agent": {"agent_type": "default", "message": "probe; never executed"},
            "Agent": {"subagent_type": "general-purpose", "description": "probe", "prompt": "probe; never executed"}}


def call_plan(tool, total):
    """(tool name, tool input) per call: the Bash command mix when `tool` is None, else that tool repeated."""
    if tool is None:
        return [("Bash", {"command": command}) for command in command_plan(total)]
    return [(TOOL_NAMES.get(tool, tool), tool_inputs()[tool])] * total


def payload_for(command, session_id=None):
    payload = engine_event(session_id or str(uuid.uuid4()), command)
    del payload["env"]
    return payload


def tool_payload(tool, tool_input):
    return {**payload_for(""), "tool_name": tool, "tool_input": tool_input}


def summary(arm, limit_ms, walls, cpus, completed, steps, **extra):
    over = sum(w > limit_ms for w in walls)
    measured = [c for c in cpus if c is not None]
    dominant = max(steps, key=lambda n: steps[n]["self_ms"]) if steps else None
    guards = sorted((n for n in steps if n.startswith(GUARD_STEP)), key=lambda n: -steps[n]["total_ms"])[:5]
    if guards:
        extra["costliest_write_guards_ms"] = {n[len(GUARD_STEP):]: steps[n]["total_ms"] for n in guards}
    return {"arm": arm, "calls": len(walls), "completed": completed, "over_wall": over, "limit_ms": round(limit_ms),
            "wall_ms_p50": round(statistics.median(walls), 1), "wall_ms_max": round(max(walls), 1),
            "cpu_ms_max": round(max(measured), 1) if measured else None, "dominant_step": dominant,
            "steps": steps, **extra}


class Server:
    """One stdio hook server child; `call` returns (wall ms, cpu ms, reply text)."""

    def __init__(self, tree, env, steps_out, stubbed):
        script = tree / "coordinator" / "bin" / "unimatrix-codex-hook-mcp.py"
        self.process = subprocess.Popen(
            child_argv(tree, "--child", "entry", str(script), str(steps_out), "1" if stubbed else "0",
                       "--engine-root", str(tree)),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=str(REPO), env=env,
            text=True, encoding="utf-8", creationflags=NO_WINDOW)
        self.sent = 0
        self.hooks = 0
        self.unsettled = 0
        self.done_path = Path(str(steps_out) + ".done")
        self.done_path.unlink(missing_ok=True)
        self.rpc("initialize", {})

    def settle(self):
        """Wait until every hook call's shim worker has finished, abandoned ones included."""
        deadline = time.monotonic() + CHILD_TIMEOUT_SECS
        while time.monotonic() < deadline and self.process.poll() is None:
            if self.done_path.is_file() and self.done_path.read_text(encoding="utf-8").count("\n") >= self.hooks:
                return
            time.sleep(0.01)
        self.unsettled += 1

    def rpc(self, method, params):
        self.sent += 1
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.sent, "method": method,
                                             "params": params}) + "\n")
        self.process.stdin.flush()
        # A hung server would block readline forever.
        watchdog = threading.Timer(CHILD_TIMEOUT_SECS, self.process.kill)
        watchdog.start()
        try:
            return self.process.stdout.readline()
        finally:
            watchdog.cancel()

    def call(self, payload):
        cpu = cpu_ms_of(self.process)
        self.hooks += 1
        wall = time.perf_counter()
        reply = self.rpc("tools/call", {"name": "hook", "arguments": {"event": payload},
                                        "_meta": {"threadId": payload["session_id"]}})
        wall = (time.perf_counter() - wall) * 1000
        after = cpu_ms_of(self.process)
        return wall, None if cpu is None or after is None else after - cpu, reply

    def close(self):
        self.settle()
        self.process.stdin.close()
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def arm_server(tree, env, home, work, limit_ms, sessions, tool=None):
    steps_out = work / ("server-steps-%s.json" % tool)
    server = Server(tree, env, steps_out, stubbed=False)
    walls, cpus, completed, denies, degraded, over_commands = [], [], 0, 0, [], collections.Counter()
    try:
        for name, tool_input in call_plan(tool, SERVER_CALLS if tool is None else SERVER_TOOL_CALLS):
            payload = tool_payload(name, tool_input)
            label = tool_input["command"] if tool is None else name
            sessions.append(payload["session_id"])
            before = tuple(map(len, log_rows(home)))
            wall, cpu, reply = server.call(payload)
            done, denied, rows = verdict_of(home, before, reply)
            walls.append(wall)
            cpus.append(cpu)
            completed += done
            denies += denied and label == DENIED_CMD
            degraded += rows
            if wall > limit_ms or not done:
                over_commands[label] += 1
            server.settle()
    finally:
        server.close()
    steps = json.loads(steps_out.read_text(encoding="utf-8")) if steps_out.is_file() else {}
    extra = {"denied_as_required": denies == 1} if tool is None else {}
    if server.unsettled:
        extra["workers_unsettled"] = server.unsettled
    return summary("server" if tool is None else "server:" + tool, limit_ms, walls, cpus, completed, steps,
                   degrade_phases=[(r.get("phase"), r.get("run_ms")) for r in degraded[:5]],
                   failed_commands=dict(over_commands), **extra)


def pile_up(tree, env, home, work, session_id, sessions):
    """Wall of a fresh-session call sent right after the replay session's call, on one server."""
    before_lane = lane_snapshot(REPO, session_id)
    server = Server(tree, env, work / "pileup-steps.json", stubbed=True)
    try:
        walls = []
        for sid in (None, session_id, None):
            payload = payload_for(WRITE_CMD, sid)
            if sid is None:
                sessions.append(payload["session_id"])
            before = tuple(map(len, log_rows(home)))
            wall, _cpu, reply = server.call(payload)
            walls.append((round(wall, 1), verdict_of(home, before, reply)[0]))
    finally:
        server.close()
    row = dict(zip(("warmup", "replay_session", "next_call"), ({"wall_ms": w, "completed": c} for w, c in walls)))
    after = lane_snapshot(REPO, session_id)
    changed = sorted(n for n in {*before_lane, *after} if before_lane.get(n) != after.get(n))
    return {**row, "session_dir_unchanged": not changed, "session_dir_changed": changed}


def arm_cli(tree, env, home, work, limit_ms, sessions, tool=None):
    script = tree / "coordinator" / "bin" / "unimatrix-host-guard.py"
    walls, cpus, completed, denies, steps, degraded = [], [], 0, 0, {}, []
    for index, (name, tool_input) in enumerate(call_plan(tool, CLI_CALLS if tool is None else CLI_TOOL_CALLS)):
        payload = tool_payload(name, tool_input)
        sessions.append(payload["session_id"])
        steps_out = work / ("cli-steps-%s-%d.json" % (tool, index))
        before = tuple(map(len, log_rows(home)))
        times = os.times()
        wall = time.perf_counter()
        process = subprocess.Popen(
            child_argv(tree, "--child", "entry", str(script), str(steps_out), "0", "--host", "codex",
                       "--engine-root", str(tree)),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=str(REPO), env=env,
            text=True, encoding="utf-8", creationflags=NO_WINDOW)
        try:
            answer, _ = process.communicate(json.dumps(payload), timeout=CHILD_TIMEOUT_SECS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise
        wall = (time.perf_counter() - wall) * 1000
        try:
            wall -= float(Path(str(steps_out) + ".waited").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        walls.append(wall)
        if os.name == "nt":
            cpus.append(cpu_ms_of(process))
        else:
            after = os.times()
            cpus.append((after[2] + after[3] - times[2] - times[3]) * 1000)
        done, denied, rows = verdict_of(home, before, answer)
        degraded += rows
        completed += done
        denies += denied and tool_input.get("command") == DENIED_CMD
        if steps_out.is_file():
            for step, row in json.loads(steps_out.read_text(encoding="utf-8")).items():
                total = steps.setdefault(step, dict.fromkeys(row, 0))
                for key, value in row.items():
                    total[key] = round(total[key] + value, 1)
    extra = {"denied_as_required": denies == 1} if tool is None else {}
    return summary("cli" if tool is None else "cli:" + tool, limit_ms, walls, cpus, completed, steps,
                   degrade_phases=[(r.get("phase"), r.get("import_ms"), r.get("run_ms")) for r in degraded[:5]],
                   **extra)


def arm_baseline(tree, env):
    """Interpreter start plus wrapper imports: the share of a cli arm that no guard change can remove."""
    walls = []
    for _ in range(BASELINE_CALLS):
        wall = time.perf_counter()
        subprocess.run(child_argv(tree, "--child", "baseline"), stdin=subprocess.DEVNULL, capture_output=True,
                       cwd=str(REPO), env=env, timeout=CHILD_TIMEOUT_SECS, check=True, creationflags=NO_WINDOW)
        walls.append((time.perf_counter() - wall) * 1000)
    return {"arm": "startup-baseline", "calls": len(walls), "wall_ms_p50": round(statistics.median(walls), 1),
            "wall_ms_max": round(max(walls), 1)}


def build_binding_log(home):
    """Build this repo's binding log in the scratch home, so no arm pays the first-use scan. Reported, never judged."""
    from coordinator_core.ops.dispatch_emit import run_write_prints

    build = getattr(run_write_prints, "rebuild_binding_log", None)
    if build is None:
        return {"arm": "binding-log-build", "status": "absent"}
    previous = os.environ.get("COORDINATOR_SETTINGS_HOME")
    os.environ["COORDINATOR_SETTINGS_HOME"] = str(home)
    wall = time.perf_counter()
    try:
        build(REPO)
    finally:
        if previous is None:
            del os.environ["COORDINATOR_SETTINGS_HOME"]
        else:
            os.environ["COORDINATOR_SETTINGS_HOME"] = previous
    return {"arm": "binding-log-build", "wall_ms": round((time.perf_counter() - wall) * 1000, 1)}


def busiest_session(settings_home):
    counts = collections.Counter()
    try:
        with open(settings_home / "state" / "door-fail-open.log", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if " leg=shim " in line and " op=PreToolUse:Bash " in line and " answer=cold " in line:
                    match = re.search(r" session=(\S+)", line)
                    if match and match.group(1) != "-":
                        counts[match.group(1)] += 1
    except OSError:
        return None
    return counts.most_common(1)[0][0] if counts else None


def remove_probe_sessions(sessions):
    """Delete the session directories this run's made-up session ids left in the repo."""
    from coordinator_core.session import xs_lane_budget

    for sid in sessions:
        shutil.rmtree(xs_lane_budget.lane_path(REPO, sid).parent, ignore_errors=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tree", default=str(REPO), help="source of the code under test (cwd stays this repo)")
    parser.add_argument("--session", help="replay session id (default: the busiest cold Bash session)")
    parser.add_argument("--child", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    tree = Path(args.tree).resolve()
    sys.path.insert(0, str(tree))
    if args.child:
        mode, *rest = args.child
        if mode == "baseline":
            return 0
        if mode == "replay":
            child_replay(rest[0], int(rest[1]), tree)
        else:
            child_entry(rest[0], rest[1], rest[2] == "1", rest[3:])
        return 0

    from coordinator_core._settings_home import settings_home

    failed = False
    session_id = args.session or busiest_session(settings_home())
    limit_ms = load_guard_budget(tree) * 1000
    env = {k: v for k, v in os.environ.items()
           if k not in {"COORDINATOR_SESSION_ID", "COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER",
                        "COORDINATOR_PARENT_SESSION_ID", "CODEX_THREAD_ID", "PYTHONPATH"}}
    if session_id is None:
        print(json.dumps({"arm": "replay", "skipped": "no cold Bash session in door-fail-open.log"}))
        failed = True
    else:
        child = subprocess.run(child_argv(tree, "--child", "replay", session_id, str(REPLAY_CALLS)), cwd=str(REPO),
                               env=env, capture_output=True, text=True, timeout=600, creationflags=NO_WINDOW)
        try:
            data = json.loads(child.stdout.strip().splitlines()[-1])
        except (IndexError, ValueError):
            print(json.dumps({"arm": "replay", "session": session_id, "error": child.stderr[-600:]}))
            failed = True
        else:
            row = summary("replay", data.pop("limit_ms"), data.pop("walls"), data.pop("cpus"), data.pop("completed"),
                          data.pop("steps"), session=session_id, **data)
            print(json.dumps(row))
            failed |= bool(row["over_wall"]) or row["completed"] < row["calls"] or not row["session_dir_unchanged"]

    work = Path(tempfile.mkdtemp(prefix="codex-guard-step-probe-"))
    sessions = []
    try:
        home = work / "settings-home"
        home.mkdir()
        e2e_env = {**env, "COORDINATOR_SETTINGS_HOME": str(home)}
        print(json.dumps(arm_baseline(tree, e2e_env)))
        print(json.dumps(build_binding_log(home)))
        for arm in (arm_server, arm_cli):
            row = arm(tree, e2e_env, home, work, limit_ms, sessions)
            if arm is arm_server and session_id is not None:
                # The replay session's records live in the repo, so the scratch home still reaches them.
                row["pile_up"] = pile_up(tree, e2e_env, home, work, session_id, sessions)
            print(json.dumps(row))
            failed |= bool(row["over_wall"]) or row["completed"] < row["calls"] or not row["denied_as_required"]
            failed |= not row.get("pile_up", {}).get("session_dir_unchanged", True)
        for tool in tool_inputs():
            for arm in (arm_server, arm_cli):
                row = arm(tree, e2e_env, home, work, limit_ms, sessions, tool=tool)
                print(json.dumps(row))
                failed |= bool(row["over_wall"]) or row["completed"] < row["calls"]
    finally:
        remove_probe_sessions(sessions)
        shutil.rmtree(work, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
