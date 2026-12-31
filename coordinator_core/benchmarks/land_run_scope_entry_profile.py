"""Profile the `land_deadline.scope_entry` span of a real `dispatch.land_run` replay.

`scope_entry` is the pseudo-leg from `land_deadline.scope` entry to the FIRST `land_deadline.check`
or `mark`. This script replays a recorded run through `land_run_leg_budget_profile`'s
`--real-record` machinery (throwaway clone, nothing committed) and ends the op at that first
boundary by raising `StopAtFirstCheck`, so the whole measured span is the scope_entry leg.

One JSON row, axis `land_deadline.scope_entry`:
  process_time_ms   thread CPU from scope entry to the first boundary (`land_deadline._cpu`)
  child_cpu_ms      children CPU over the same span (0.0 where `resource` is absent, i.e. Windows)
  spawns            `spawn_counter.scope_spawns()` delta over the span
  elapsed_ms        wall time over the span
  off_cpu_ms        `elapsed_ms - process_time_ms`, split into `spawn_wait_ms` (union of the spawns'
                    start-to-reap wall) and `other_wait_ms` (the rest: locks, file waits, peer load)
  first_check       the leg name at which the span ended
  spawn_sites       per spawn: argv head (first 3), calling frame, wall ms, and a short caller chain
  hypothesis        thread CPU, wall and spawns inside `peer_hunk_gate.co_declared_peer_holds`
  top_functions     cProfile top-20 by cumulative thread CPU; `top_self` is the top-20 by own time
  prefix_legs       every leg from scope entry to `--through` (default `land_run.script_read`), scope_entry
                    first; `prefix_total` sums them; `--first-boundary-only` ends at the first boundary

    python coordinator_core/benchmarks/land_run_scope_entry_profile.py --real-record <run_id> [--json]
        [--source-repo PATH] [--halted-scale K] [--cold-parse] [--through LEG | --first-boundary-only]

Exit 0 when the `prefix_total` `process_time_ms + child_cpu_ms` is under `SCOPE_ENTRY_BAR_MS`, 1 otherwise.
"""

from __future__ import annotations

import argparse
import cProfile
import json
import pstats
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Generator

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home  # noqa: E402
from coordinator_core.benchmarks import land_run_leg_budget_profile as replay  # noqa: E402

SCOPE_ENTRY_BAR_MS = 200.0
SCOPE_ENTRY_AXIS = "land_deadline.scope_entry"
PREFIX_END_LEG = "land_run.script_read"
HYPOTHESIS_FN = "co_declared_peer_holds"
CHAIN_DEPTH = 4
TOP_N = 20
_HERE = Path(__file__).resolve()


class StopAtFirstCheck(BaseException):
    """Raised at the first `land_deadline.check`/`mark` after scope entry (BaseException, like
    `LandDeadlineExceeded`: no `except Exception` in the op swallows it)."""


@dataclass
class SpawnSite:
    """One child spawn made inside the span."""

    argv_head: list
    site: str
    chain: list
    leg: str = SCOPE_ENTRY_AXIS
    wall_ms: float = 0.0
    start: float = field(default=0.0, repr=False)
    end: float = field(default=0.0, repr=False)


def argv_head(args: object) -> list:
    """The first three argv words of a `Popen` `args` value, as strings."""
    if isinstance(args, (list, tuple)):
        return [str(a) for a in args[:3]]
    return str(args).split()[:3]


def caller_frames(frame, depth: int = CHAIN_DEPTH) -> list:
    """`path:function:line` for the nearest `depth` frames above `frame` outside this file, `subprocess.py`
    and `contextlib.py`, repo paths made repo-relative."""
    out = []
    while frame is not None and len(out) < depth:
        path = Path(frame.f_code.co_filename)
        if path.name not in {"subprocess.py", "contextlib.py", _HERE.name}:
            try:
                shown = path.resolve().relative_to(_REPO).as_posix()
            except (ValueError, OSError):
                shown = path.name
            out.append(f"{shown}:{frame.f_code.co_name}:{frame.f_lineno}")
        frame = frame.f_back
    return out


def merged_wall_ms(spans: list) -> float:
    """Total wall of `(start, end)` intervals in seconds-as-floats, overlaps counted once, in ms."""
    total, cur_end, cur_start = 0.0, None, None
    for start, end in sorted(spans):
        if cur_end is None or start > cur_end:
            if cur_end is not None:
                total += cur_end - cur_start
            cur_start, cur_end = start, end
        else:
            cur_end = max(cur_end, end)
    if cur_end is not None:
        total += cur_end - cur_start
    return total * 1000.0


