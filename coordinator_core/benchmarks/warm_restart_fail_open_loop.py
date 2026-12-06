"""Warm-restart fail-open loop: how many guards fail open across a warm-engine turnover.

Default run: `--calls` (100) `hooks.preuse_bash_dispatch` hook calls with a benign `ls` through the
INSTALLED door (`coordinator-invoke` under the settings home, the binary the hook config runs), with
one `coordinator/bin/warm-engine-stop.py` run fired after call `--stop-after` (10). `--publish` swaps
the stop for the publish handover path (`publish.py :: _quiesced_engine_roots` on the live root). The
same payload is also driven through `host_hooks.shim` (the Codex host) and its engine dial is timed.

Fail-open rows are the new `door-fail-open.log` lines inside the loop window, counted by
`swap_window_report.count_fail_opens`. `connect_ms` is the door call's wall time (connect plus the
engine's answer, an upper bound on the connect leg), measured from the first call that answers after
the stop was fired; `connect_ms_p100` is the maximum over every call from that point on.

Prints one line:
`fail_open_rows=<n> connect_ms_p100=<ms> shim_dial_ms_p100=<ms> neutral_unknown=<u> class_irreversible=<k>`
and exits 0 always: this is a measurement. A missing settings home or door is a typed refusal line.

Run: `python coordinator_core/benchmarks/warm_restart_fail_open_loop.py [--calls N] [--stop-after N] [--publish]`.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.benchmarks import declare_benchmark_origin
from coordinator_core.warm import swap_window_report
from coordinator_core.win_portability import no_console_creationflags

DEFAULT_CALLS = 100
DEFAULT_STOP_AFTER = 10
ENTRYPOINT = "hooks.preuse_bash_dispatch"
BENIGN_COMMAND = "ls"
SHIM_HOST = "codex"
IRREVERSIBLE_MARKER = "irreversible-shaped command DENIED"
FAIL_OPEN_MARKERS = ("guard not evaluated", "guard did not run")
_CALL_TIMEOUT_S = 15.0
_PUBLISH_HOLD_S = 1.0
_REPO_ROOT = Path(__file__).resolve().parents[2]
_STOP_SCRIPT = _REPO_ROOT / "coordinator" / "bin" / "warm-engine-stop.py"
_PUBLISH_SCRIPT = _REPO_ROOT / "coordinator" / "bin" / "publish.py"


@dataclass(frozen=True)
class Call:
    """One door call: wall-clock epoch bounds, wall ms, and what the door answered."""

    index: int
    start_epoch: float
    end_epoch: float
    wall_ms: float
    fail_open: bool
    irreversible: bool


@dataclass(frozen=True)
class ShimCall:
    """One shim call: the engine dial's wall ms (None when the dial never ran) and whether the answer
    was the host's neutral fallback without a warm evaluation."""

    dial_ms: Optional[float]
    neutral_unknown: bool


def is_fail_open(stdout: str) -> bool:
    """True when the door's stdout is its engine-failure allow envelope, not the engine's answer."""
    return not stdout.strip() or any(marker in stdout for marker in FAIL_OPEN_MARKERS)


def window_bounds(calls: Sequence[Call]) -> Optional[tuple]:
    """(first call start, last call end) epochs of the loop, or None for an empty loop."""
    if not calls:
        return None
    return (min(c.start_epoch for c in calls), max(c.end_epoch for c in calls))


def successor_index(calls: Sequence[Call], stop_after: int) -> Optional[int]:
    """Position of the first call after the stop was fired (call `stop_after`, 1-based) that the door
    answered with an engine verdict, or None when no call did."""
    for position, call in enumerate(calls):
        if call.index > stop_after and not call.fail_open:
            return position
    return None


def connect_ms_p100(calls: Sequence[Call], stop_after: int) -> Optional[float]:
    """Maximum wall ms over every call from the first answered post-stop call on; None when none answered."""
    first = successor_index(calls, stop_after)
    if first is None:
        return None
    return max(c.wall_ms for c in calls[first:])


