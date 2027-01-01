#!/usr/bin/env python3
"""structural-index-refresh -- never-blocking ceremony hook for project-rag's `ensure`.

Keeps `<repo>/.structural-index/` current by running example-retrieval-repo's
`project_rag_scripts/structural_index_refresh.py ensure` at ceremony gates. Contract:
`<example-retrieval-repo>/project_rag_scripts/structural_index_templates/README.md`.

The launcher always exits 0: exit 0 means the launcher ran, not that the export succeeded.
The export's final status is the receipt's (and, when the launcher waited for it, the printed
line's). Prints one line only when it did something notable. Silent exit 0 when
Example-retrieval-repo is not on this box (registry key `repos.project_rag`), when the kill-switch
`COORDINATOR_STRUCTURAL_INDEX_REFRESH_OFF` is set to a non-empty value, or when an export
finished well with nothing to do.

A missing `status.json` or `full_rebuild_required` means a cold build (~3 min): started
detached, not waited on. Otherwise `ensure` runs with a short wait (~4 s when nothing
drifted); on timeout it is left running detached. `ensure` runs under the interpreter registered
as `python` in the index repo's machine-local file, which carries the pinned tree-sitter grammars;
without a registered one, under this launcher's own.

Every run's outcome (started_at, finished_at, exit_code, stderr_tail) lands in
`<repo>/.structural-index/refresh-last.json`. The receipt is in exactly one state: absent (nothing
recorded); deferred (`exit_code` null and a `deferred` reason: a launch refused for memory by
`post_close_admission.admit`, nothing spawned); launched (`pending` true, `finished_at` and
`exit_code` null: written before the child starts, so an earlier run's exit 0 is never read as
this run's); finished (the detached `--run-and-record` wrapper's `exit_code`, zero or not; a
launch that failed to start ends here as a failure). Every write replaces the whole file.
The wrapper exits with the export's exit code; a lock held by another run leaves that run's
receipt to finalize.

The wrapper kills an `ensure` tree that accrues no CPU (and has no suspended member) for
NO_PROGRESS_WINDOW_S, recording exit code NO_PROGRESS_EXIT; a progressing tree is never killed.

`--flag-only` (`flag_staleness`) reads the recorded status, prints a staleness line, and spawns nothing.

Usage: structural-index-refresh.py [--root DIR] [--timeout SECONDS] [--flag-only]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

def _bootstrap() -> None:
    """Put `lib` and the engine on `sys.path`. The published transform runs this source with
    no `__file__`; there the engine is already importable."""
    if "__file__" in globals():
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))
        from cc_invoke import ensure_engine_on_path

        ensure_engine_on_path(__file__)


def _python() -> str:
    """A console interpreter for a spawned child; `sys.executable` when the resolver is not importable."""
    try:
        from python_interp import resolve_console_python
    except ImportError:
        return sys.executable
    return resolve_console_python() or sys.executable


def _export_python() -> str:
    """The interpreter registered for the index repo; `_python()` when none is registered or it is gone."""
    try:
        from coordinator_core.machine_resolver import registry_get
        value = registry_get(f"{_INDEX_REPO}.python") or ""
    except Exception:
        value = ""
    return value if value and Path(value).is_file() else _python()


# Writes a refresh-status record under the gitignored .structural-index/.
GENERATES = []

KILL_SWITCH = "COORDINATOR_STRUCTURAL_INDEX_REFRESH_OFF"
# Fragmented: the publish transform rewrites the contiguous codename, and a rewritten key never resolves.
_INDEX_REPO = "project" "_rag"
REGISTRY_KEY = f"repos.{_INDEX_REPO}"
ENSURE_SCRIPT = Path(f"{_INDEX_REPO}_scripts") / "structural_index_refresh.py"
DEFAULT_TIMEOUT = 30.0
RECORD_NAME = "refresh-last.json"
STDERR_TAIL_LINES = 5
POLL_INTERVAL_S = 30.0
NO_PROGRESS_WINDOW_S = 600.0
# Recorded exit code of an ensure tree killed for accruing no CPU; distinct from ALREADY_RUNNING (3).
NO_PROGRESS_EXIT = 124
_monotonic = time.monotonic


def resolve_index_repo() -> Optional[Path]:
    """example-retrieval-repo checkout from the machine-local registry; None when absent for any reason."""
    try:
        from coordinator_core.machine_resolver import registry_get
        value = registry_get(REGISTRY_KEY) or ""
    except Exception:  # an unresolvable registry means no index repo, never a crash
        return None
    if not value:
        return None
    path = Path(value)
    return path if (path / ENSURE_SCRIPT).is_file() else None


def read_status(root: Path) -> Optional[dict]:
    try:
        data = json.loads((root / ".structural-index" / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def record_path(root: Path) -> Path:
    return root / ".structural-index" / RECORD_NAME


def run_and_record(rag: Path, root: Path) -> int:
    """Run `ensure` to completion, capture stderr, and write refresh-last.json.

    The detached child's body: nothing else observes a detached run's outcome. Never raises;
    a record that cannot be written is dropped. A lock held by another run (ALREADY_RUNNING)
    writes nothing: that run's wrapper owns the receipt's final state.
    """
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    started = time.strftime(stamp, time.gmtime())
    cmd = [_export_python(), str(rag / ENSURE_SCRIPT), "ensure", "--root", str(root)]
    killed = False
    try:
        # stderr goes to a file: an undrained PIPE would deadlock the poll loop once it fills.
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as errf:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errf,
                text=True, errors="replace", cwd=str(root),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            rc, killed = _wait_with_progress_ceiling(proc)
            errf.seek(0)
            err = errf.read()
    except Exception as exc:
        rc, err = -1, f"{type(exc).__name__}: {exc}"
    lines = [ln for ln in err.splitlines() if ln.strip()][-STDERR_TAIL_LINES:]
    if killed:
        lines = lines[-(STDERR_TAIL_LINES - 1):] + [
            f"structural-index: ensure tree killed after {NO_PROGRESS_WINDOW_S:g}s with no CPU progress"
        ]
    if rc == ALREADY_RUNNING:
        return rc
    record = {
        "started_at": started,
        "finished_at": time.strftime(stamp, time.gmtime()),
        "exit_code": rc,
        "stderr_tail": lines,
    }
    _write_record(root, record)
    return rc


def _tree_sample(pid: int) -> "Optional[tuple[float, bool]]":
    """``(cpu_seconds, any_member_suspended)`` summed over `pid` and its descendants.

    None when psutil is absent (caller waits unbounded). A vanished member contributes nothing.
    """
    try:
        import psutil
    except ImportError:
        return None
    try:
        members = [psutil.Process(pid)]
        members += members[0].children(recursive=True)
    except psutil.Error:
        return 0.0, False
    total, suspended = 0.0, False
    for member in members:
        try:
            times = member.cpu_times()
            total += times.user + times.system
            suspended = suspended or member.status() == psutil.STATUS_STOPPED
        except psutil.Error:
            continue
    return total, suspended


def _kill_tree(pid: int) -> None:
    """The publish sequencer's `_kill_tree`, loaded by path; a lone-root kill when it cannot load."""
    try:
        import importlib.util

        src = Path(__file__).resolve().with_name("publish-repo-bundle-at-ceremony.py")
        spec = importlib.util.spec_from_file_location("publish_repo_bundle_at_ceremony", src)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._kill_tree(pid)
    except Exception:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def _wait_with_progress_ceiling(proc: "subprocess.Popen") -> "tuple[int, bool]":
    """Wait for `proc`; kill its tree after NO_PROGRESS_WINDOW_S without CPU progress.

    Returns ``(exit_code, killed)``. Progress is rising tree CPU time or any suspended/stopped
    member (the memory governor suspends by design). No wall-clock ceiling: a tree that keeps
    accruing CPU is never killed.
    """
    last_cpu: Optional[float] = None
    idle_since = _monotonic()
    while True:
        try:
            return proc.wait(timeout=POLL_INTERVAL_S), False
        except subprocess.TimeoutExpired:
            pass
        sample = _tree_sample(proc.pid)
        if sample is None:
            return proc.wait(), False
        cpu, suspended = sample
        now = _monotonic()
        if suspended or last_cpu is None or cpu > last_cpu:
            idle_since = now
        last_cpu = cpu
        if now - idle_since >= NO_PROGRESS_WINDOW_S:
            _kill_tree(proc.pid)
            try:
                proc.wait(timeout=POLL_INTERVAL_S)
            except subprocess.TimeoutExpired:
                pass
            return NO_PROGRESS_EXIT, True


