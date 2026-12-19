"""Cost of one warm PreToolUse Bash call: process CPU and the file, process and chain-build counts behind it.

Drives `hooks.preuse_bash_dispatch` in full (claim and ledger writes included, never verdict-only) for
`git status --short -- AGENTS.md` against a throwaway repo whose run-token directory holds `--tokens`
expired records, after `WARMUP_CALLS` warm-up calls. `cpu_ms` is `process_time.in_process_time_ms` of that
call, the one timing method this repo uses for an in-process callable.

Counts come from one separate call, never the timed ones: `open`, `os.listdir` and `os.scandir` audit events
(`opens`, `listings`); `os.stat` and `os.lstat` calls plus `DirEntry.stat` calls made through a wrapped
`os.scandir` (`stats`, split into `os_stats` and `dir_entry_stats`); process starts, of which those whose
executable is Python are `python_children`; and `chain_builds`, calls of `bash_guards.dispatch._build_guard_chain`.

Traps: `DirEntry.stat` never passes through `os.stat`, so only the wrapped `os.scandir` sees it. On Windows
`os.path.exists` and `isfile` reach `nt._path_exists`, which `os.stat` wrapping does not see.

`--whole` also reports `whole_dispatch_ms`, the CPU of the installed PreToolUse chain (`hook-dispatch.py`,
every manifest member, children included) for the same command, so the members outside this engine stay visible.

Usage: python3 -m coordinator_core.benchmarks.bash_guard_call_cost [--tokens N] [--json] [--counts-only] [--whole]
Exit 0 when `cpu_ms` is at most `CPU_BAR_MS`, 1 above it.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.benchmarks.hook_ops_process_time import OP_PREUSE_BASH
from coordinator_core.benchmarks.preuse_dispatch_phase_cost import _build_fixture
from coordinator_core.benchmarks.process_time import in_process_time_ms

CPU_BAR_MS = 10.0
COMMAND = "git status --short -- AGENTS.md"
WARMUP_CALLS = 5
TOKEN_POPULATION = 1500
SESSION_ID = "bash-guard-call-cost"
_TOKEN_DIR = "coordinator-warp-run-tokens"
_EXPIRED_AGE_SECONDS = 3 * 24 * 3600
#: The seeded directory reads as quiet: its mtime is this old, as a token directory nobody wrote to recently is.
_QUIET_AGE_SECONDS = 3600

_LISTING_EVENTS = frozenset({"os.listdir", "os.scandir"})
_SPAWN_EVENTS = frozenset({"subprocess.Popen", "os.posix_spawn", "os.spawn", "os.exec", "os.fork", "os.forkpty", "os.system"})
_COUNT_KEYS = ("opens", "listings", "os_stats", "dir_entry_stats", "process_starts", "python_children", "chain_builds")


def _is_python_start(event: str, args: tuple) -> bool:
    """True when a process-start audit event launches a Python interpreter (a fork of this process is one)."""
    if event in ("os.fork", "os.forkpty"):
        return True
    try:
        if event == "subprocess.Popen":
            executable, argv = args[0], args[1]
            target = executable or (argv[0] if isinstance(argv, (list, tuple)) and argv else argv)
        elif event == "os.system":
            target = str(args[0]).split()[0]
        else:
            target = args[0]
        name = os.path.basename(os.fsdecode(target)).lower()
    except (IndexError, TypeError, ValueError):
        return False
    return name.startswith("python") or name == os.path.basename(sys.executable).lower()


class _CountedEntry:
    """A `DirEntry` whose `stat` is counted; every other attribute passes through."""

    __slots__ = ("_entry", "_counter")

    def __init__(self, entry: Any, counter: "CallCounter") -> None:
        self._entry = entry
        self._counter = counter

    def stat(self, **kw: Any) -> Any:
        self._counter.counts["dir_entry_stats"] += 1
        return self._entry.stat(**kw)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._entry, name)

    def __fspath__(self) -> str:
        return self._entry.__fspath__()


class _CountedScandir:
    """An `os.scandir` iterator yielding `_CountedEntry`; closes and enters like the real one."""

    def __init__(self, scan: Any, counter: "CallCounter") -> None:
        self._scan = scan
        self._counter = counter

    def __iter__(self) -> "_CountedScandir":
        return self

    def __next__(self) -> _CountedEntry:
        return _CountedEntry(next(self._scan), self._counter)

    def __enter__(self) -> "_CountedScandir":
        self._scan.__enter__()
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self._scan.__exit__(*exc)

    def close(self) -> None:
        self._scan.close()


class CallCounter:
    """Counts the file, process and chain-build work of the block it wraps.

    Contract: `with CallCounter() as c: fn()` then read `c.counts` (keys `_COUNT_KEYS`) and `c.stats`.
    `sys.addaudithook` cannot be removed, so one hook is installed per process and gated on `_active`;
    `os.stat`, `os.lstat`, `os.scandir` and the chain builder are swapped for counting wrappers on entry and restored on exit."""

    _installed = False
    _active: Optional["CallCounter"] = None

    def __init__(self) -> None:
        self.counts: Dict[str, int] = {key: 0 for key in _COUNT_KEYS}
        self._restore: list = []

    @property
    def stats(self) -> int:
        return self.counts["os_stats"] + self.counts["dir_entry_stats"]

    @staticmethod
    def _hook(event: str, args: tuple) -> None:
        active = CallCounter._active
        if active is None:
            return
        counts = active.counts
        if event == "open":
            counts["opens"] += 1
        elif event in _LISTING_EVENTS:
            counts["listings"] += 1
        elif event in _SPAWN_EVENTS:
            counts["process_starts"] += 1
            if _is_python_start(event, args):
                counts["python_children"] += 1

    def _wrap_os_call(self, name: str, key: str) -> None:
        real = getattr(os, name)
        counts = self.counts

        def counted(*a: Any, **kw: Any) -> Any:
            counts[key] += 1
            return real(*a, **kw)

        setattr(os, name, counted)
        self._restore.append((os, name, real))

    def __enter__(self) -> "CallCounter":
        if not CallCounter._installed:
            sys.addaudithook(CallCounter._hook)
            CallCounter._installed = True
        for name in ("stat", "lstat"):
            self._wrap_os_call(name, "os_stats")
        real_scandir = os.scandir
        self._restore.append((os, "scandir", real_scandir))
        os.scandir = lambda *a, **kw: _CountedScandir(real_scandir(*a, **kw), self)  # type: ignore[assignment]
        from coordinator_core.bash_guards import dispatch

        real_build = getattr(dispatch, "_build_guard_chain", None)
        if real_build is not None:
            counts = self.counts

            def counted_build(*a: Any, **kw: Any) -> Any:
                counts["chain_builds"] += 1
                return real_build(*a, **kw)

            dispatch._build_guard_chain = counted_build  # type: ignore[assignment]
            self._restore.append((dispatch, "_build_guard_chain", real_build))
        CallCounter._active = self
        return self

    def __exit__(self, *exc: object) -> None:
        CallCounter._active = None
        for owner, name, real in reversed(self._restore):
            setattr(owner, name, real)
        self._restore.clear()


def seed_expired_tokens(root: Path, count: int) -> Path:
    """Write `count` expired run-token records into `root`'s token directory under the settings home; returns it."""
    from coordinator_core.ops.dispatch_emit.engine_record_home import engine_record_dir

    home = engine_record_dir(root)
    if home is None:
        raise RuntimeError(f"no git common dir under {root}")
    directory = home / _TOKEN_DIR
    directory.mkdir(parents=True, exist_ok=True)
    minted = time.time() - _EXPIRED_AGE_SECONDS
    for i in range(count):
        run_id = f"ask-20260101T{i // 3600 % 24:02d}{i // 60 % 60:02d}{i % 60:02d}-{i:06x}"
        record = {
            "run_id": run_id,
            "sha256": f"{i:064x}",
            "script_path": f"scratch/warp/{run_id}/run.py",
            "minted_at": minted - i,
            "session_id": f"other-session-{i}",
            "kind": "ask",
        }
        (directory / f"{run_id}.json").write_text(json.dumps(record), encoding="utf-8")
    quiet = time.time_ns() - _QUIET_AGE_SECONDS * 10**9
    os.utime(directory, ns=(quiet, quiet))
    return directory


