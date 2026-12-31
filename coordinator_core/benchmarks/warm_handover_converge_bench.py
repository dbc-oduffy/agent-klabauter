"""coordinator_core.benchmarks.warm_handover_converge_bench -- does `warm-engine-stop` leave the installed code serving?

Purpose: answer "after an install, when the handover's successor is slow or silent, is the old pair gone,
which stamp serves the next request, and what process time did the stop op itself cost?"
Plan: docs/plans/2026-12/2026-12-10-hnd-warm-handover-converges-after-f1dade.md (rows C0, C3).

TOPOLOGY. A hardlink clone of this tree is stamped as its own engine root under `scratch/`, one warm
server is booted from it under a pre-install stamp, then the clone's identity records are rewritten to a
distinct installed stamp (the install). `coordinator/bin/warm-engine-stop.py` of the clone then runs with
a `sitecustomize` shim in its environment that holds every handover successor's boot for
`--successor-delay-secs`: `late` holds it past the first probe window but inside the retry bound,
`never` holds it past any bound.

MEASURE. Verdict axis is the stop process's own CPU time (`op_cpu_ms`, bar 500ms); wall clock is
diagnostic only, because the successor's cold start is a background cost, not the op's. After the op
the bench asks the clone for a `ping` (starting a server when none is left) and names which stamp the
answering server's endpoint binds (`served_stamp`).

One JSON line on stdout per run: `scenario`, `outcome`, `old_pair_alive`, `served_stamp`, `op_cpu_ms`,
plus diagnostics. Standalone: `python coordinator_core/benchmarks/warm_handover_converge_bench.py
--scenario late|never [--assert-under-bar]`.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Optional

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.benchmarks import isolated_clone as ic
from coordinator_core.win_portability import no_console_creationflags

BAR_MS = 500.0
ENTRYPOINT = "warm-engine-stop"
SCENARIOS = ("late", "never")
_BOOT_WAIT_SECS = 90.0
_OP_TIMEOUT_SECS = 600.0
_SERVE_WAIT_SECS = 120.0
_NEVER_DELAY_SECS = 3600.0
_LATE_MARGIN_SECS = 4.0
_DELAY_ENV = "COORDINATOR_BENCH_SUCCESSOR_DELAY_SECS"
_OWN_CPU_ENV = "COORDINATOR_BENCH_OWN_CPU_PATH"
_STAMP_RE = re.compile(r"engine_stamp=(\S+)")

_SHIM_SOURCE = '''
import multiprocessing, os, sys, time

_delay = float(os.environ.get("%(delay)s") or 0)
if (
    _delay > 0
    and os.environ.get("%(token)s")
    and multiprocessing.parent_process() is None
    and any(a.replace("\\\\", "/").endswith("warm/server.py") or a == "coordinator_core.warm.server" for a in sys.argv)
):
    time.sleep(_delay)

_cpu_path = os.environ.get("%(cpu)s")
if _cpu_path and sys.argv and sys.argv[0].replace("\\\\", "/").endswith("warm-engine-stop.py"):
    import atexit, json

    def _write_own_cpu():
        try:
            if sys.platform == "win32":
                import psutil

                t = psutil.Process().cpu_times()
                user, system = t.user, t.system
            else:
                import resource

                r = resource.getrusage(resource.RUSAGE_SELF)
                user, system = r.ru_utime, r.ru_stime
            with open(_cpu_path, "w", encoding="utf-8") as f:
                json.dump({"user_s": user, "system_s": system, "cpu_s": user + system}, f)
        except Exception:
            pass

    atexit.register(_write_own_cpu)
'''

_PING_SNIPPET = (
    "import sys\n"
    "from coordinator_core.warm import client\n"
    "r = client.try_warm_dispatch({'jsonrpc': '2.0', 'id': 1, 'method': 'ping', 'params': {}}, "
    "read_deadline_secs=30.0)\n"
    "sys.exit(0 if r is not None else 3)\n"
)


def _late_delay_secs() -> float:
    """Past the first probe window, inside the retry bound `pair_stop.SUCCESSOR_RETRY_BUDGET_SECS`."""
    from coordinator_core.warm import handover

    return handover.NEW_PAIR_READY_BUDGET_SECS + _LATE_MARGIN_SECS


def _pid_running(pid: int) -> bool:
    import psutil

    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _read_own_cpu_ms(path: Path) -> Optional[float]:
    """The stop process's own CPU milliseconds from the shim's record; None when absent or unreadable."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        return round(float(record["cpu_s"]) * 1000.0, 1)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _run_op(argv: List[str], env: dict, cwd: Path, stderr_path: Path, own_cpu_path: Path) -> dict:
    """Run `argv`; return its exit code, own CPU milliseconds and wall seconds. CPU is the record the
    sitecustomize shim wrote at the stop process's exit (`own_cpu_path`); a missing record is
    `op_cpu_ms: None`, never a fallback to a figure that also counts reaped descendants."""
    env = {**env, _OWN_CPU_ENV: str(own_cpu_path)}
    t0 = time.monotonic()
    with stderr_path.open("wb") as err:
        proc = subprocess.Popen(
            argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
            **no_console_creationflags(),
        )
        try:
            rc = proc.wait(timeout=_OP_TIMEOUT_SECS)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = proc.wait()
    wall = time.monotonic() - t0
    return {"rc": rc, "op_cpu_ms": _read_own_cpu_ms(own_cpu_path), "wall_s": round(wall, 1)}