# example-retrieval-repo's per-repo lock: a concurrent `ensure` exits 3. Benign -- the other run records its own outcome.
ALREADY_RUNNING = 3


ADMISSION_LABEL = "structural-index"
POSIX_NICE = 10


def _write_record(root: Path, record: dict) -> None:
    """Replace the receipt whole (temp file, then rename), so a reader never sees half a record."""
    tmp = None
    try:
        path = record_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{time.time_ns()}.tmp")
        tmp.write_text(json.dumps(record, indent=2), encoding="utf-8", newline="\n")
        tmp.replace(path)
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def admit_launch(root: Path) -> tuple[Optional[object], str]:
    """Gate a launch on `post_close_admission.admit`; posts nothing.

    Returns ``(verdict, reason)`` with ``verdict`` None when deferred. Fail-closed: an
    unimportable or raising admission module defers. The START notice is `post_start`'s, after Popen.
    """
    try:
        from coordinator_core.ops.ceremony import post_close_admission as admission

        avail, trusted = admission.read_available()
        verdict = admission.admit(ADMISSION_LABEL, avail, trusted)
        return (verdict if verdict.admitted else None), verdict.reason
    except Exception as exc:
        return None, f"admission unavailable ({type(exc).__name__})"


def post_start(verdict: object, pid: int) -> None:
    """Post the one START notice for a spawned child, naming its PID; never raises."""
    try:
        from coordinator_core.ops.ceremony import post_close_admission as admission

        admission.notice(verdict, f"{ADMISSION_LABEL}:{int(time.time())}", pids=[pid])
    except Exception:
        pass