def split_off_cpu(elapsed_ms: float, cpu_ms: float, spawn_spans: list) -> dict:
    """Attribute the off-CPU remainder (`elapsed - cpu`, floored at 0) to spawn waits vs other waits."""
    off = max(0.0, elapsed_ms - cpu_ms)
    spawn_wait = min(off, merged_wall_ms(spawn_spans))
    return {"off_cpu_ms": round(off, 3), "spawn_wait_ms": round(spawn_wait, 3), "other_wait_ms": round(off - spawn_wait, 3)}


class ScopeEntryRecorder:
    """State of one scope_entry measurement: set by `on_enter`, closed by `on_first_boundary`."""

    def __init__(self, land_deadline, through: str | None = None) -> None:
        self.ld = land_deadline
        self.through = through
        self.entered = False
        self.closed = False
        self.first_check = None
        self.through_reached = False
        self.current_leg = SCOPE_ENTRY_AXIS
        self.legs: dict = {}
        self._leg_begin: tuple = ()
        self.sites: list = []
        self.profile = cProfile.Profile(time.thread_time)
        self.hypothesis = {"calls": 0, "process_time_ms": 0.0, "elapsed_ms": 0.0, "spawns": 0}
        self._begin: tuple = ()
        self._end: tuple = ()

    def _sample(self) -> tuple:
        from coordinator_core.telemetry import spawn_counter

        return (self.ld._cpu(), self.ld._child_cpu(), self.ld._now(), spawn_counter.scope_spawns())

    def on_enter(self) -> None:
        if self.entered:
            return
        self.entered = True
        self._begin = self._leg_begin = self._sample()
        self.profile.enable()

    def on_first_boundary(self, leg: str) -> None:
        """A `check`/`mark` boundary: closes the running leg; ends the op at the first boundary, or at
        `through` when set (legs between are recorded)."""
        if not self.recording:
            return
        now = self._sample()
        b = self._leg_begin
        acc = self.legs.setdefault(self.current_leg, {"leg": self.current_leg, "process_time_ms": 0.0, "child_cpu_ms": 0.0, "spawns": 0, "elapsed_ms": 0.0})
        acc["process_time_ms"] += (now[0] - b[0]) * 1000.0
        acc["child_cpu_ms"] += (now[1] - b[1]) * 1000.0
        acc["elapsed_ms"] += (now[2] - b[2]) * 1000.0
        acc["spawns"] += now[3] - b[3]
        self.current_leg, self._leg_begin = leg, now
        if self.first_check is None:
            self.first_check, self._end = leg, now
        if self.through is None or leg == self.through:
            self.profile.disable()
            self.closed = True
            self.through_reached = self.through is not None
            raise StopAtFirstCheck(leg)

    @property
    def recording(self) -> bool:
        return self.entered and not self.closed

    def row(self) -> dict:
        """The `land_deadline.scope_entry` row; zeros with `first_check` None when the span never closed."""
        b, e = self._begin or (0.0, 0.0, 0.0, 0), self._end or (0.0, 0.0, 0.0, 0)
        cpu_ms, child_ms = (e[0] - b[0]) * 1000.0, (e[1] - b[1]) * 1000.0
        elapsed_ms = (e[2] - b[2]) * 1000.0
        spawn_spans = [(s.start, s.end) for s in self.sites if s.end]
        row = {
            "axis": SCOPE_ENTRY_AXIS,
            "process_time_ms": round(cpu_ms, 3),
            "child_cpu_ms": round(child_ms, 3),
            "spawns": e[3] - b[3],
            "elapsed_ms": round(elapsed_ms, 3),
            "first_check": self.first_check,
            "spawn_sites": [
                {"leg": s.leg, "argv_head": s.argv_head, "site": s.site, "chain": s.chain, "wall_ms": round(s.wall_ms, 3)}
                for s in self.sites
            ],
            "hypothesis": {"fn": f"peer_hunk_gate.{HYPOTHESIS_FN}", **{k: round(v, 3) if isinstance(v, float) else v for k, v in self.hypothesis.items()}},
        }
        row.update(split_off_cpu(elapsed_ms, cpu_ms, spawn_spans))
        legs = [{k: round(v, 3) if isinstance(v, float) else v for k, v in leg.items()} for leg in self.legs.values()]
        row["through"] = self.through
        row["through_reached"] = self.through_reached
        row["prefix_legs"] = legs
        row["prefix_total"] = {
            "process_time_ms": round(sum(leg["process_time_ms"] for leg in self.legs.values()), 3),
            "child_cpu_ms": round(sum(leg["child_cpu_ms"] for leg in self.legs.values()), 3),
            "spawns": sum(leg["spawns"] for leg in self.legs.values()),
            "elapsed_ms": round(sum(leg["elapsed_ms"] for leg in self.legs.values()), 3),
        }
        row["top_functions"], row["top_self"] = self.tops()
        return row

    def tops(self) -> tuple:
        try:
            stats = getattr(pstats.Stats(self.profile), "stats")
        except TypeError:  # nothing was profiled
            return [], []
        rows = []
        for (fname, line, name), (_cc, nc, tt, ct, _c) in stats.items():
            f = fname.replace("\\", "/")
            if "coordinator_core/" in f:
                f = f.split("coordinator_core/", 1)[1]
            rows.append((float(ct), float(tt), nc, f"{f}:{line}:{name}"))

        def shaped(picked: list) -> list:
            return [{"cum_ms": round(ct * 1000, 1), "self_ms": round(tt * 1000, 1), "calls": nc, "fn": fn} for ct, tt, nc, fn in picked]

        return (
            shaped(sorted(rows, key=lambda r: -r[0])[:TOP_N]),
            shaped(sorted(rows, key=lambda r: -r[1])[:TOP_N]),
        )


