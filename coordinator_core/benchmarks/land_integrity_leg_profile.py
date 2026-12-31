"""Process-time, spawn and byte profile of the `land_run_halt._land.integrity` leg over N foreign dirty paths.

One default-param `dispatch.land_run` of a `review_blocked` halt (the envelope that lands the run's measured
own set, so `close_landing` runs), resolved through the op registry, over a fixture repo whose tree carries N
foreign dirty tracked paths outside the run's footprint plus the run's own 3 paths. Most foreign paths and all
of the run's are first-party `.py` modules that import each other. The leg's cost is read from the production
meter, `land_deadline.leg_costs()`, summed from the `land_run_halt._land.integrity` leg up to (not
including) `land_run_halt._land.commit`, nested legs included; a `nothing_to_commit` return ends the leg at
the end of `_land`. Wall clock is never recorded. One JSON row per N:
`{axis, dirty_paths, integrity_ms, spawns, spawn_argv_top, attribution, bytes_read, child_cpu_ms, outcome,
committed, py_paths, legs}`.

    python coordinator_core/benchmarks/land_integrity_leg_profile.py [--dirty-paths N ...] [--attribute]
        [--mirror-dirty ROOT]

`--dirty-paths` repeats; the default is `10` and `110`. `--attribute` adds a cProfile top-15 of
`coordinator_core` functions over the leg (taken on a second, separate fixture so the profiler never inflates
`integrity_ms`) and the spawn argv grouping. `--touched-share S` (default 1.0, the shape the field incident had) records that fraction of the
foreign paths in the run session's touch record, the set `halted_record_eviction._run_written` reads; 0
leaves the integrity leg flat and is the control. `--mirror-dirty ROOT` reads ROOT's dirty path list (read-only
`git status`, tracked paths only) and adds one row reproducing its count and `.py` share. Exit 2 when the largest row's
`integrity_ms` is at or over `BAR_MS`, or its `spawns` or `bytes_read` exceed the smallest row's. The fixture
lives in the throwaway folder and is removed on exit; the settings home is pinned inside it. Launch it with the
repo's BLAS thread-cap environment.
"""

from __future__ import annotations

import argparse
import collections
import cProfile
import json
import os
import pstats
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home  # noqa: E402

AXIS = "land_run_halt._land.integrity"
INTEGRITY_LEG = "land_run_halt._land.integrity"
COMMIT_LEG = "land_run_halt._land.commit"
BAR_MS = 500.0
DEFAULT_DIRTY_PATHS = (10, 110)
PY_SHARE = 0.85
OWN_PATHS = ("pkg/own_mod.py", "pkg/tests/test_own_mod.py", "pkg/own_user.py")
TOP_FUNCTIONS = 15
TOP_ARGV = 5
TOUCHED_SHARE = 1.0
SESSION = "5e1f0000-0000-4000-8000-0000000000c1"
WARMUP_DIRTY_PATHS = 2
TEARDOWN_ATTEMPTS = 4
BLOCKED = {"halted": "review_blocked", "blocker": "failing_test", "failing": ["pkg/tests/test_own_mod.py::test_x"]}


@dataclass
class IntegrityRow:
    """One measured N. `integrity_ms` is thread CPU of the integrity span from `land_deadline.leg_costs()`;
    `spawns` and `bytes_read` come from the same ledger; `spawn_argv_top` groups the span's spawned argv."""

    axis: str
    dirty_paths: int
    integrity_ms: float = 0.0
    spawns: int = 0
    spawn_argv_top: list = field(default_factory=list)
    attribution: dict = field(default_factory=dict)
    bytes_read: int = 0
    child_cpu_ms: float = 0.0
    outcome: str = ""
    committed: bool = False
    py_paths: int = 0
    touched_paths: int = 0
    legs: list = field(default_factory=list)