def shim_dial_ms_p100(shim_calls: Sequence[ShimCall], first: Optional[int]) -> Optional[float]:
    """Maximum timed engine dial over the shim calls from position `first` on; None when none was timed."""
    if first is None:
        return None
    timed = [s.dial_ms for s in shim_calls[first:] if s.dial_ms is not None]
    return max(timed) if timed else None


def _fmt_ms(value: Optional[float]) -> str:
    return "n/a" if value is None else "%.1f" % value


def format_line(
    fail_open_rows: int,
    connect_p100: Optional[float],
    shim_p100: Optional[float],
    neutral_unknown: int,
    class_irreversible: int,
) -> str:
    """The one stdout result line."""
    return (
        "fail_open_rows=%d connect_ms_p100=%s shim_dial_ms_p100=%s neutral_unknown=%d class_irreversible=%d"
        % (fail_open_rows, _fmt_ms(connect_p100), _fmt_ms(shim_p100), neutral_unknown, class_irreversible)
    )


def refusal_line(reason: str) -> str:
    """The typed refusal line for a measurement that could not run."""
    return "refused: %s" % reason


def installed_door(settings_home: Path) -> Optional[Path]:
    """The installed `coordinator-invoke` door under `settings_home`, or None when absent."""
    bin_dir = Path(settings_home) / "bin"
    for name in ("coordinator-invoke", "coordinator-invoke.exe"):
        candidate = bin_dir / name
        if candidate.is_file():
            return candidate
    return None


def hook_payload(cwd: Path, command: str = BENIGN_COMMAND) -> bytes:
    """A Bash PreToolUse hook payload for `command`."""
    return json.dumps({
        "hook_event_name": "PreToolUse", "session_id": "warm-restart-fail-open-loop",
        "cwd": str(cwd), "tool_name": "Bash", "tool_input": {"command": command},
    }).encode("utf-8")


def door_call(door: Path, cwd: Path, index: int, command: str = BENIGN_COMMAND) -> Call:
    """One hook-mode call through the installed door."""
    env = dict(os.environ)
    env["COORDINATOR_DOOR_STDIN_MODE"] = "hook"
    start = time.time()
    started = time.monotonic()
    try:
        done = subprocess.run(
            [str(door), ENTRYPOINT], input=hook_payload(cwd, command), capture_output=True, env=env,
            cwd=str(cwd), timeout=_CALL_TIMEOUT_S, **no_console_creationflags(),
        )
        out = done.stdout.decode("utf-8", "replace")
    except (subprocess.TimeoutExpired, OSError):
        out = ""
    wall_ms = (time.monotonic() - started) * 1000.0
    return Call(index, start, time.time(), wall_ms, is_fail_open(out), IRREVERSIBLE_MARKER in out)


def shim_call(cwd: Path, command: str = BENIGN_COMMAND) -> ShimCall:
    """One call through `host_hooks.shim` for the Codex host, with its engine dial timed."""
    from coordinator_core.host_hooks import shim
    from coordinator_core.host_hooks.contract import neutral_fallback

    dials: List[float] = []
    real_dial = shim._dial

    def timed_dial(request: dict) -> Optional[dict]:
        started = time.monotonic()
        try:
            return real_dial(request)
        finally:
            dials.append((time.monotonic() - started) * 1000.0)

    shim._dial = timed_dial
    try:
        shim.take_evaluation()
        answer = shim.run(SHIM_HOST, hook_payload(cwd, command).decode("utf-8"))
        evaluation = shim.take_evaluation()
    finally:
        shim._dial = real_dial
    warm = bool(evaluation) and evaluation.get("route") == "warm"
    return ShimCall(dials[-1] if dials else None, (not warm) and answer == neutral_fallback(SHIM_HOST))


_REAP_TIMEOUT_S = 5.0