def build_probe_fixture(root: Path, tokens: int = TOKEN_POPULATION) -> Dict[str, Any]:
    """A throwaway repo with `AGENTS.md`, `tokens` expired run tokens, and the Bash payload of `COMMAND`."""
    fx = _build_fixture(root)
    (root / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
    fx["token_dir"] = seed_expired_tokens(root, tokens) if tokens else None
    fx["payload"] = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": COMMAND},
        "session_id": SESSION_ID,
        "cwd": str(root),
    }
    return fx


def _op_call(payload: Dict[str, Any]) -> Callable[[], None]:
    from coordinator_core.warm.entry_seam import reentrant_dispatch

    def one() -> None:
        reentrant_dispatch(OP_PREUSE_BASH, payload)

    return one


def warm_up(one: Callable[[], None], calls: int = WARMUP_CALLS) -> None:
    for _ in range(calls):
        one()


def count_call(one: Callable[[], Any]) -> Dict[str, int]:
    """Counts of ONE call of `one`, plus `stats` (`os_stats` + `dir_entry_stats`)."""
    with CallCounter() as counter:
        one()
    return {**counter.counts, "stats": counter.stats}


def measure_whole_dispatch(payload: Dict[str, Any], cwd: str, k: int = 3) -> Dict[str, Any]:
    """CPU of the installed PreToolUse chain for `payload` (`hook-dispatch.py`, children included), net of the wrapper.

    Returns `{"available": False, "reason": ...}` when no plugin install is found."""
    from coordinator_core.benchmarks.cold_guard_path_cost import WRAPPER_SOURCE, measure_batched, net_cost
    from coordinator_core.subagent_sandbox.plugin_root import resolve_plugin_root

    plugin_root = resolve_plugin_root()
    script = Path(plugin_root) / "hooks" / "scripts" / "hook-dispatch.py" if plugin_root else None
    if script is None or not script.is_file():
        return {"available": False, "reason": "no installed hook-dispatch.py"}
    from coordinator_core.temp_layout import managed_temp_dir

    with managed_temp_dir(prefix="bash-guard-whole-") as td:
        payload_path = Path(td) / "payload.json"
        payload_path.write_text(json.dumps(payload), encoding="utf-8")
        out_path = Path(td) / "out.txt"
        env = {**os.environ, "CLAUDE_PLUGIN_ROOT": str(plugin_root)}
        base = [sys.executable, "-c", WRAPPER_SOURCE]
        floor = measure_batched(base + ["noop", str(out_path), str(payload_path)], env, cwd, k, 1)
        gross = measure_batched(
            base + ["door", str(out_path), str(payload_path), sys.executable, str(script), "PreToolUse"], env, cwd, k, 1
        )
    net = net_cost(gross, floor)
    return {"available": True, "whole_dispatch_ms": net["process_ms"], "spawns": net["spawns"], "rc": gross["rc"], "k": k}