def _outcome(stderr_text: str, rc: int) -> str:
    low = stderr_text.lower()
    if "cold-fallthrough" in low:
        return "cold-fallthrough"
    if "did not answer" in low:
        return "successor-not-answering"
    if re.search(r"(^|\W)restarted(\W|$)", low):
        return "restarted"
    return f"unknown-rc-{rc}"


def _serve_next_request(root: Path, env: dict) -> bool:
    """Ask the clone for a `ping` (a miss starts a server) until one answers or the wait ends."""
    deadline = time.monotonic() + _SERVE_WAIT_SECS
    while time.monotonic() < deadline:
        done = subprocess.run(
            [sys.executable, "-c", _PING_SNIPPET], cwd=str(root), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_SERVE_WAIT_SECS, **no_console_creationflags(),
        )
        if done.returncode == 0:
            return True
        time.sleep(1.0)
    return False


def _served_stamp(root: Path, installed: bytes, pre_install: bytes) -> str:
    """Which stamp the answering server's endpoint binds: its endpoint is the stamp token's pipe or socket."""
    from coordinator_core.warm import breadcrumb, election, skew

    crumb = breadcrumb.read_breadcrumb(engine_root=root) or {}
    endpoint = crumb.get("pipe") if isinstance(crumb.get("pipe"), str) else ""
    for stamp in (installed, pre_install):
        token = skew.stamp_token(stamp)
        expected = (
            election.pipe_name(token, engine_clone=root)
            if sys.platform == "win32"
            else election.socket_path(token, engine_clone=root)
        )
        if endpoint == str(expected):
            return stamp.decode().strip()
    return f"other:{endpoint or 'no-breadcrumb'}"