def fire_stop() -> "subprocess.Popen":
    """Start one `warm-engine-stop.py` run without waiting for it."""
    return subprocess.Popen(
        [sys.executable, str(_STOP_SCRIPT)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, **no_console_creationflags(),
    )


def fire_publish_handover(root: Path) -> threading.Thread:
    """Run `publish.py :: _quiesced_engine_roots([root])` on a thread: hold, then let the exit start the successor."""
    def run() -> None:
        try:
            spec = importlib.util.spec_from_file_location("_warm_restart_publish", _PUBLISH_SCRIPT)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            with module._quiesced_engine_roots([Path(root)]):
                time.sleep(_PUBLISH_HOLD_S)
        except Exception as exc:  # noqa: BLE001 -- a refused or failed handover is part of the measurement
            print("publish handover did not complete: %r" % (exc,), file=sys.stderr)

    thread = threading.Thread(target=run, name="warm-restart-publish", daemon=True)
    thread.start()
    return thread


def _reap(fired: object) -> None:
    """Wait briefly on a stop process `fire_stop` started and say on stderr when it failed or hung."""
    if not isinstance(fired, subprocess.Popen):
        return
    try:
        code = fired.wait(timeout=_REAP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        print("warm-engine-stop still running after the loop", file=sys.stderr)
        return
    if code != 0:
        print("warm-engine-stop exited %s" % (code,), file=sys.stderr)


def run_loop(
    door: Path,
    cwd: Path,
    calls: int,
    stop_after: int,
    trigger: Callable[[], object],
) -> "tuple[List[Call], List[ShimCall]]":
    """`calls` door calls (each followed by a shim call), `trigger` fired once after call `stop_after`."""
    door_calls: List[Call] = []
    shim_calls: List[ShimCall] = []
    fired: object = None
    for index in range(1, calls + 1):
        door_calls.append(door_call(door, cwd, index))
        try:
            shim_calls.append(shim_call(cwd))
        except Exception:  # noqa: BLE001 -- an unmeasurable shim call is a neutral one
            shim_calls.append(ShimCall(None, True))
        if index == stop_after:
            fired = trigger()
    _reap(fired)
    return door_calls, shim_calls


def measure(
    door: Path,
    cwd: Path,
    settings_home: Path,
    calls: int,
    stop_after: int,
    trigger: Callable[[], object],
) -> str:
    """Run the loop and return the result line."""
    door_calls, shim_calls = run_loop(door, cwd, calls, stop_after, trigger)
    bounds = window_bounds(door_calls)
    rows = 0
    if bounds is not None:
        counted = swap_window_report.count_fail_opens(settings_home, bounds[0], bounds[1])
        if counted.status != swap_window_report.STATUS_COUNTED:
            print("fail_open_rows not counted (status=%s); the 0 below is not a measurement" % (counted.status,), file=sys.stderr)
        rows = counted.count if counted.status == swap_window_report.STATUS_COUNTED else 0
    first = successor_index(door_calls, stop_after)
    return format_line(
        rows,
        connect_ms_p100(door_calls, stop_after),
        shim_dial_ms_p100(shim_calls, first),
        sum(1 for s in shim_calls if s.neutral_unknown),
        sum(1 for c in door_calls if c.irreversible),
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Fail-open rows across a warm-engine stop or publish handover.")
    parser.add_argument("--calls", type=int, default=DEFAULT_CALLS)
    parser.add_argument("--stop-after", type=int, default=DEFAULT_STOP_AFTER)
    parser.add_argument("--publish", action="store_true", help="fire the publish handover instead of warm-engine-stop")
    args = parser.parse_args(argv)
    declare_benchmark_origin()
    home = swap_window_report.resolve_settings_home()
    if home is None:
        print(refusal_line("settings home unresolved; set COORDINATOR_SETTINGS_HOME or CLAUDE_HOME"))
        return 0
    door = installed_door(home)
    if door is None:
        print(refusal_line("no installed coordinator-invoke door under %s" % (Path(home) / "bin")))
        return 0
    trigger: Callable[[], object] = (lambda: fire_publish_handover(_REPO_ROOT)) if args.publish else fire_stop
    print(measure(door, _REPO_ROOT, Path(home), args.calls, args.stop_after, trigger))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