def install(rec: ScopeEntryRecorder) -> Callable[[], None]:
    """Patch `land_deadline.scope/check/mark`, `Popen` and the hypothesis function; returns the undo."""
    from coordinator_core.ops.dispatch_emit import land_deadline, peer_hunk_gate

    real_scope, real_check, real_mark = land_deadline.scope, land_deadline.check, land_deadline.mark
    real_init, real_wait, real_comm = subprocess.Popen.__init__, subprocess.Popen.wait, subprocess.Popen.communicate
    real_holds = getattr(peer_hunk_gate, HYPOTHESIS_FN, None)
    sites_by_proc: dict = {}

    @contextmanager
    def scope(*a: Any, **k: Any) -> Generator[None]:
        with real_scope(*a, **k):
            rec.on_enter()
            yield

    def check(leg: str) -> None:
        rec.on_first_boundary(leg)
        real_check(leg)

    def mark(leg: str) -> None:
        rec.on_first_boundary(leg)
        real_mark(leg)

    def popen_init(self: Any, *a: Any, **k: Any) -> None:
        if not rec.recording:
            return real_init(self, *a, **k)
        site = SpawnSite(argv_head(a[0] if a else k.get("args")), "", [], leg=rec.current_leg, start=time.perf_counter())
        chain = caller_frames(sys._getframe(1))
        site.chain, site.site = chain, chain[0] if chain else ""
        rec.sites.append(site)
        sites_by_proc[id(self)] = site
        try:
            return real_init(self, *a, **k)
        finally:
            site.wall_ms = (time.perf_counter() - site.start) * 1000.0

    def _reaped(self: Any, fn: Callable, *a: Any, **k: Any) -> Any:
        try:
            return fn(self, *a, **k)
        finally:
            site = sites_by_proc.get(id(self))
            if site is not None and not site.end and self.returncode is not None:
                site.end = time.perf_counter()
                site.wall_ms = (site.end - site.start) * 1000.0

    def wait(self: Any, *a: Any, **k: Any) -> Any:
        return _reaped(self, real_wait, *a, **k)

    def communicate(self: Any, *a: Any, **k: Any) -> Any:
        return _reaped(self, real_comm, *a, **k)

    def holds(*a: Any, **k: Any) -> Any:
        assert real_holds is not None
        if not rec.recording:
            return real_holds(*a, **k)
        t0, c0, s0 = time.perf_counter(), time.thread_time(), rec._sample()[3]
        try:
            return real_holds(*a, **k)
        finally:
            h = rec.hypothesis
            h["calls"] += 1
            h["elapsed_ms"] += (time.perf_counter() - t0) * 1000.0
            h["process_time_ms"] += (time.thread_time() - c0) * 1000.0
            h["spawns"] += rec._sample()[3] - s0

    for name, fn in (("scope", scope), ("check", check), ("mark", mark)):
        setattr(land_deadline, name, fn)
    subprocess.Popen.__init__, subprocess.Popen.wait, subprocess.Popen.communicate = popen_init, wait, communicate
    if real_holds is not None:
        setattr(peer_hunk_gate, HYPOTHESIS_FN, holds)

    def undo() -> None:
        for name, fn in (("scope", real_scope), ("check", real_check), ("mark", real_mark)):
            setattr(land_deadline, name, fn)
        subprocess.Popen.__init__, subprocess.Popen.wait, subprocess.Popen.communicate = real_init, real_wait, real_comm
        if real_holds is not None:
            setattr(peer_hunk_gate, HYPOTHESIS_FN, real_holds)

    return undo