def _git(root: Path, *args: str) -> None:
    from coordinator_core.git.run import run_git

    done = run_git(list(args), cwd=str(root))
    if done.returncode != 0:
        raise subprocess.CalledProcessError(done.returncode, ["git", *args], done.stderr)


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def _foreign_source(i: int, edited: bool) -> str:
    """A first-party module importing its predecessor; every third carries a call-shaped string literal."""
    lines = ['"""Foreign module."""', ""]
    if i:
        lines += [f"from foreign import m{i - 1:04d}", ""]
    lines += [f"VALUE_{i} = {i}", "", "", f"def fn_{i}(x):", f'    return x + {i}  # "call(x)"', ""]
    if i % 3 == 0:
        lines += [f'GREETING_{i} = "emit_{i}(1)"', ""]
    if edited:
        lines += [f"EDITED_{i} = True", ""]
    return "\n".join(lines)


def _split(count: int, py_share: float) -> tuple:
    py = min(count, round(count * py_share))
    return py, count - py


def build_fixture(workdir: Path, dirty_paths: int, py_share: float = PY_SHARE, touched_share: float = 0.0) -> tuple:
    """A git repo `workdir/repo` whose tree carries `dirty_paths` foreign dirty tracked paths (`py_share` of
    them `.py`, the rest `.md`) beside the run's own `OWN_PATHS`: a source and its test and a user, declared
    by chunk C1, edited past HEAD, under a `review_blocked` halt. `touched_share` of the foreign paths also
    sit in the run session's touch record (0.0: none). Returns `(root, run_id, params)`."""
    from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker

    root = workdir / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    for key, value in (("user.email", "t@example.com"), ("user.name", "t"), ("core.autocrlf", "false"), ("commit.gpgsign", "false")):
        _git(root, "config", key, value)
    py, docs = _split(dirty_paths, py_share)
    _write(root, "docs/plans/seed.md", "seed\n")
    _write(root, "archive/.keep", "onboarded\n")  # `repo_standing.is_onboarded`: an unonboarded repo withholds every run artifact
    _write(root, "foreign/__init__.py", "")
    _write(root, "pkg/__init__.py", "")
    _write(root, "pkg/tests/__init__.py", "")
    for i in range(py):
        _write(root, f"foreign/m{i:04d}.py", _foreign_source(i, edited=False))
    for i in range(docs):
        _write(root, f"docs/foreign{i:04d}.md", f"# foreign {i}\n")
    _write(root, OWN_PATHS[0], 'OLD = 1\nEMIT = "go(1)"\n')
    _write(root, OWN_PATHS[2], "from pkg import own_mod\n\n\ndef use():\n    return own_mod.OLD\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")

    run_id = f"ask-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-aaaaaa"
    for name in ("ask.md", "run.json"):
        _write(root, f"{RECORD_DIR_ROOT}/{run_id}/{name}", "{}\n" if name == "run.json" else f"{name}\n")
    _write(root, "reports/C1.md", "DONE: C1\n")
    marker = render_marker(CommitRequest(
        chunks=(ChunkCommit(id="C1", title="C1", paths=OWN_PATHS, report="reports/C1.md"),),
        session_id=None, repo_root=None, plan_path=None,
    ))
    _write(root, "run.mjs", f"{marker}\n")

    _write(root, OWN_PATHS[0], 'OLD = 1\nNEW = 2\nEMIT = "go(1)"\n')
    _write(root, OWN_PATHS[1], "from pkg import own_mod\n\n\ndef test_x():\n    assert own_mod.NEW == 2\n")
    chain_head = f"from foreign import m{py - 1:04d}\n" if py else ""
    _write(root, OWN_PATHS[2], f"from pkg import own_mod\n{chain_head}\n\ndef use():\n    return own_mod.NEW\n")
    for i in range(py):
        _write(root, f"foreign/m{i:04d}.py", _foreign_source(i, edited=True))
    for i in range(docs):
        _write(root, f"docs/foreign{i:04d}.md", f"# foreign {i}\n\nedited\n")
    params = {"script_path": "run.mjs", "run_id": run_id, HALTED_RECORD_PARAM: dict(BLOCKED)}
    touched = [f"foreign/m{i:04d}.py" for i in range(py)] + [f"docs/foreign{i:04d}.md" for i in range(docs)]
    touched = touched[:round(len(touched) * touched_share)]
    if touched:
        _touch_record(root, run_id, [*OWN_PATHS, *touched])
        params["session_id"] = SESSION
    return root, run_id, params