def measure(tokens: int = TOKEN_POPULATION, counts_only: bool = False, whole: bool = False) -> Dict[str, Any]:
    """One probe run: fixture, warm-up, the timed `cpu_ms`, then the counted call."""
    from coordinator_core.benchmarks import fixture_settings_home
    from coordinator_core.temp_layout import managed_temp_dir

    with managed_temp_dir(prefix="bash-guard-call-cost-") as td:
        with fixture_settings_home(td):
            root = Path(td).resolve() / "repo"
            root.mkdir()
            fx = build_probe_fixture(root, tokens)
            one = _op_call(fx["payload"])
            warm_up(one)
            cpu_ms = None if counts_only else in_process_time_ms(one)["process_time_ms"]
            counts = count_call(one)
            whole_row = measure_whole_dispatch(fx["payload"], str(root)) if whole else None
    result: Dict[str, Any] = {"command": COMMAND, "tokens": tokens, "cpu_ms": cpu_ms, "bar_ms": CPU_BAR_MS, **counts}
    if whole_row is not None:
        result["whole"] = whole_row
    return result


def exit_code(result: Dict[str, Any]) -> int:
    """1 when `cpu_ms` is above `CPU_BAR_MS`, else 0 (a run without a timing, `--counts-only`, is 0)."""
    cpu = result.get("cpu_ms")
    return 1 if cpu is not None and cpu > CPU_BAR_MS else 0


def format_report(result: Dict[str, Any]) -> str:
    cpu = result["cpu_ms"]
    lines = [
        f"command={result['command']!r} tokens={result['tokens']} bar={result['bar_ms']:.0f}ms (process CPU, never wall)",
        f"cpu_ms={'n/a' if cpu is None else format(cpu, '.1f')} opens={result['opens']} stats={result['stats']} "
        f"(os_stat={result['os_stats']} dir_entry={result['dir_entry_stats']}) listings={result['listings']} "
        f"chain_builds={result['chain_builds']} python_children={result['python_children']} "
        f"process_starts={result['process_starts']}",
    ]
    whole = result.get("whole")
    if whole is not None:
        if whole["available"]:
            lines.append(f"whole_dispatch_ms={whole['whole_dispatch_ms']} spawns={whole['spawns']} rc={whole['rc']}")
        else:
            lines.append(f"whole_dispatch_ms=n/a ({whole['reason']})")
    return "\n".join(lines)


def main(argv: Optional[list] = None) -> int:
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tokens", type=int, default=TOKEN_POPULATION)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--counts-only", action="store_true", help="skip the timed CPU figure")
    parser.add_argument("--whole", action="store_true", help="also bill the installed PreToolUse chain")
    args = parser.parse_args(argv)
    result = measure(tokens=args.tokens, counts_only=args.counts_only, whole=args.whole)
    print(json.dumps(result, indent=2, default=str) if args.json else format_report(result))
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