def _child_preexec() -> None:
    os.nice(POSIX_NICE)


def spawn_ensure(rag: Path, root: Path) -> "Optional[subprocess.Popen]":
    """Start this CLI's `--run-and-record` wrapper in its own session/process group so it
    outlives us; the wrapper runs `ensure` and records the outcome.

    Returns None, spawning nothing, when admission defers; the deferral lands in refresh-last.json.
    The launched (pending) receipt is written before Popen, so the child's final record can never
    be overwritten by it; a Popen that fails ends the receipt as a failure.
    The wrapper starts at below-normal CPU priority (CPU only); `ensure` inherits it.
    The START notice posts only after a successful Popen, carrying the child's PID; a failed
    Popen propagates and posts nothing.
    stdout/stderr go to DEVNULL: an inherited pipe would tie the child's life to ours.
    """
    verdict, reason = admit_launch(root)
    if verdict is None:
        stamp = _utc_now()
        _write_record(root, {"started_at": stamp, "finished_at": stamp, "exit_code": None,
                             "deferred": reason, "stderr_tail": []})
        return None
    started = _utc_now()
    _write_record(root, {"started_at": started, "finished_at": None, "exit_code": None,
                         "pending": True, "stderr_tail": []})
    cmd = [_python(), str(Path(__file__).resolve()), "--run-and-record",
           "--root", str(root), "--rag", str(rag)]
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": str(root),
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.BELOW_NORMAL_PRIORITY_CLASS
        )
    else:
        kwargs["start_new_session"] = True
        kwargs["preexec_fn"] = _child_preexec
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    except Exception as exc:
        _write_record(root, {"started_at": started, "finished_at": _utc_now(), "exit_code": -1,
                             "stderr_tail": [f"launch failed: {type(exc).__name__}: {exc}"]})
        raise
    post_start(verdict, proc.pid)
    return proc


def refresh(root: Path, timeout: float, env: Optional[dict] = None) -> Optional[str]:
    """Return the one notable line, or None when there is nothing to say."""
    environ = os.environ if env is None else env
    if environ.get(KILL_SWITCH):
        return None
    rag = resolve_index_repo()
    if rag is None:
        return None
    status = read_status(root)
    cold = status is None or status.get("full_rebuild_required")
    proc = spawn_ensure(rag, root)
    if proc is None:
        return "structural-index: refresh deferred (insufficient memory); index may be stale"
    receipt = record_path(root)
    if cold:
        return (f"structural-index: cold build started in background (~3 min); refresh launched, "
                f"final status pending (receipt: {receipt})")
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return (f"structural-index: refresh launched, still running in background (>{timeout:g}s); "
                f"final status pending (receipt: {receipt})")
    if rc == ALREADY_RUNNING:
        return (f"structural-index: another refresh holds the lock; its final status is pending "
                f"(receipt: {receipt})")
    if rc != 0:
        return f"structural-index: ensure exited {rc}; index may be stale (receipt: {receipt})"
    mode = ((read_status(root) or {}).get("refresh") or {}).get("mode")
    return None if mode in (None, "noop") else f"structural-index: refreshed ({mode})"


def flag_staleness(root: Path, env: Optional[dict] = None) -> Optional[str]:
    """Return a staleness line from the recorded status, or None when the index looks current.

    Reads status.json and refresh-last.json only; never spawns, admits, or writes. The close
    ceremonies call this instead of `refresh`.
    """
    environ = os.environ if env is None else env
    if environ.get(KILL_SWITCH):
        return None
    if resolve_index_repo() is None:
        return None
    status = read_status(root)
    if status is None or status.get("full_rebuild_required"):
        return "structural-index: stale (full rebuild needed); refresh runs at workday-start"
    try:
        last = json.loads(record_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = None
    if isinstance(last, dict) and last.get("pending"):
        return "structural-index: refresh launched, final status pending; index may be stale"
    if isinstance(last, dict) and (last.get("deferred") or last.get("exit_code") not in (0, ALREADY_RUNNING)):
        return "structural-index: last refresh did not complete; index may be stale"
    return None


def main(argv: Optional[list] = None) -> int:
    _bootstrap()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".", help="repo root (default: cwd)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--flag-only", action="store_true",
                        help="print a staleness line from recorded status; spawn nothing")
    parser.add_argument("--run-and-record", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--rag", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        from coordinator_core.cli_entry import recording_declared_writes
    except Exception:  # the published transform may carry no engine
        return _run(args)
    with recording_declared_writes():
        return _run(args)


def _run(args: argparse.Namespace) -> int:
    if args.run_and_record:
        return run_and_record(Path(args.rag), Path(args.root).resolve())
    try:
        root = Path(args.root).resolve()
        line = flag_staleness(root) if args.flag_only else refresh(root, args.timeout)
    except Exception as exc:  # never block a ceremony
        line = f"structural-index: skipped ({type(exc).__name__}: {exc})"
    if line:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