def _touch_record(root: Path, run_id: str, rels: Sequence[str]) -> None:
    """Record `rels` as written by session `SESSION` since the run was submitted, the engine's touch record
    that `halted_record_eviction._run_written` reads as the run's written set."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
    from coordinator_core.session import core as session_core
    from coordinator_core.session import scope as session_scope
    from coordinator_core.session import touch_record
    from coordinator_core.session_hub_path import session_dir_for

    _write(root, f"{RUN_DIR_ROOT}/{run_id}/submission.json", json.dumps({"submitted_at": time.time() - 60.0}))
    session_core.init(SESSION, cwd=str(root))
    sink = touch_record.sink_path(session_dir_for(root / ".git", SESSION))
    for rel in rels:
        session_scope.touch(SESSION, rel, cwd=str(root), kind="w")
        touch_record.append_event(
            sink, session_id=SESSION, agent_id=None, verb="T", path=rel,
            content_hash=touch_record.compute_content_hash(root / rel), kind="w",
        )


def mirror_shape(root: Path) -> tuple:
    """`(dirty_count, py_share)` of `root`'s dirty paths from a read-only `git status`; `(0, PY_SHARE)` when clean."""
    from coordinator_core.git.run import run_git

    done = run_git(["--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=no"], cwd=str(root))
    if done.returncode != 0:
        raise RuntimeError(f"git status failed in {root}: {done.stderr}")
    entries = [e for e in done.stdout.split("\0") if e]
    paths = []
    skip = False
    for e in entries:
        if skip:  # the origin half of a rename or copy entry
            skip = False
            continue
        paths.append(e[3:])
        skip = e[:1] in "RC" or e[1:2] in "RC"
    if not paths:
        return 0, PY_SHARE
    return len(paths), sum(p.endswith(".py") for p in paths) / len(paths)


def _span(legs: Sequence[dict]) -> list:
    """The ledger legs from the integrity leg up to, not including, the commit leg."""
    out, inside = [], False
    for entry in legs:
        if entry["leg"] == INTEGRITY_LEG:
            inside = True
        elif entry["leg"] == COMMIT_LEG:
            break
        if inside:
            out.append(entry)
    return out


def _top_functions(prof: cProfile.Profile) -> list:
    rows = []
    for (fname, _line, name), (_cc, nc, tt, ct, _c) in getattr(pstats.Stats(prof), "stats").items():
        f = fname.replace("\\", "/")
        if "coordinator_core/" in f and "benchmarks/" not in f:
            rows.append((ct, f"{f.split('coordinator_core/', 1)[1]}:{name}", nc, tt))
    rows.sort(reverse=True)
    return [{"cum_ms": round(ct * 1000, 1), "fn": fn, "calls": nc, "self_ms": round(tt * 1000, 1)}
            for ct, fn, nc, tt in rows[:TOP_FUNCTIONS]]


def _argv_top(spawned: Sequence[tuple]) -> list:
    """Spawn argv grouped by its first four tokens, most frequent first."""
    groups = collections.Counter(" ".join(argv[:4]) for argv in spawned)
    return [{"argv": a, "count": n} for a, n in groups.most_common(TOP_ARGV)]