def profile_scope_entry(call, root: Path, base: str, through: str | None = None) -> dict:
    """Run `call(root, base)` (a `dispatch.land_run` invocation) and return the scope_entry row, ended at
    the first boundary or, with `through`, at that leg's boundary (the legs between are `prefix_legs`);
    `outcome` is `stopped_at_first_check`, `completed` or `raised:<type>`."""
    from coordinator_core.ops.dispatch_emit import land_deadline

    rec = ScopeEntryRecorder(land_deadline, through)
    undo = install(rec)
    outcome = "completed"
    try:
        call(root, base)
    except StopAtFirstCheck:
        outcome = "stopped_at_first_check"
    except BaseException as exc:  # noqa: BLE001 -- a raised op is a row, not a crash of the harness
        outcome = f"raised:{type(exc).__name__}"
    finally:
        undo()
        rec.profile.disable()
    row = rec.row()
    row["outcome"] = outcome
    return row


def run_real_record(run_id: str, source_root: Path, halted_scale: int = 1, seed_verdicts: bool = True, through: str | None = None) -> dict:
    """Replay `run_id`'s `land_run` in a throwaway clone of `source_root`, ended at the first
    `land_deadline` boundary after scope entry (or at `through`); returns the scope_entry row."""
    from coordinator_core.ops.dispatch_emit import land_run
    from coordinator_core.session import core as session_core

    declare_benchmark_origin()
    replay._bind_session()
    params = replay.real_record_params(source_root, run_id)
    with ExitStack() as stack:
        clone = replay.enter_record_fixture(stack, source_root, params, prefix="lrse", label="land_run scope_entry")
        replay.seed_real_record(source_root, clone, run_id, stack)
        halted_in_window = replay.scale_halted_runs(clone, halted_scale)
        if seed_verdicts:
            replay.seed_parse_verdicts(clone)
        session_core.init(replay.SELF, cwd=str(clone))

        def call(root: Path, _base: str) -> dict:
            setattr(land_run, "_launch_close_job", lambda *a, **k: True)
            return land_run._handler(dict(params), repo_root=root / ".git")

        row = profile_scope_entry(call, clone, params["run_base_sha"], through)
    row["run_id"] = run_id
    row["halted_in_window"] = halted_in_window
    row["halted_scale"] = halted_scale
    return row


def render(row: dict) -> str:
    total = row["process_time_ms"] + row["child_cpu_ms"]
    out = [
        f"{row['axis']}: {total:.1f}ms cpu+child ({row['process_time_ms']:.1f} thread, {row['child_cpu_ms']:.1f} child), "
        f"{row['spawns']} spawns, {row['elapsed_ms']:.1f}ms elapsed, first check {row['first_check']}, outcome {row.get('outcome')}",
        f"  off-cpu {row['off_cpu_ms']:.1f}ms = spawn waits {row['spawn_wait_ms']:.1f} + other waits {row['other_wait_ms']:.1f}",
        f"  hypothesis {row['hypothesis']}",
    ]
    for leg in row["prefix_legs"]:
        out.append(f"  leg {leg['leg']}: {leg['process_time_ms'] + leg['child_cpu_ms']:.1f}ms cpu+child, {leg['spawns']} spawns, {leg['elapsed_ms']:.1f}ms elapsed")
    t = row["prefix_total"]
    out.append(f"  prefix through {row['through']} (reached {row['through_reached']}): {t['process_time_ms'] + t['child_cpu_ms']:.1f}ms cpu+child, {t['spawns']} spawns, {t['elapsed_ms']:.1f}ms elapsed")
    for s in row["spawn_sites"]:
        out.append(f"  spawn {s['wall_ms']:8.1f}ms {' '.join(s['argv_head'])[:60]}  @ {s['site']}")
    for f in row["top_functions"]:
        out.append(f"  [cum] {f['cum_ms']:8.1f} cum {f['self_ms']:8.1f} self {f['calls']:6d}x {f['fn']}")
    return "\n".join(out)


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--real-record", required=True, metavar="RUN_ID", help="replay a recorded run read-only")
    ap.add_argument("--source-repo", default=str(_REPO), help="repo whose HEAD and run record the replay clones")
    ap.add_argument("--halted-scale", type=int, default=1, metavar="K")
    ap.add_argument("--cold-parse", action="store_true", help="skip seeding the parse-verdict cache")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--through", default=PREFIX_END_LEG, metavar="LEG", help="end the span at this leg's boundary, recording every leg before it")
    ap.add_argument("--first-boundary-only", action="store_true", help="end at the first boundary (scope_entry alone)")
    args = ap.parse_args(argv)
    through = None if args.first_boundary_only else args.through
    with tempfile.TemporaryDirectory(prefix="lrse-home-") as home, fixture_settings_home(home):
        row = run_real_record(args.real_record, Path(args.source_repo), args.halted_scale, not args.cold_parse, through)
    print(json.dumps(row, indent=1) if args.json else render(row))
    total = row["prefix_total"]
    return 0 if total["process_time_ms"] + total["child_cpu_ms"] < SCOPE_ENTRY_BAR_MS else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