def run_scenario(source_root: Path, scenario: str, *, successor_delay_secs: Optional[float]) -> dict:
    from coordinator_core.warm import breadcrumb, pair_stop, skew

    delay = successor_delay_secs if successor_delay_secs is not None else (
        _late_delay_secs() if scenario == "late" else _NEVER_DELAY_SECS
    )
    tmp_parent = ic.mkdtemp_for_clone(source_root, prefix="whc-")
    root = tmp_parent / "clone"
    saved_base = os.environ.get("COORDINATOR_WARM_RUNTIME_BASE")
    proc = job = None
    # Trap: a unix socket path is capped near 100 bytes, so the runtime base cannot sit under the clone dir.
    runtime_base = Path(tempfile.mkdtemp(prefix="whc", dir=None if sys.platform == "win32" else "/tmp"))
    try:
        ic.clone_engine(source_root, root, entrypoint=ENTRYPOINT)
        stamp_stem = f"{time.time_ns()}"
        pre_install = f"sha:pre-install-{stamp_stem}\n".encode()
        installed = f"sha:installed-{stamp_stem}\n".encode()
        skew.replace_engine_stamp_bytes(root, pre_install)
        skew.replace_engine_source_head_bytes(root, pre_install)
        env = {
            **ic.engine_env(root),
            "COORDINATOR_ENGINE_ROOT": str(root),
            "COORDINATOR_CLONE_ROOT": str(root),
            "COORDINATOR_WARM_RUNTIME_BASE": str(runtime_base),
        }
        os.environ["COORDINATOR_WARM_RUNTIME_BASE"] = env["COORDINATOR_WARM_RUNTIME_BASE"]
        proc, job = ic.spawn_clone_server(root, env)
        deadline = time.time() + _BOOT_WAIT_SECS
        while time.time() < deadline and not (breadcrumb.read_breadcrumb(engine_root=root) or {}).get("pid"):
            time.sleep(0.2)
        if not (breadcrumb.read_breadcrumb(engine_root=root) or {}).get("pid"):
            raise ic.WarmEngineBootTimeout(f"clone server did not publish a breadcrumb within {_BOOT_WAIT_SECS}s")

        skew.replace_engine_stamp_bytes(root, installed)
        skew.replace_engine_source_head_bytes(root, installed)
        old_pids = {p.pid for p in pair_stop.find_pair_processes(root)}
        crumb_pid = (breadcrumb.read_breadcrumb(engine_root=root) or {}).get("pid")
        if isinstance(crumb_pid, int):
            old_pids.add(crumb_pid)

        shim = tmp_parent / "shim"
        shim.mkdir()
        (shim / "sitecustomize.py").write_text(
            _SHIM_SOURCE % {"delay": _DELAY_ENV, "token": skew.HANDOVER_TOKEN_ENV, "cpu": _OWN_CPU_ENV}, encoding="utf-8"
        )
        op_env = {
            **env,
            "PYTHONPATH": os.pathsep.join(filter(None, (str(shim), env.get("PYTHONPATH")))),
            _DELAY_ENV: str(delay),
        }
        stderr_path = tmp_parent / "op.stderr"
        op = _run_op(
            [sys.executable, str(root / "coordinator" / "bin" / f"{ENTRYPOINT}.py")], op_env, root, stderr_path,
            tmp_parent / "own_cpu.json",
        )
        stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace")
        stamp_match = _STAMP_RE.search(stderr_text)

        old_alive = sorted(pid for pid in old_pids if _pid_running(pid))
        answered = _serve_next_request(root, env)
        report = {
            "scenario": scenario,
            "outcome": _outcome(stderr_text, op["rc"]),
            "old_pair_alive": bool(old_alive),
            "served_stamp": _served_stamp(root, installed, pre_install) if answered else None,
            "op_cpu_ms": op["op_cpu_ms"],
            "installed_stamp": installed.decode().strip(),
            "pre_install_stamp": pre_install.decode().strip(),
            "cli_engine_stamp": stamp_match.group(1) if stamp_match else None,
            "old_pids_alive": old_alive,
            "next_request_answered": answered,
            "op_exit_code": op["rc"],
            "diagnostic_wall_s": op["wall_s"],
            "successor_delay_secs": delay,
            "bar_ms": BAR_MS,
            "breach": op["op_cpu_ms"] is None or op["op_cpu_ms"] > BAR_MS,
            "unit": "op_cpu_ms is the stop process's own CPU time; wall is never a verdict",
        }
        report["converged"] = (
            bool(answered) and not report["old_pair_alive"] and report["served_stamp"] == report["installed_stamp"]
        )
        return report
    finally:
        with contextlib.suppress(Exception):
            import psutil

            for pid in {p.pid for p in pair_stop.find_pair_processes(root)}:
                with contextlib.suppress(psutil.Error):
                    psutil.Process(pid).terminate()
        if proc is not None and proc.poll() is None:
            proc.terminate()
        ic.close_clone_job(job)
        reaped = ic.reap_processes_under(tmp_parent)
        if saved_base is None:
            os.environ.pop("COORDINATOR_WARM_RUNTIME_BASE", None)
        else:
            os.environ["COORDINATOR_WARM_RUNTIME_BASE"] = saved_base
        try:
            ic.rmtree_or_raise(runtime_base, label="warm-handover-converge-bench runtime", reaped=reaped)
        finally:
            ic.rmtree_or_raise(tmp_parent, label="warm-handover-converge-bench", reaped=reaped)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--scenario", required=True, choices=SCENARIOS)
    p.add_argument("--source-root", default="", help="tree to clone (default: this one)")
    p.add_argument("--successor-delay-secs", type=float, default=None,
                   help="hold each handover successor's boot this long (default per scenario)")
    p.add_argument("--json-out", default="")
    p.add_argument("--assert-under-bar", action="store_true")
    args = p.parse_args(argv)

    source_root = Path(args.source_root).resolve() if args.source_root else Path(__file__).resolve().parents[2]
    report = run_scenario(source_root, args.scenario, successor_delay_secs=args.successor_delay_secs)
    line = json.dumps(report)
    print(line)
    if args.json_out:
        Path(args.json_out).write_text(line + "\n", encoding="utf-8")
    return 1 if args.assert_under_bar and report["breach"] else 0


if __name__ == "__main__":
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    raise SystemExit(main())