def measure(root: Path, params: dict, dirty_paths: int, *, attribute: bool = False, py_paths: int = 0) -> IntegrityRow:
    """Run the halt land once through the registered op and return the integrity leg's row. A raised op
    is a row (`outcome` `raised:<Type>`); `attribute` profiles the span with cProfile."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index, land_deadline, land_run_halt
    from coordinator_core.warm.entry_seam import reentrant_dispatch

    halted_withheld_index.forget_fresh()
    captured: dict = {}
    spawned: list = []
    prof = cProfile.Profile(time.process_time) if attribute else None
    real_land, real_check, real_init = land_run_halt._land, land_deadline.check, subprocess.Popen.__init__

    def open_leg() -> str:
        ledger = land_deadline._LEGS.get() or []
        return ledger[-1][0] if ledger else ""

    def popen_init(self, args, *a, **k) -> None:
        argv = tuple(str(x) for x in args) if isinstance(args, (list, tuple)) else (str(args),)
        spawned.append((open_leg(), argv))
        return real_init(self, args, *a, **k)

    def check(leg: str) -> None:
        real_check(leg)
        if prof is not None and leg == INTEGRITY_LEG:
            prof.enable()
        elif prof is not None and leg == COMMIT_LEG:
            prof.disable()

    def land(*a, **k) -> dict:
        try:
            return real_land(*a, **k)
        finally:
            if prof is not None:
                prof.disable()
            captured["legs"] = land_deadline.leg_costs()

    result, error = None, ""
    land_run_halt._land, land_deadline.check, subprocess.Popen.__init__ = land, check, popen_init
    try:
        result = reentrant_dispatch("dispatch.land_run", dict(params), repo_root=root / ".git")
    except BaseException as exc:  # noqa: BLE001 -- a raised op is a row, not a crash of the harness
        error = type(exc).__name__
    finally:
        land_run_halt._land, land_deadline.check, subprocess.Popen.__init__ = real_land, real_check, real_init
    span = _span(captured.get("legs") or [])
    names = {e["leg"] for e in span}
    reply = result if isinstance(result, dict) else {}
    outcome = f"raised:{error}" if error else (reply.get("refused") or ("committed" if reply.get("committed") else "not-committed"))
    in_span = [argv for leg, argv in spawned if leg in names]
    row = IntegrityRow(
        AXIS, dirty_paths,
        integrity_ms=round(sum(e["process_time_ms"] for e in span), 1),
        spawns=sum(e["spawns"] for e in span),
        spawn_argv_top=_argv_top(in_span),
        bytes_read=sum(e["bytes_read"] for e in span),
        child_cpu_ms=round(sum(e["child_cpu_ms"] for e in span), 1),
        outcome=str(outcome), committed=reply.get("committed") is True, py_paths=py_paths,
        legs=[{"leg": e["leg"], "process_time_ms": e["process_time_ms"], "spawns": e["spawns"], "bytes_read": e["bytes_read"]}
              for e in span],
    )
    if reply.get("error"):
        row.attribution["error"] = str(reply["error"])[:300]
    if prof is not None:
        row.attribution["top_functions"] = _top_functions(prof)
    return row


def _run_once(scratch: Path, dirty_paths: int, py_share: float, *, attribute: bool, label: str,
              touched_share: float = 0.0) -> IntegrityRow:
    from coordinator_core.benchmarks.isolated_clone import CloneTeardownLeak, rmtree_or_raise
    from coordinator_core.temp_layout import mkdtemp_in

    workdir = mkdtemp_in(f"lilp-{label}-", scratch)
    try:
        with fixture_settings_home(workdir):
            root, _run_id, params = build_fixture(workdir, dirty_paths, py_share, touched_share)
            row = measure(root, params, dirty_paths, attribute=attribute, py_paths=_split(dirty_paths, py_share)[0])
            row.touched_paths = round(dirty_paths * touched_share)
            return row
    finally:
        for attempt in range(TEARDOWN_ATTEMPTS):  # a late git-dir write can recreate a removed directory mid-teardown
            try:
                rmtree_or_raise(workdir, label="land-integrity-leg-profile")
                break
            except CloneTeardownLeak:
                if attempt == TEARDOWN_ATTEMPTS - 1:
                    raise
                time.sleep(0.3)


def profile_dirty_paths(dirty_paths: int, scratch: Path, *, attribute: bool, py_share: float = PY_SHARE,
                        touched_share: float = 0.0) -> IntegrityRow:
    """Warm the engine on a tiny fixture, then measure one halt land at `dirty_paths` foreign dirty paths.
    With `attribute`, a second fixture is landed under cProfile and only its attribution is kept."""
    _run_once(scratch, WARMUP_DIRTY_PATHS, py_share, attribute=False, label="warm", touched_share=touched_share)
    row = _run_once(scratch, dirty_paths, py_share, attribute=False, label="cost", touched_share=touched_share)
    if attribute:
        profiled = _run_once(scratch, dirty_paths, py_share, attribute=True, label="attr", touched_share=touched_share)
        row.attribution.update(profiled.attribution)
    return row


def verdict(rows: Sequence[IntegrityRow]) -> Optional[str]:
    """None when the largest row is under `BAR_MS` and its spawns and bytes_read do not exceed the smallest
    row's, else the kill-gate line naming what failed."""
    if not rows:
        return None
    smallest, largest = min(rows, key=lambda r: r.dirty_paths), max(rows, key=lambda r: r.dirty_paths)
    failed = []
    if largest.integrity_ms >= BAR_MS:
        failed.append(f"integrity_ms {largest.integrity_ms} >= {BAR_MS:.0f} at dirty_paths={largest.dirty_paths}")
    if largest.spawns > smallest.spawns:
        failed.append(f"spawns grew {smallest.spawns} -> {largest.spawns}")
    if largest.bytes_read > smallest.bytes_read:
        failed.append(f"bytes_read grew {smallest.bytes_read} -> {largest.bytes_read}")
    return f"KILL-GATE: {AXIS}: " + "; ".join(failed) if failed else None


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dirty-paths", type=int, action="append", metavar="N",
                    help=f"foreign dirty tracked paths in the fixture; repeatable (default {list(DEFAULT_DIRTY_PATHS)})")
    ap.add_argument("--attribute", action="store_true", help="cProfile top-15 coordinator_core functions over the leg")
    ap.add_argument("--mirror-dirty", type=Path, metavar="ROOT",
                    help="add a row with ROOT's dirty path count and .py share (read-only git status)")
    ap.add_argument("--touched-share", type=float, default=TOUCHED_SHARE, metavar="S",
                    help=f"fraction of the foreign dirty paths also in the run session's touch record (default {TOUCHED_SHARE})")
    args = ap.parse_args(argv)
    declare_benchmark_origin()
    os.environ["COORDINATOR_SESSION_ID"] = SESSION
    os.environ.pop("CLAUDE_SESSION_ID", None)
    os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise

    scratch = mkdtemp_for_clone(_REPO, prefix="lilp-run-")
    try:
        rows = [profile_dirty_paths(n, scratch, attribute=args.attribute, touched_share=args.touched_share)
                for n in (args.dirty_paths or DEFAULT_DIRTY_PATHS)]
        if args.mirror_dirty is not None:
            count, share = mirror_shape(args.mirror_dirty.resolve())
            mirrored = profile_dirty_paths(count, scratch, attribute=args.attribute, py_share=share,
                                           touched_share=args.touched_share)
            mirrored.attribution["mirror_of"] = str(args.mirror_dirty.resolve())
            mirrored.attribution["py_share"] = round(share, 3)
            rows.append(mirrored)
    finally:
        rmtree_or_raise(scratch, label="land-integrity-leg-profile")
    print(json.dumps([asdict(r) for r in rows], indent=1))
    failure = verdict(rows)
    if failure:
        print(failure, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
