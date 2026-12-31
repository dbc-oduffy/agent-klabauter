"""Per-leg process-time profile of `dispatch.land_run` with N unlanded sibling runs in flight.

One `dispatch.land_run` of a clean landing at default params, over a fixture whose record dir
carries N fresh sibling runs, each with a minted token, a sizing and a plan spine and no manifest.
Process time is this process plus descendants (`commit_leg_profile._ChildMeter`'s tree figure read
at each leg boundary); wall clock is never recorded. One JSON row per axis:
`{axis, process_time_ms, spawns, spine_parses, attribution, reads}`. `reads` is the count of file
opens (`sys.addaudithook` `open` events) inside the measured span, counted only while the measured
land loop has armed the counter.

Axes:
  dispatch.land_run                          the whole op; over `BAR_MS` it is the kill gate
  land_run.script_read-to-integrity          the `land_run.script_read` leg start to the
                                             `land_run.integrity` leg start (`land_deadline.check`)
  peer_hunk_gate.co_declared_peer_holds      every call of that function inside the op, summed
                                             (`attribution.calls` is the per-call split)
  peer_hunk_gate.sibling_spine               every `_sibling_spines` call inside the op, summed
  land_byte_gate.admit                       the gate acquisition (call to first yield), summed; the
                                             queue wait behind a live holder is wall time, so only its
                                             process time and spawns are figures (`attribution.calls`)
  reverify_park                              one `dispatch.land_run` driven to a mismatch, with a
                                             spawn that launches nothing; `attribution` carries
                                             `parked`, `queued_for_resume`, `leg_record_outcome`
  land_run.receipts                          the `land_run.receipts` mark to the next leg mark (also the
                                             `leg:land_run.receipts` row); `--claims N` scales its fixture

`spine_parses` counts yaml loads of a sizing or a plan spine body. The two `peer_hunk_gate` axes
always carry a cProfile top-20 in `attribution.top_functions`. `--attribute` adds a cProfile
top-20 per other span.

    python coordinator_core/benchmarks/land_run_leg_budget_profile.py [--siblings N] [--tracked N]
        [--chain N] [--claims N] [--json] [--attribute]
    python coordinator_core/benchmarks/land_run_leg_budget_profile.py --real-record <run_id> [--halted-scale K] [--cold-parse] [--json]

`--live-siblings N` runs the measured land_run in its own process while N sibling processes land
their own runs (own session, run, plan, path, checkpoint commit) in the same fixture tree at the
same moment (a go-file barrier), so index locks, record-dir scans and HEAD moves are live. The
measured process is a sibling of the others, never their parent: its figures hold its own tree only.
Rows then add one `leg:<name>` row per `land_deadline.check` leg name in the source census
(`census_legs`) or reached: `process_time_ms`, `spawns` and `reads` run from that leg's check to the next
check (summed over repeat calls); an unreached census leg is `attribution.not_reached`. `--attribute`
then profiles per leg (cProfile top-20 in each leg row), not per `read_to_integrity` span.
The same command appends the `reverify_park` row from a second `dispatch.land_run` on its own fixture.

    python coordinator_core/benchmarks/land_run_leg_budget_profile.py --live-siblings 6 [--json]

`--script-read-bar [--cold-engine]` lands a 372559-byte ask-run script (the 1028da size) and stops at the
`land_run.dirty_scan` mark. Two rows: `leg:land_run.script_read` (the `land_deadline` ledger: thread CPU
`process_time_ms`, `child_cpu_ms` recorded and not added, spawns, one entry per attempt) and
`land_run.script_read-span` (the whole span from the script_read check to the dirty_scan mark: this process
plus descendants, with per-step, import and spawn-site attribution and one entry per attempt). A git argv
spawned inside the span is remeasured once with `process_time.single_invocation_tree_process_time` and
stored on the span as `git_callees`. `--cold-engine` runs the measured land in a fresh `sys.executable`
child that has imported `land_run` and nothing the span imports function-locally; without it the land is
warmed once first. `run_script_read_bar(workdir, cold=...)` is the same call for a test.

`build_halted_shape_fixture(tmp_path, stack)` builds the d26504 landing shape (7 product `.py` under
`coordinator_core/ops/dispatch_emit` plus a `docs/research` `.md`, peer-dirty paths alongside).

`--halt-landing-files N` lands a halt over N changed Python and test files through the commit, once per
`HALT_CASES` kind, each cold in a fresh interpreter, over `--source-repo`'s `state/warp` peer records. It
exits 0 only when both cases commit with the whole op under `BAR_MS`.

`--real-record` replays a recorded run's land_run params (rebuilt from `run-outcome.json`, the
manifest and `run-base` when `terminal-commit-params.json` is absent) in a throwaway fixture repo
(the run's `doc_paths`, its `state/warp` and `scratch/warp` record, its measured-rev blobs and its bound
sizing copied in, on the branch its script promised) and stops at the `land_run.commit` or
`land_run_halt._land.commit` leg boundary by raising `StopBeforeCommit`: nothing is committed, and
the live tree is only read. A record whose params carry `halted_by` replays the halted-run landing
(`land_run_halt._land`). Rows then carry a per-leg table (`legs`) and `land_deadline_halt`; each
`leg:<name>` row carries `process_time_ms` (own plus child CPU), `child_cpu_ms`, `spawns`, `reads`,
`bytes_read` and `attribution.top_functions`; the `leg:authoring_leaks.import_closure.detect` row splits
into `detect_pass_ms` (the `detect` call) and `detect_tail_ms` (the rest of the leg). The code under test is the tree
this file sits in, so copying the file into a `git archive` of an older commit measures that
commit against the same record (`--source-repo` names the live repo for the clone). With `--live-siblings N`
the replay runs while N sibling processes land their own runs in the same clone; every `leg:<name>` row then
carries `bar_ms` (`PER_LEG_BAR_MS`, 500), `own_process_time_ms` (the leg's process time less descendant CPU),
`child_cpu_ms` and `over_bar`, and the exit status is non-zero when any leg is over. `over_bar` reads own plus child
process time, except for an `EXCEPTED_LEGS` leg (the landing test gate), whose child scoped-test run is the tested
work: it reads `own_process_time_ms`.
"""

from __future__ import annotations

import argparse
import cProfile
import json
import os
import pstats
import re
import shutil
import subprocess
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator

if TYPE_CHECKING:
    from coordinator_core.benchmarks.record_corpus import SharedCorpus

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home  # noqa: E402
from coordinator_core.benchmarks.commit_leg_profile import _ChildMeter  # noqa: E402
from coordinator_core.git.run import run_git  # noqa: E402
from coordinator_core.session_hub_path import session_dir_for  # noqa: E402
from coordinator_core.benchmarks.land_run_slow_disk_profile import (  # noqa: E402
    DEFAULT_CHAIN,
    DEFAULT_TRACKED,
    OFF_CHAIN_BASE,
    OWN_LINES,
    PATH_P,
    PLAN,
    RUN_ID,
    SCRIPT,
    SELF,
    _bind_session,
    _git,
    _call_land,
    _outcome,
    _site_of,
    _write,
    build_land_fixture,
    journal_edit,
)

BAR_MS = 500.0
LEG_BAR_MS = 200.0
DEFAULT_SIBLINGS = 8
WHOLE_OP = "dispatch.land_run"
LEG_SCRIPT_READ = "land_run.script_read"
LEG_SCRIPT_LOCATE = "land_run.script_locate"  # a `land_deadline.mark`: runs to the script_read check
LEG_INTEGRITY = "land_run.integrity"
LEG_COMMIT = "land_run.commit"
LEG_HALT_COMMIT = "land_run_halt._land.commit"  # the halted-run landing's commit boundary
STOP_LEGS = frozenset({LEG_COMMIT, LEG_HALT_COMMIT})
LEG_DETECT = "authoring_leaks.import_closure.detect"  # always listed: no census file holds its check
LEG_DIRTY_SCAN = "land_run.dirty_scan"  # the mark that closes the script_read span
LEG_RECEIPTS = "land_run.receipts"  # a `land_deadline.mark`, not a `check`: `_install` meters both
SCRIPT_READ_BAR_BYTES = 372559  # the emitted script of live record ask-20261211T163436-1028da
SCRIPT_READ_BAR_MS = 200.0
SCRIPT_READ_BAR_SPAWNS = 1
AXIS_SCRIPT_READ_LEG = "leg:" + LEG_SCRIPT_READ
AXIS_SCRIPT_READ_SPAN = "land_run.script_read-span"
BAR_SIZING = "state/sizings/2026-12/script-read-bar.yaml"
BAR_DLV = "dlv-script-read-bar-000000"
AXIS_RECEIPTS = LEG_RECEIPTS
FOREIGN_CLAIM_CLASSES = ("memo-claims", "plan-claims", "row-claims")
CLAIM_BATON = "claim-baton.md"
AXIS_READ_TO_INTEGRITY = "land_run.script_read-to-integrity"
AXIS_HOLDS = "peer_hunk_gate.co_declared_peer_holds"
AXIS_SPINE = "peer_hunk_gate.sibling_spine"
AXIS_ADMIT = "land_byte_gate.admit"
AXIS_REVERIFY_PARK = "reverify_park"
REVERIFY_REACH = "x/fixtures/data.json"
REVERIFY_SEED = "t/x.py"
PARK_TRACKED = 4
PARK_CHAIN = 1
PARK_RUN_ID = "ask-20261211T000000-9a1c0e"
SIZING_MARK = "sizing_profile_mark: 1"
LEG_AXIS_PREFIX = "leg:"
RESULT_MARK = "LEG-PROFILE-RESULT "
WORKER_WAIT_SECS = 180.0
LEG_FOREIGN_SCAN = "land_run.foreign_withheld_scan"  # a `land_deadline.mark`
PER_LEG_BAR_MS = BAR_MS  # the per-leg process-time bar every `leg:<name>` row is gated on (`over_bar`), the bulk retest included
CENSUS_FILES = ("land_run.py", "peer_hunk_gate.py", "co_declared_settle.py", "hunk_provenance.py", "landing_integrity.py", "land_run_halt.py")
CENSUS_CORE_FILES = ("authoring_leaks/import_closure.py",)  # census files outside dispatch_emit, relative to coordinator_core
HALT_STEP_LEGS = tuple(
    f"land_run_halt._land.{step}"
    for step in ("own_set", "close_landing", "rows", "whole_rows", "run_written", "own_delta", "eviction", "pathspec")
) + tuple(f"halted_record_eviction.{step}" for step in ("recorded_blobs", "close_over", "withhold_tests")) + tuple(
    f"commit_gates.{gate}_gate"
    for gate in ("declared_deletion", "carry", "residue", "op_scope_coverage", "leak", "registration_quad",
                 "claude_md_budget", "machine_path_leak", "abs_path_citation", "state_blob", "reparse_advisory",
                 "scratch_citation", "import_closure", "landed_names", "attribution")
) + ("commit_v2.after_gates",)
MARK_LEGS = (LEG_SCRIPT_LOCATE, LEG_FOREIGN_SCAN) + HALT_STEP_LEGS  # `land_deadline.mark` legs the census (checks only) cannot see, always listed
HALT_CASES = ("dependents_unstarted", "review_blocked")
HALT_SESSION = "5e1f0000-0000-4000-8000-0000000000c1"
HALT_PEER_RECORDS = ("halted.json", "run.json", "manifest.json", "kept.json", "evicted.json", "run-outcome.json", "withheld-prints.json")
HALT_MODULE_FUNCTIONS = 60
EXCEPTED_LEGS = frozenset({"land_run._integrity.landing_test_gate"})  # the bulk retest: outside the 200ms `LEG_BAR_MS` exit gate, inside the 500ms `PER_LEG_BAR_MS` one
_CHECK_RE = re.compile(r"(?:land_deadline\.check|_check_pass)\(\s*[\"']([a-z_.]+)[\"']\s*\)")


class _ReadCounter:
    """File opens seen by the audit hook while armed. `sys.addaudithook` cannot be removed, so the
    hook is installed once per process and counts nothing unless `armed`."""

    armed = False
    count = 0
    installed = False


def _audit_open(event: str, _args: tuple) -> None:
    if _ReadCounter.armed and event == "open":
        _ReadCounter.count += 1


def arm_read_counter() -> None:
    """Zero the counter and start counting `open` audit events (installs the hook on first use)."""
    if not _ReadCounter.installed:
        sys.addaudithook(_audit_open)
        _ReadCounter.installed = True
    _ReadCounter.count = 0
    _ReadCounter.armed = True


def disarm_read_counter() -> int:
    """Stop counting; returns the opens seen since `arm_read_counter`."""
    _ReadCounter.armed = False
    return _ReadCounter.count


class StopBeforeCommit(BaseException):
    """Raised at the `land_run.commit` leg boundary so a replay never reaches the commit leg
    (BaseException, like `LandDeadlineExceeded`: no `except Exception` in the op swallows it)."""


@dataclass
class AxisRow:
    """One measured axis."""

    axis: str
    process_time_ms: float = 0.0
    spawns: int = 0
    spine_parses: int = 0
    attribution: dict = field(default_factory=dict)
    reads: int = 0
    child_cpu_ms: float = 0.0
    bytes_read: int = 0


def sibling_run_id(i: int) -> str:
    """A run id whose stamp is minutes old, so it is inside the token TTL and sorts before any later id."""
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=10 + i)).strftime("%Y%m%dT%H%M%S")
    return f"plan-{stamp}-{i:06x}"


def _siblings_live():
    """Patch scope in which every minted sibling session reads live (`add_siblings` mints sessions with no session dir)."""
    from unittest import mock

    from coordinator_core.session import touch_record

    return mock.patch.object(touch_record, "session_live", lambda sid, cwd=None: True)


def add_siblings(root: Path, count: int) -> list:
    """`count` unlanded sibling runs in `root`: a minted token, a `run.json` naming a sizing, the
    sizing naming a plan, the plan a `## Tasks` spine whose `writes` are the sibling's own
    paths. No manifest, so each is read through its spine. Returns the run ids."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    ids = []
    for i in range(count):
        run_id = sibling_run_id(i)
        sizing_rel = f"state/sizings/sib-{i}.yaml"
        plan_rel = f"docs/plans/sib-{i}.md"
        _write(root, sizing_rel, f"{SIZING_MARK}\nplan: {plan_rel}\ndeliverable_id: sib-{i}\n")
        rows = "".join(
            f"- id: S{j}\n  title: sibling {i} row {j}\n  writes:\n    - src/sib{i}/m{j}.py\n    - src/sib{i}/tests/t{j}.py\n"
            for j in range(4)
        )
        _write(root, plan_rel, f"# sibling {i}\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n")
        _write(root, f"{RECORD_DIR_ROOT}/{run_id}/run.json", json.dumps({"run_id": run_id, "sizing_rel": sizing_rel}))
        run_token.mint(root, run_id, f"run-sib-{i}.mjs", session_id=f"{i:08x}-0000-4000-8000-000000000000", sizing_rel=sizing_rel)
        ids.append(run_id)
    return ids


def add_claims(root: Path, count: int) -> int:
    """`count` foreign claim dirs (each a `session_id` naming another session) spread round-robin over
    the memo/plan/row claim classes of `root`'s session hub, plus one handoff claim (and its baton)
    for the measured session `SELF`. Returns the foreign claim count written."""
    from coordinator_core.session import core as session_core

    hub = Path(session_core.sessions_dir(str(root)))
    for i in range(count):
        cdir = hub / FOREIGN_CLAIM_CLASSES[i % len(FOREIGN_CLAIM_CLASSES)] / f"foreign-{i:06d}"
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "session_id").write_text(f"{i:08x}-0000-4000-8000-0000000000f0", encoding="utf-8")
    mine = hub / "handoff-claims" / CLAIM_BATON
    mine.mkdir(parents=True, exist_ok=True)
    (mine / "session_id").write_text(SELF, encoding="utf-8")
    _write(root, f"state/handoffs/{CLAIM_BATON}", "---\nhandoff_id: hnd-claim-baton-000000\ndeliverable_id: dlv-claim-baton-000000\n---\n\nbaton\n")
    return count


class SpineParseCounter:
    """Counts yaml loads whose text is a sizing (carries `SIZING_MARK`) or a plan spine body (a
    list of `- id:` rows, or one row's `writes:` fragment, which the wanted-bound spine read loads
    per row); a load of anything else is not counted."""

    def __init__(self) -> None:
        self.sizing = 0
        self.plan = 0

    @property
    def total(self) -> int:
        return self.sizing + self.plan

    def see(self, stream: object) -> None:
        text = stream if isinstance(stream, str) else (stream.decode("utf-8", "replace") if isinstance(stream, bytes) else "")
        if SIZING_MARK in text:
            self.sizing += 1
        elif text.lstrip().startswith(("- id:", "writes:")):
            self.plan += 1


class Profiler:
    """Marks at every `land_deadline.check`, per-call timing of the two gate functions, and counters."""

    def __init__(self, attribute: bool, stop_before_commit: bool = False, per_leg: bool = False, stop_at: str = "") -> None:
        self.attribute = attribute
        self.stop_before_commit = stop_before_commit
        self.per_leg = per_leg
        self.stop_at = stop_at
        self.in_span = False
        self.spawn_sites: dict = {}
        self.git_cmds: list = []
        self.own_marks: list = []
        self.mark_extra: list = []  # parallel to `marks`: (cumulative child CPU ms, cumulative bytes read)
        self.detect_calls: list = []
        self.ledger_legs: list = []
        self.commit_leg_reached = False
        self.start_ms = 0.0
        self.meter = _ChildMeter()
        self.spawns = 0
        self.parses = SpineParseCounter()
        self.marks: list = []
        self.calls: dict = {AXIS_HOLDS: [], AXIS_SPINE: [], AXIS_ADMIT: []}
        self.profiles: dict = {}
        self._active = None

    def tree_ms(self) -> float:
        """Process time of this process plus descendants so far, per OS."""
        win = getattr(self.meter, "_win", None)
        if win is not None:
            return float(win.snapshot()["process_time_ms"])
        import resource

        own = resource.getrusage(resource.RUSAGE_SELF)
        kids = resource.getrusage(resource.RUSAGE_CHILDREN)
        return (own.ru_utime + own.ru_stime + kids.ru_utime + kids.ru_stime) * 1000.0

    def _profile_on(self, span: str) -> None:
        if self.attribute and self._active is None:
            prof = self.profiles.setdefault(span, cProfile.Profile(time.process_time))
            prof.enable()
            self._active = prof

    def _profile_off(self) -> None:
        if self._active is not None:
            self._active.disable()
            self._active = None

    def _child_and_bytes(self, tree_ms: float) -> tuple:
        from coordinator_core.git import commit

        return max(0.0, tree_ms - time.process_time() * 1000.0), commit.bytes_read_total()

    def mark(self, leg: str) -> None:
        tree = self.tree_ms()
        self.marks.append((leg, tree, self.spawns, _ReadCounter.count))
        self.mark_extra.append(self._child_and_bytes(tree))
        self.own_marks.append((leg, time.process_time() * 1000.0))
        if leg == LEG_SCRIPT_READ:
            self.in_span = True
        elif leg == LEG_DIRTY_SCAN:
            self.in_span = False
            from coordinator_core.ops.dispatch_emit import land_deadline

            self.ledger_legs = land_deadline.leg_costs()
        if leg and leg == self.stop_at:
            raise StopBeforeCommit(leg)
        if self.per_leg:
            self._profile_off()
            self._profile_on(LEG_AXIS_PREFIX + leg)
        elif leg == LEG_SCRIPT_READ:
            self._profile_on(AXIS_READ_TO_INTEGRITY)
        elif leg == LEG_INTEGRITY:
            self._profile_off()
        if leg in STOP_LEGS:
            self.commit_leg_reached = True
            if self.stop_before_commit:
                raise StopBeforeCommit(leg)

    def legs(self, end_ms: float, end_spawns: int, end_reads: int = 0) -> list:
        """Process ms and spawns between consecutive marks, each labelled by the mark that opens it
        (`start` covers the op start to the first mark; `<leg>` runs to the next mark, the last to `end_*`)."""
        out, prev = [], (None, self.start_ms, 0, 0)
        for leg, ms, spawns, reads in self.marks + [("end", end_ms, end_spawns, end_reads)]:
            out.append({"leg": prev[0] or "start", "to": leg, "process_time_ms": round(ms - prev[1], 3),
                        "spawns": spawns - prev[2], "reads": reads - prev[3]})
            prev = (leg, ms, spawns, reads)
        return out

    def leg_costs(self, end_ms: float, end_spawns: int, end_reads: int = 0) -> dict:
        """Per leg name, in first-reached order: process ms, spawns and file opens from each of its
        checks to the next check (the last to `end_*`), summed over repeat calls, and the call count."""
        costs: dict = {}
        following = self.marks[1:] + [("", end_ms, end_spawns, end_reads)]
        for (leg, ms, spawns, reads), (_, ms2, spawns2, reads2) in zip(self.marks, following):
            c = costs.setdefault(leg, {"process_time_ms": 0.0, "spawns": 0, "reads": 0, "calls": 0})
            c["process_time_ms"] = round(c["process_time_ms"] + ms2 - ms, 3)
            c["spawns"] += spawns2 - spawns
            c["reads"] += reads2 - reads
            c["calls"] += 1
        return costs

    def leg_extras(self, end_ms: float) -> dict:
        """Per leg name: `child_cpu_ms` (descendant CPU) and `bytes_read` (worktree bytes the landing read)
        from each check to the next (the last to `end_ms`), summed over repeat calls."""
        extras: dict = {}
        own = self.mark_extra + [(0.0, 0)] * (len(self.marks) - len(self.mark_extra))  # marks set without `mark` carry none
        last = own[-1] if own else (0.0, 0)
        end = (max(last[0], self._child_and_bytes(end_ms)[0]), last[1])  # bytes: the counter is unbound after the scope
        for (leg, *_), (child, nbytes), (child2, nbytes2) in zip(self.marks, own, own[1:] + [end]):
            e = extras.setdefault(leg, {"child_cpu_ms": 0.0, "bytes_read": 0})
            e["child_cpu_ms"] = round(e["child_cpu_ms"] + max(0.0, child2 - child), 3)
            e["bytes_read"] += max(0, nbytes2 - nbytes)
        return extras

    @contextmanager
    def _axis_call(self, axis: str) -> Iterator[None]:
        """Record one call of `axis` (process ms, spawns, parses, reads) on exit and keep its own cProfile."""
        t0, s0, r0 = self.tree_ms(), self.spawns, _ReadCounter.count
        p0 = self.parses.total
        # invariant: one sys.setprofile slot. Suspend the open span so this axis keeps its own top-20.
        outer = self._active
        if outer is not None:
            outer.disable()
            self._active = None
        prof = self.profiles.setdefault(axis, cProfile.Profile(time.process_time))
        prof.enable()
        self._active = prof
        try:
            yield
        finally:
            if self._active is prof:
                prof.disable()
                self._active = None
                if outer is not None:
                    outer.enable()
                    self._active = outer
            # else a leg mark fired inside the call and moved the open span to its own profile: that one stays active
            self.calls[axis].append(
                {"process_time_ms": round(self.tree_ms() - t0, 3), "spawns": self.spawns - s0,
                 "spine_parses": self.parses.total - p0, "reads": _ReadCounter.count - r0}
            )

    def timed(self, axis: str, fn):
        def wrapper(*a, **k):
            with self._axis_call(axis):
                return fn(*a, **k)

        return wrapper

    def timed_entry(self, axis: str, fn):
        """Wrap a context-manager factory so the call covers only its acquisition (call to first
        yield, or the raise), never the block it guards."""

        @contextmanager
        def wrapper(*a, **k):
            with ExitStack() as stack:
                with self._axis_call(axis):
                    admitted = stack.enter_context(fn(*a, **k))
                yield admitted

        return wrapper

    def timed_detect(self, fn: Callable) -> Callable:
        """Wrap `import_closure.detect`: one `detect_calls` entry per call (process ms including children, spawns),
        with no profile switch, so the enclosing leg's cProfile still holds detect's functions."""

        def wrapper(*a: object, **k: object) -> object:
            t0, s0 = self.tree_ms(), self.spawns
            try:
                return fn(*a, **k)
            finally:
                self.detect_calls.append({"process_time_ms": round(self.tree_ms() - t0, 3), "spawns": self.spawns - s0})

        return wrapper

    def detect_split(self, leg_ms: float) -> dict:
        """The detect leg's process ms split into `detect_pass_ms` (the time `detect` runs, from its
        head check to its return) and `detect_tail_ms` (the rest of the leg: whatever the halted
        `_land.integrity` span does after `detect` returns, before the next check)."""
        pass_ms = round(sum(c["process_time_ms"] for c in self.detect_calls), 3)
        return {"detect_calls": len(self.detect_calls), "detect_pass_ms": pass_ms, "detect_tail_ms": round(max(0.0, leg_ms - pass_ms), 3)}

    def span(self, start: str, end: str) -> tuple:
        """`(process_ms, spawns)` from the first mark of `start` to the next mark of `end`, or None."""
        for i, (leg, ms, spawns, _reads) in enumerate(self.marks):
            if leg != start:
                continue
            for leg2, ms2, spawns2, _reads2 in self.marks[i + 1:]:
                if leg2 == end:
                    return round(ms2 - ms, 3), spawns2 - spawns
            return None
        return None

    def top_functions(self, span: str) -> list:
        prof = self.profiles.get(span)
        if prof is None:
            return []
        rows = []
        for (fname, _line, name), (_cc, nc, tt, ct, _c) in pstats.Stats(prof).stats.items():
            f = fname.replace("\\", "/")
            if "coordinator_core/" in f and "benchmarks/" not in f:
                rows.append((ct, f"{f.split('coordinator_core/', 1)[1]}:{name}", nc, tt))
        rows.sort(reverse=True)
        return [
            {"cum_ms": round(ct * 1000, 1), "fn": fn, "calls": nc, "self_ms": round(tt * 1000, 1)}
            for ct, fn, nc, tt in rows[:20]
        ]


def _install(profiler: Profiler) -> "Callable[[], None]":
    """Patch the seams; returns the undo callable."""
    import yaml

    from coordinator_core.ops.dispatch_emit import land_byte_gate, land_deadline, peer_hunk_gate

    spine_name = "_sibling_spines" if hasattr(peer_hunk_gate, "_sibling_spines") else "_spine_writes"
    real_check, real_mark = land_deadline.check, land_deadline.mark
    real_holds, real_spine = peer_hunk_gate.co_declared_peer_holds, getattr(peer_hunk_gate, spine_name)
    real_admit = land_byte_gate.admit
    from coordinator_core.authoring_leaks import import_closure

    real_detect = import_closure.detect
    real_safe, real_load, real_init = yaml.safe_load, yaml.load, subprocess.Popen.__init__

    def check(leg) -> None:
        real_check(leg)
        profiler.mark(leg)

    def mark(leg) -> None:
        real_mark(leg)
        profiler.mark(leg)

    inside = []  # yaml.safe_load calls yaml.load: one parse, one count

    def safe_load(stream, *a, **k):
        profiler.parses.see(stream)
        inside.append(1)
        try:
            return real_safe(stream, *a, **k)
        finally:
            inside.pop()

    def load(stream, *a, **k):
        if not inside:
            profiler.parses.see(stream)
        return real_load(stream, *a, **k)

    def popen_init(self, *a, **k) -> None:
        profiler.spawns += 1
        if profiler.in_span:
            argv = a[0] if a else k.get("args")
            cmd = _git_command(argv)
            sub = f" git {cmd[1]}" if cmd is not None and len(cmd) > 1 else ""
            if cmd is not None:
                profiler.git_cmds.append(cmd)
            site = _site_of(traceback.extract_stack(limit=40)[:-1]) + sub
            profiler.spawn_sites[site] = profiler.spawn_sites.get(site, 0) + 1
        return real_init(self, *a, **k)

    land_deadline.check = check
    land_deadline.mark = mark
    peer_hunk_gate.co_declared_peer_holds = profiler.timed(AXIS_HOLDS, real_holds)
    setattr(peer_hunk_gate, spine_name, profiler.timed(AXIS_SPINE, real_spine))
    land_byte_gate.admit = profiler.timed_entry(AXIS_ADMIT, real_admit)
    import_closure.detect = profiler.timed_detect(real_detect)
    yaml.safe_load, yaml.load = safe_load, load
    subprocess.Popen.__init__ = popen_init

    def undo() -> None:
        land_deadline.check = real_check
        land_deadline.mark = real_mark
        peer_hunk_gate.co_declared_peer_holds = real_holds
        setattr(peer_hunk_gate, spine_name, real_spine)
        land_byte_gate.admit = real_admit
        import_closure.detect = real_detect
        yaml.safe_load, yaml.load = real_safe, real_load
        subprocess.Popen.__init__ = real_init

    return undo


def census_legs() -> list:
    """Every `land_deadline.check("<leg>")` name in the landing path files (`CENSUS_FILES`), sorted."""
    from coordinator_core.ops.dispatch_emit import land_deadline

    folder = Path(land_deadline.__file__).parent
    core = folder.parents[1]
    names: set = set()
    for path in [folder / name for name in CENSUS_FILES] + [core / name for name in CENSUS_CORE_FILES]:
        if path.is_file():
            names.update(_CHECK_RE.findall(path.read_text(encoding="utf-8")))
    return sorted(names)


def leg_rows(prof: Profiler, end_ms: float, end_spawns: int, end_reads: int = 0) -> list:
    """One `leg:<name>` row per census leg, per `MARK_LEGS` leg and per reached leg outside them; a
    census or mark leg the op never started is `not_reached` (0 ms, 0 spawns, 0 reads). Every row
    carries `bar_ms` (`PER_LEG_BAR_MS`) and `over_bar`."""
    costs = prof.leg_costs(end_ms, end_spawns, end_reads)
    extras = prof.leg_extras(end_ms)
    census = census_legs()
    listed = census + [leg for leg in MARK_LEGS + (LEG_DETECT,) if leg not in census]
    rows = []
    for leg in listed + [leg for leg in costs if leg not in listed]:
        c = costs.get(leg)
        attribution = {"leg": leg, "in_census": leg in census, "excepted": leg in EXCEPTED_LEGS, "measured": c is not None, "not_reached": c is None,
                       "calls": c["calls"] if c else 0, "top_functions": prof.top_functions(LEG_AXIS_PREFIX + leg)}
        child = extras[leg]["child_cpu_ms"] if c else 0.0
        own = round(max(0.0, c["process_time_ms"] - child), 3) if c else 0.0
        attribution["own_process_time_ms"] = own
        attribution["child_cpu_ms"] = child
        attribution["bar_ms"] = PER_LEG_BAR_MS
        measured_ms = own if leg in EXCEPTED_LEGS else (c["process_time_ms"] if c else 0.0)  # the excepted retest: its child test run is the tested work
        attribution["over_bar"] = bool(c) and measured_ms > PER_LEG_BAR_MS
        if leg == LEG_DETECT and c is not None:
            attribution.update(prof.detect_split(c["process_time_ms"]))
        rows.append(AxisRow(
            LEG_AXIS_PREFIX + leg, c["process_time_ms"] if c else 0.0, c["spawns"] if c else 0, 0, attribution,
            c["reads"] if c else 0, extras[leg]["child_cpu_ms"] if c else 0.0, extras[leg]["bytes_read"] if c else 0,
        ))
    return rows


def profile_land(root: Path, base: str, *, attribute: bool, call=None, stop_before_commit: bool = False,
                 legs: bool = False) -> list:
    """Run `dispatch.land_run` once in `root` and return the axis rows. `call(root, base)` replaces
    the fixture landing; `stop_before_commit` ends the op at the commit leg boundary; `legs` adds
    the `leg:<name>` rows (and moves `--attribute` from the read-to-integrity span to each leg)."""
    prof = Profiler(attribute, stop_before_commit, per_leg=legs)
    undo = _install(prof)
    result, error, raised_detail = None, "", ""
    prof.meter.start()
    prof.start_ms = prof.tree_ms()
    cpu0 = time.process_time()
    end = (prof.start_ms, 0, 0)
    arm_read_counter()
    try:
        result = (call or _call_land)(root, base)
    except StopBeforeCommit:
        error = ""
    except BaseException as exc:  # noqa: BLE001 -- a raised op is a row, not a crash of the harness
        error = type(exc).__name__
        raised_detail = "".join(traceback.format_exception(exc)[-3:])[-900:]
    finally:
        end = (prof.tree_ms(), prof.spawns, disarm_read_counter())
        whole_ms = round((time.process_time() - cpu0) * 1000.0 + prof.meter.stop_ms(), 3)
        undo()
        prof._profile_off()
    rows = [AxisRow(
        WHOLE_OP, whole_ms, prof.spawns, prof.parses.total,
        {"outcome": error and f"raised:{error}" or (_outcome(result) if result is not None else "stopped_before_commit"),
         "sizing_parses": prof.parses.sizing, "plan_parses": prof.parses.plan,
         "commit_leg_reached": prof.commit_leg_reached,
         "land_deadline_halt": isinstance(result, dict) and result.get("refused") == "land-deadline",
         "legs": prof.legs(*end),"spawn_sites": dict(prof.spawn_sites), "git_cmds": [" ".join(c[:3]) for c in prof.git_cmds], "error": (result or {}).get("error", "") if isinstance(result, dict) else raised_detail},
        end[2],
    )]
    span = prof.span(LEG_SCRIPT_READ, LEG_INTEGRITY)
    rows.append(AxisRow(
        AXIS_READ_TO_INTEGRITY, span[0] if span else 0.0, span[1] if span else 0, 0,
        {"measured": span is not None, "top_functions": prof.top_functions(AXIS_READ_TO_INTEGRITY)},
    ))
    for axis in (AXIS_HOLDS, AXIS_SPINE, AXIS_ADMIT):
        calls = prof.calls[axis]
        rows.append(AxisRow(
            axis, round(sum(c["process_time_ms"] for c in calls), 3), sum(c["spawns"] for c in calls),
            sum(c["spine_parses"] for c in calls),
            {"measured": bool(calls), "calls": calls, "top_functions": prof.top_functions(axis)},
            sum(c["reads"] for c in calls),
        ))
    if legs:
        leg_axis_rows = leg_rows(prof, *end)
        rows.extend(leg_axis_rows)
        receipts = next((r for r in leg_axis_rows if r.axis == LEG_AXIS_PREFIX + LEG_RECEIPTS), None)
        if receipts is not None:
            rows.append(AxisRow(AXIS_RECEIPTS, receipts.process_time_ms, receipts.spawns, 0, receipts.attribution, receipts.reads))
    return rows


def kill_gate(rows: list) -> bool:
    """True when the whole-op row is over `BAR_MS`: the kill gate deletes it, nothing downstream starts."""
    return any(r.axis == WHOLE_OP and r.process_time_ms > BAR_MS for r in rows)


def run(workdir: Path, siblings: int, tracked: int, chain: int, attribute: bool, claims: int = 0) -> list:
    """Measure one landing; the process environment the run binds is restored on return."""
    saved = dict(os.environ)
    try:
        return _run(workdir, siblings, tracked, chain, attribute, claims)
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _run(workdir: Path, siblings: int, tracked: int, chain: int, attribute: bool, claims: int) -> list:
    declare_benchmark_origin()
    _bind_session()
    with ExitStack() as stack:
        root, base = build_land_fixture(workdir, mode="clean", tracked=tracked, chain=chain, stack=stack)
        stack.enter_context(_siblings_live())
        add_siblings(root, siblings)
        add_claims(root, claims)
        rows = profile_land(root, base, attribute=attribute, legs=True)
    for row in rows:
        row.attribution["siblings"] = siblings
        row.attribution["claims"] = claims
    return rows


def live_spec(i: int) -> dict:
    """The identity of live sibling `i`: its own session, run, script, plan and path."""
    return {
        "session": f"{0x1000 + i:08x}-0000-4000-8000-0000000000c0",
        "run_id": f"plan-20261028T1000{i:02d}-c1{i:04x}",
        "script": f"run-live{i}.mjs",
        "plan": f"docs/plans/live-{i}.md",
        "path": f"src/live{i}/p.py",
    }


def add_live_sibling_runs(root: Path, count: int) -> list:
    """For each live sibling: a stamped checkpoint commit adding its own lines to its own path, a
    worktree edit past it, its session scope and touch record, `run.json` and emitted script."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
    from coordinator_core.session import core as session_core
    from coordinator_core.session import scope as session_scope
    from coordinator_core.session import touch_record

    specs = [live_spec(i) for i in range(count)]
    for spec in specs:
        sess, path, plan = spec["session"], spec["path"], spec["plan"]
        session_core.init(sess, cwd=str(root))
        _write(root, path, "head = 0\n" + OWN_LINES)
        _write(root, plan, "# live plan\n")
        _git(["add", "--", path, plan], root)
        message = (f"checkpoint(wave 0): 1 row - C1\n\nCheckpoint-Plan: {plan}\nCheckpoint-Base: {OFF_CHAIN_BASE}\n"
                   f"Checkpoint-Not-Landed: run-open\nSession-Id: {sess}\n")
        _git(["commit", "-q", "-m", message, "--", path, plan], root)
        _write(root, path, "head = 0\n" + OWN_LINES + "tail = 1\n")
        session_scope.touch(sess, path, cwd=str(root))
        sink = touch_record.sink_path(session_dir_for(root / ".git", sess))
        touch_record.append_event(
            sink, session_id=sess, agent_id=None, verb="T", path=path,
            content_hash=touch_record.compute_content_hash(root / path), kind="w",
        )
        _write(root, f"{RECORD_DIR_ROOT}/{spec['run_id']}/run.json", json.dumps({"run_id": spec["run_id"]}))
        request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=(path,)),), plan_path=plan)
        _write(root, spec["script"], "// emitted\n" + render_marker(request) + "\n")
    return specs


def _call_live_sibling(root: Path, base: str, spec: dict) -> dict:
    from coordinator_core.ops.dispatch_emit import land_run
    from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed

    land_run._launch_close_job = lambda *a, **k: True
    review = {**reviewed(), "prep": {"run_base_sha": base}}
    return land_run._handler(
        {"script_path": spec["script"], "incomplete_chunks": [], "inline_review": review,
         "session_id": spec["session"], "run_id": spec["run_id"], "run_base_sha": base},
        repo_root=root / ".git",
    )


def _worker(tag: str, root: Path, base: str, sync: Path, attribute: bool) -> int:
    """A live-run process: import everything, announce `ready-<tag>`, wait for `go`, then land (the
    measured worker `m` profiles its landing and prints its rows, a sibling `s<i>` prints its outcome)."""
    declare_benchmark_origin()
    from coordinator_core.ops.dispatch_emit import land_deadline, land_run, peer_hunk_gate  # noqa: F401
    from coordinator_core.ops.dispatch_emit.tests import _review_fixture  # noqa: F401

    measured = tag == "m"
    spec = None if measured else live_spec(int(tag[1:]))
    if measured:
        _bind_session()
    else:
        os.environ["COORDINATOR_SESSION_ID"] = spec["session"]
    (sync / f"ready-{tag}").write_text("1", encoding="utf-8")
    give_up = time.monotonic() + WORKER_WAIT_SECS
    while not (sync / "go").exists():
        if time.monotonic() > give_up:
            return 3
        time.sleep(0.005)
    if measured:
        with _siblings_live():  # the fixture siblings carry no session dir; without this they read dead and the spine leg is never reached
            payload = [asdict(r) for r in profile_land(root, base, attribute=attribute, legs=True)]
    else:
        try:
            payload = {"outcome": _outcome(_call_live_sibling(root, base, spec))}
        except Exception as exc:  # noqa: BLE001 -- a raised sibling is an outcome, not a crash
            payload = {"outcome": f"raised:{type(exc).__name__}"}
    print(RESULT_MARK + json.dumps(payload))
    return 0


def _spawn_worker(tag: str, root: Path, base: str, sync: Path, attribute: bool) -> subprocess.Popen:
    argv = [sys.executable, str(Path(__file__).resolve()), "--worker", tag, "--worker-root", str(root),
            "--worker-base", base, "--worker-sync", str(sync)] + (["--attribute"] if attribute else [])
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _spawn_workers(tags: list, root: Path, base: str, sync: Path, attribute: bool) -> dict:
    """Launch every worker concurrently from one pool; the simultaneous launch is the measured subject."""
    with ThreadPoolExecutor(max_workers=len(tags)) as pool:
        launched = pool.map(lambda tag: _spawn_worker(tag, root, base, sync, attribute), tags)
        return dict(zip(tags, launched))


def _result_of(tag: str, proc: subprocess.Popen):
    out, err = proc.communicate(timeout=WORKER_WAIT_SECS)
    for line in reversed(out.splitlines()):
        if line.startswith(RESULT_MARK):
            return json.loads(line[len(RESULT_MARK):])
    raise RuntimeError(f"live worker {tag} rc={proc.returncode} printed no result: {err.strip()[-400:]}")


def run_live(workdir: Path, live: int, siblings: int, tracked: int, chain: int, attribute: bool) -> list:
    """The measured landing (its own process) with `live` sibling processes landing their own runs in
    the same tree at the same moment; rows carry the per-leg table and each sibling's outcome."""
    declare_benchmark_origin()
    _bind_session()
    with ExitStack() as stack:
        root, base = build_land_fixture(workdir, mode="clean", tracked=tracked, chain=chain, stack=stack)
        add_siblings(root, siblings)
        add_live_sibling_runs(root, live)
        sync = workdir / "sync"
        sync.mkdir()
        tags = ["m"] + [f"s{i}" for i in range(live)]
        procs = _spawn_workers(tags, root, base, sync, attribute)
        try:
            give_up = time.monotonic() + WORKER_WAIT_SECS
            while not all((sync / f"ready-{tag}").exists() for tag in tags):
                dead = [t for t, p in procs.items() if p.poll() is not None]
                if dead or time.monotonic() > give_up:
                    raise RuntimeError(f"live workers not ready (exited early: {dead}): {_result_stderr(procs, dead)}")
                time.sleep(0.01)
            (sync / "go").write_text("1", encoding="utf-8")
            results = {tag: _result_of(tag, proc) for tag, proc in procs.items()}
        finally:
            for proc in procs.values():
                if proc.poll() is None:
                    proc.kill()
    rows = [AxisRow(**r) for r in results["m"]]
    outcomes = {tag: res["outcome"] for tag, res in results.items() if tag != "m"}
    for row in rows:
        row.attribution["siblings"] = siblings
        row.attribution["live_siblings"] = live
    rows[0].attribution["live_sibling_outcomes"] = outcomes
    rows.append(reverify_park_row(workdir / "park"))
    return rows


def _no_launch_spawn(*_args, **_kwargs) -> bool:
    """A spawn the reverify step treats as launched. It starts no child."""
    return True


def _halted_json_rels(root: Path) -> set:
    found = set()
    for dirpath, dirnames, filenames in os.walk(root):
        if ".git" in dirnames:
            dirnames.remove(".git")
        if "halted.json" in filenames:
            found.add(Path(dirpath, "halted.json").resolve().relative_to(root.resolve()).as_posix())
    return found


def _leg_outcome(root: Path, run_id: str) -> str | None:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.land_leg_record import FILE_NAME

    path = record_dir(root, run_id) / FILE_NAME
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    outcome = doc.get("outcome") if isinstance(doc, dict) else None
    return outcome if isinstance(outcome, str) else None


def _manifest_marker() -> str:
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER

    return ASK_MANIFEST_MARKER


def _call_land_params(params: dict, root: Path) -> dict:
    from coordinator_core.ops.dispatch_emit import land_run

    land_run._launch_close_job = lambda *a, **k: True
    return land_run._handler(dict(params), repo_root=root / ".git")


def reverify_park_replay(root: Path, base: str, *, spawn: Callable | None = None) -> dict:
    """Drive `dispatch.land_run` at default params to a mismatch verdict.

    `spawn` is the reverify launch (`reverify_park_probe.replay`'s shape). The default returns
    success and starts nothing, so the step parks in-process. The reply's park fields and the
    land-legs record's `outcome` are what the row reports. `halted_json_on_park` is whether this
    call created a `halted.json` (the product park path, not a later warp commit stage).
    """
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
    from coordinator_core.ops.dispatch_emit import land_resume, land_run
    from coordinator_core.ops.dispatch_emit import measured_rev as mr
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

    launch = spawn or _no_launch_spawn
    params = install_ask_run(root, base, PARK_RUN_ID, lambda manifest_rel: f"// emitted\n{_manifest_marker()}{manifest_rel}\n")
    measured = mr.measured_rev(PARK_RUN_ID, [PATH_P], repo_root=root)
    record_path = measured_rev_record_path(root, PARK_RUN_ID)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["reach_dirt"] = {REVERIFY_REACH: "0" * 40}
    record_path.write_text(json.dumps(record), encoding="utf-8", newline="\n")
    cov.write_verdict(
        root, PARK_RUN_ID, {**measured, "blobs": {"x": "0" * 40}},
        cov.OverlayVerdict("green", "stale", (REVERIFY_SEED,), argv=("pytest t/x.py",)),
    )
    real_reverify = cov.reverify_on_mismatch
    real_queue = land_resume.queue_dir
    queue = root / "land-resume"

    def injected(root_, run, measured_, stale, **kw):
        kw.setdefault("spawn", launch)
        return real_reverify(root_, run, measured_, stale, **kw)

    cov.reverify_on_mismatch = injected
    land_resume.queue_dir = lambda root=None: queue
    before = _halted_json_rels(root)
    cpu0 = time.process_time()
    try:
        reply = _call_land_params(params, root)
    finally:
        cov.reverify_on_mismatch = real_reverify
        land_resume.queue_dir = real_queue
    elapsed_ms = round((time.process_time() - cpu0) * 1000.0, 3)
    halted = reply.get("refused") == "halt-write-indeterminate" if isinstance(reply, dict) else False
    created = sorted(_halted_json_rels(root) - before)
    return {
        "parked": bool(isinstance(reply, dict) and reply.get("parked") is True),
        "queued_for_resume": bool(isinstance(reply, dict) and reply.get("queued_for_resume") is True),
        "leg_record_outcome": _leg_outcome(root, PARK_RUN_ID),
        "halted_json_on_park": bool(created),
        "halted_json_paths": created,
        "halt_write_indeterminate": halted,
        "refused": reply.get("refused") if isinstance(reply, dict) else None,
        "process_time_ms": elapsed_ms,
        "error": (str(reply.get("error"))[:300] if isinstance(reply, dict) else str(reply)[:300]),
    }


def reverify_park_row(workdir: Path) -> AxisRow:
    """The `reverify_park` axis: one mismatch `dispatch.land_run` on a fresh fixture under `workdir`."""
    declare_benchmark_origin()
    _bind_session()
    with ExitStack() as stack:
        root, base = build_land_fixture(workdir, mode="clean", tracked=PARK_TRACKED, chain=PARK_CHAIN, stack=stack)
        stack.enter_context(_siblings_live())
        fields = reverify_park_replay(root, base)
    fields["excepted"] = True
    return AxisRow(AXIS_REVERIFY_PARK, fields.pop("process_time_ms"), 0, 0, fields)


def _result_stderr(procs: dict, tags: list) -> str:
    return "; ".join(procs[t].communicate()[1].strip()[-300:] for t in tags)


HALTED_SHAPE_PY = tuple(f"coordinator_core/ops/dispatch_emit/halted_shape_m{i}.py" for i in range(7))
HALTED_SHAPE_DOC = "docs/research/halted-shape-finding.md"
HALTED_SHAPE_PEER_DIRTY = ("peer/dirty_a.txt", "peer/dirty_b.txt", "tracked/d00/s0/f000000.txt")


def build_halted_shape_fixture(tmp_path: Path, stack: ExitStack, *, tracked: int = 50, chain: int = 10) -> dict:
    """The shape of the halted run `ask-20261030T235004-d26504`, as a clean landing: seven product
    `.py` files under `coordinator_core/ops/dispatch_emit` plus one `docs/research/*.md`, all
    uncommitted and touched by the run's session and named by the emitted script's one chunk, on a
    tree that also carries peer-dirty paths the session never touched. Returns
    `{root, base, run_id, script, paths, peer_dirty}`; land it with `profile_land(root, base,
    attribute=False, legs=True)`."""
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
    from coordinator_core.session import scope as session_scope
    from coordinator_core.session import touch_record

    root, base = build_land_fixture(tmp_path, mode="clean", tracked=tracked, chain=chain, stack=stack)
    paths = [*HALTED_SHAPE_PY, HALTED_SHAPE_DOC]
    sink = touch_record.sink_path(session_dir_for(root / ".git", SELF))
    for i, rel in enumerate(paths):
        _write(root, rel, f"# halted shape {i}\n" if rel.endswith(".md") else f'"""Halted-shape module {i}."""\n\nVALUE_{i} = {i}\n')
        session_scope.touch(SELF, rel, cwd=str(root))
        touch_record.append_event(
            sink, session_id=SELF, agent_id=None, verb="T", path=rel,
            content_hash=touch_record.compute_content_hash(root / rel), kind="w",
        )
    for rel in HALTED_SHAPE_PEER_DIRTY:
        _write(root, rel, f"peer dirt {rel}\n")
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=(PATH_P, *paths)),), plan_path=PLAN)
    _write(root, SCRIPT, "// emitted\n" + render_marker(request) + "\n")
    return {"root": root, "base": base, "run_id": RUN_ID, "script": SCRIPT, "paths": paths, "peer_dirty": list(HALTED_SHAPE_PEER_DIRTY)}


def _json_of(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def reconstructed_recorded(source_root: Path, run_id: str) -> dict:
    """What `terminal-commit-params.json` would hold, rebuilt from the run record when that file is
    absent: the emitted script path, `doc_writes` from the manifest, and `run-outcome.json`."""
    state = source_root / "state" / "warp" / run_id
    outcome = _json_of(state / "run-outcome.json")
    if not outcome:
        raise FileNotFoundError(f"{run_id}: no terminal-commit-params.json and no state/warp/{run_id}/run-outcome.json to rebuild from")
    return {
        "script_path": f"scratch/warp/{run_id}.workflow.mjs",
        "doc_paths": _json_of(state / "manifest.json").get("doc_writes") or [],
        "run_outcome": outcome,
    }


def record_run_base(source_root: Path, run_id: str) -> str:
    """The run's base sha: `scratch/warp/<run>/run-base`, else `halted.json` `run_base_sha`, else the
    manifest `head_sha`."""
    marker = source_root / "scratch" / "warp" / run_id / "run-base"
    if marker.is_file() and marker.read_text(encoding="utf-8").strip():
        return marker.read_text(encoding="utf-8").strip()
    state = source_root / "state" / "warp" / run_id
    return _json_of(state / "halted.json").get("run_base_sha") or _json_of(state / "manifest.json")["head_sha"]


def real_record_params(source_root: Path, run_id: str) -> dict:
    """The product-mode `dispatch.land_run` params recorded for `run_id` in `scratch/warp/<run>/
    terminal-commit-params.json`, minus the halt envelope and the run token (a replay claims no token).
    A run with no such file is rebuilt by `reconstructed_recorded` and based at `record_run_base`."""
    params_file = source_root / "scratch" / "warp" / run_id / "terminal-commit-params.json"
    if params_file.is_file():
        recorded = json.loads(params_file.read_text(encoding="utf-8"))
        base = json.loads((source_root / "state" / "warp" / run_id / "manifest.json").read_text(encoding="utf-8"))["head_sha"]
    else:
        recorded = reconstructed_recorded(source_root, run_id)
        base = record_run_base(source_root, run_id)
    outcome = recorded.get("run_outcome") or recorded
    review = dict(outcome.get("inline_review") or {})
    review["prep"] = {**(review.get("prep") or {}), "run_base_sha": base}
    halted_by = recorded.get("halted_by")
    return {**({"halted_by": halted_by} if isinstance(halted_by, dict) and halted_by else {}),
        "script_path": recorded["script_path"], "run_id": run_id, "run_base_sha": base,
        "incomplete_chunks": outcome.get("incomplete_chunks") or [], "landed_chunks": outcome.get("landed_chunks") or [],
        "ledger_verdict": outcome.get("ledger_verdict"), "doc_paths": recorded.get("doc_paths") or [],
        "inline_review": review, "session_id": SELF,
    }


def _copy_live_tree(src: Path, dst: Path) -> None:
    if src.is_dir():
        try:
            shutil.copytree(src, dst, dirs_exist_ok=True)
        except shutil.Error as exc:  # a live-tree file that vanished mid-copy is not part of the record
            if not all(isinstance(e[2], str) and "No such file" in e[2] for e in exc.args[0]):
                raise


def lend_index(source_root: Path, root: Path, stack: ExitStack) -> None:
    """Move the process's one halt-withheld index copy into `root` until `stack` unwinds; `root` must
    not hold an index yet. A live index that fails to seed twice is copied into `root` instead."""
    from coordinator_core.benchmarks import record_corpus
    from coordinator_core.ops.dispatch_emit.halted_withheld_index import INDEX_DIR

    for attempt in (1, 2):
        try:
            corpus = record_corpus.shared_corpus(source_root, (INDEX_DIR,))
            break
        except FileNotFoundError as exc:  # a peer changed the live index during the seed
            if attempt == 2:
                print(f"halt-index fallback: shared seed failed twice ({exc}); copying per case", file=sys.stderr)
                _copy_live_tree(source_root / INDEX_DIR, root / INDEX_DIR)
                return
    corpus.attach(root)
    stack.callback(corpus.detach, root)


def seed_real_record(source_root: Path, clone: Path, run_id: str, stack: ExitStack | None = None) -> None:
    """Copy the run's `state/warp` and `scratch/warp` record, the halt-withheld index and its built
    sentinel, and each path the run's `halted.json` withheld that the live worktree still holds (the
    shared dirty tree the run saw: present in the clone, uncommitted). With `stack`, the index is lent
    (`lend_index`) until `stack` unwinds instead of copied."""
    from coordinator_core.ops.dispatch_emit.halted_withheld_index import INDEX_DIR

    for rel in (f"state/warp/{run_id}", f"scratch/warp/{run_id}"):
        _copy_live_tree(source_root / rel, clone / rel)
    if stack is None:
        _copy_live_tree(source_root / INDEX_DIR, clone / INDEX_DIR)
    else:
        lend_index(source_root, clone, stack)
    for name in (f"{run_id}.workflow.mjs", f"{run_id}.workflow.mjs.emitted.json"):
        src = source_root / "scratch" / "warp" / name
        if src.is_file():
            (clone / "scratch" / "warp").mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, clone / "scratch" / "warp" / name)
    withheld = _json_of(source_root / "state" / "warp" / run_id / "halted.json").get("run_artifacts", {}).get("withheld") or {}
    for rel in withheld:
        if (source_root / rel).is_file():
            (clone / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_root / rel, clone / rel)
    seed_measured_blobs(source_root, clone, run_id)
    seed_bound_sizing(source_root, clone, run_id)


def seed_bound_sizing(source_root: Path, clone: Path, run_id: str) -> bool:
    """Put the sizing the run's `run.json` names (`sizing_rel`) into the clone, from the source tree or else
    the run's `pinned/sizing` copy: the ledger gate refuses a run whose bound sizing is not a file. Returns
    whether a file was written."""
    rel = _json_of(source_root / "state" / "warp" / run_id / "run.json").get("sizing_rel")
    if not isinstance(rel, str) or not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
        return False
    for src in (source_root / rel, source_root / "state" / "warp" / run_id / "pinned" / "sizing" / Path(rel).name):
        if src.is_file():
            (clone / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, clone / rel)
            return True
    return False


def seed_measured_blobs(source_root: Path, clone: Path, run_id: str) -> int:
    """Write each `measured-rev.json` blob (the bytes the run's review measured: its own dirty product)
    into the clone's worktree as the run left it, read from `source_root`'s object store; a blob the
    store no longer holds, or a path outside the worktree, is skipped. Returns the files written."""
    blobs = _json_of(source_root / "state" / "warp" / run_id / "measured-rev.json").get("blobs") or {}
    wanted = [
        (rel, sha) for rel, sha in blobs.items()
        if isinstance(rel, str) and isinstance(sha, str) and sha.split() == [sha]
        and not Path(rel).is_absolute() and ".." not in Path(rel).parts
    ]
    if not wanted:
        return 0
    shas = list(dict.fromkeys(sha for _, sha in wanted))
    raw = subprocess.run(["git", "cat-file", "--batch"], cwd=str(source_root), capture_output=True,
                         input=("\n".join(shas) + "\n").encode(),
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    bodies: dict[str, bytes] = {}
    pos = 0
    for sha in shas:  # replies come in request order
        end = raw.find(b"\n", pos)
        if end < 0:
            break
        header = raw[pos:end].split(b" ")
        pos = end + 1
        if len(header) != 3:  # `<name> missing` / `<name> ambiguous`: no body follows
            continue
        size = int(header[2])
        if header[1] == b"blob":
            bodies[sha] = raw[pos:pos + size]
        pos += size + 1
    written = 0
    for rel, sha in wanted:
        if sha not in bodies:
            continue
        target = clone / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(bodies[sha])
        written += 1
    return written


def align_expected_branch(clone: Path, params: dict, source_root: Path | None = None) -> str | None:
    """Check out, in the clone, the branch the run's emitted script promised to commit onto
    (`CommitRequest.expected_branch`), so the landing's branch gate sees the branch the run saw; with
    `source_root`, also copy the plan the script names (`plan_path`) when the clone lacks it.
    Returns the branch, or None when the script names none or cannot be read."""
    from coordinator_core.ops.dispatch_emit.land_run_halt import _run_request

    request = _run_request(clone, params.get("script_path"))[0]
    plan_rel = getattr(request, "plan_path", None) if request is not None else None
    if source_root is not None and isinstance(plan_rel, str) and not Path(plan_rel).is_absolute() and ".." not in Path(plan_rel).parts:
        if (source_root / plan_rel).is_file() and not (clone / plan_rel).exists():
            (clone / plan_rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_root / plan_rel, clone / plan_rel)
    branch = getattr(request, "expected_branch", None) if request is not None else None
    if not branch:
        return None
    if not run_git(["checkout", "-q", "-B", branch], cwd=str(clone)).ok:
        raise RuntimeError(f"git checkout -B {branch} failed in {clone}")
    return branch


def enter_record_fixture(stack: ExitStack, source_root: Path, params: dict, *, prefix: str, label: str) -> Path:
    """Enter a `record_fixture_repo` of the run's `doc_paths` (the committed base) on `stack`, point
    `params`' base shas at its commit, and set the committer identity. The record, script and withheld
    paths are then seeded uncommitted by `seed_real_record`, as the run left them."""
    from coordinator_core.benchmarks.isolated_clone import record_fixture_repo

    clone = stack.enter_context(record_fixture_repo(source_root, params.get("doc_paths") or [], prefix=prefix, label=label))
    head = run_git(["rev-parse", "HEAD"], cwd=str(clone))
    if not head.ok:
        raise RuntimeError(f"git rev-parse HEAD failed in {clone}")
    sha = head.stdout.strip()
    params["run_base_sha"] = sha
    params["inline_review"]["prep"]["run_base_sha"] = sha
    for key, value in (("user.email", "t@example.com"), ("user.name", "t"), ("commit.gpgsign", "false")):
        if not run_git(["config", key, value], cwd=str(clone)).ok:
            raise RuntimeError(f"git config {key} failed in {clone}")
    return clone


def in_window_halted_runs(clone: Path) -> list:
    """Run ids under `clone/state/warp` whose `halted.json` is a `halted` marker younger than
    `run_token.TTL_SECONDS` (by the run-id stamp the landing gates read, else the marker's mtime)."""
    from coordinator_core.ops.dispatch_emit import halted_run, run_token, stopped_runs
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    base = clone / RECORD_DIR_ROOT
    if not base.is_dir():
        return []
    now = time.time()
    out = []
    for entry in sorted(os.scandir(base), key=lambda e: e.name):
        marker_file = Path(entry.path) / halted_run.HALTED_FILE
        if not entry.is_dir() or not marker_file.is_file():
            continue
        marker = halted_run._read(Path(entry.path))  # private to the landing gates, as is _stamp_epoch below: rename in lockstep
        if marker is None or marker.get("status") != halted_run.STATUS_HALTED:
            continue
        stamp = stopped_runs._stamp_epoch(entry.name)
        if stamp is None:
            stamp = marker_file.stat().st_mtime
        if now - stamp <= run_token.TTL_SECONDS:
            out.append(entry.name)
    return out


def scale_halted_runs(clone: Path, scale: int) -> int:
    """Copy each in-window halted run `scale - 1` times inside `clone` as `<run>-x<k>` (k from 2): its
    record dir with fresh mtimes and its halt-withheld index entry with a fresh `at_ns`. Writes only
    under `clone`. Returns the in-window halted count after scaling (`scale` times the original)."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.halted_withheld_index import INDEX_DIR

    if scale < 1:  # no test yet: belongs in test_land_run_leg_budget_profile.py
        raise ValueError(f"--halted-scale must be >= 1, got {scale}")
    runs = in_window_halted_runs(clone)
    for run in runs:
        for k in range(2, scale + 1):
            twin = f"{run}-x{k}"
            shutil.copytree(clone / RECORD_DIR_ROOT / run, clone / RECORD_DIR_ROOT / twin, copy_function=shutil.copy, dirs_exist_ok=True)
            entry = clone / INDEX_DIR / f"{run}.json"
            if entry.is_file():
                body = _json_of(entry)
                body["at_ns"] = time.time_ns()
                (clone / INDEX_DIR / f"{twin}.json").write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    return len(runs) * scale


def seed_parse_verdicts(clone: Path) -> int:
    """Fill the clone's parse-verdict cache for each dirty `.py` the way the run's earlier producers
    (`measured_rev`, `review_prep`) do over the same bytes, before the timed land. Returns the `.py`
    count parsed; the parse itself is not part of any timed leg."""
    from coordinator_core.ops.dispatch_emit import landing_integrity

    status = run_git(["status", "--porcelain", "-z", "--untracked-files=all"], cwd=str(clone))
    if not status.ok:
        raise RuntimeError(f"git status failed in {clone}")
    dirty = [e[3:] for e in status.stdout.split("\0") if len(e) > 3 and e[3:].endswith(".py")]
    landing_integrity.unparseable_py(clone, dirty)
    return len(dirty)


def await_workers_ready(procs: dict, sync: Path) -> None:
    """Block until every worker in `procs` has written `ready-<tag>` into `sync`; a worker that exits first is an error."""
    give_up = time.monotonic() + WORKER_WAIT_SECS
    while not all((sync / f"ready-{tag}").exists() for tag in procs):
        dead = [t for t, p in procs.items() if p.poll() is not None]
        if dead or time.monotonic() > give_up:
            raise RuntimeError(f"live workers not ready (exited early: {dead}): {_result_stderr(procs, dead)}")
        time.sleep(0.01)


def run_real_record(run_id: str, source_root: Path, attribute: bool, halted_scale: int = 1, seed_verdicts: bool = True,
                    live_siblings: int = 0) -> list:
    """Replay `run_id`'s land_run in a throwaway clone of `source_root`, stopping before the commit leg.
    `halted_scale` K multiplies the clone's in-window halted runs (`scale_halted_runs`).
    `seed_verdicts` False leaves the parse-verdict cache cold: the landing parses every changed `.py` itself.
    `live_siblings` N lands N sibling runs, each in its own process, in the clone at the moment the replay starts
    (the go-file barrier of `run_live`); the sibling outcomes ride on the whole-op row."""
    from coordinator_core.ops.dispatch_emit import land_run
    from coordinator_core.session import core as session_core

    declare_benchmark_origin()
    _bind_session()
    params = real_record_params(source_root, run_id)
    procs: dict = {}
    with ExitStack() as stack:
        if live_siblings:
            from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise
            from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone

            workdir = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="lrrs-")
            stack.callback(rmtree_or_raise, workdir, label="land-run-real-record-siblings")
            stack.enter_context(fixture_settings_home(workdir))
        clone = enter_record_fixture(stack, source_root, params, prefix="lrrr", label="land_run real-record")
        seed_real_record(source_root, clone, run_id, stack)
        align_expected_branch(clone, params, source_root)
        halted_in_window = scale_halted_runs(clone, halted_scale)
        seeded = seed_parse_verdicts(clone) if seed_verdicts else 0
        session_core.init(SELF, cwd=str(clone))
        sync = None
        if live_siblings:
            add_live_sibling_runs(clone, live_siblings)
            sync = workdir / "sync"
            sync.mkdir()
            procs = _spawn_workers([f"s{i}" for i in range(live_siblings)], clone, params["run_base_sha"], sync, False)
            stack.callback(lambda: [p.kill() for p in procs.values() if p.poll() is None])
            await_workers_ready(procs, sync)

        def call(root: Path, _base: str) -> dict:
            land_run._launch_close_job = lambda *a, **k: True
            if sync is None:
                return land_run._handler(dict(params), repo_root=root / ".git")
            with _siblings_live():  # the fixture siblings carry no session dir; without this they read dead and the spine leg is never reached
                (sync / "go").write_text("1", encoding="utf-8")
                return land_run._handler(dict(params), repo_root=root / ".git")

        rows = profile_land(clone, params["run_base_sha"], attribute=attribute, call=call, stop_before_commit=True, legs=True)
        outcomes = {tag: _result_of(tag, proc)["outcome"] for tag, proc in procs.items()}
    for row in rows:
        row.attribution["run_id"] = run_id
        row.attribution["live_siblings"] = live_siblings
    rows[0].attribution["halted_in_window"] = halted_in_window
    rows[0].attribution["halted_scale"] = halted_scale
    rows[0].attribution["parse_verdicts_seeded_py"] = seeded
    rows[0].attribution["live_sibling_outcomes"] = outcomes
    return rows


#: (module, attribute) pairs wrapped inside the script_read span: each call's process time and spawns are one attribution row.
STEP_TARGETS = (
    ("coordinator_core.ops.dispatch_emit.commit_request", "parse_manifest_marker"),
    ("coordinator_core.ops.dispatch_emit.commit_request", "parse_marker"),
    ("coordinator_core.ops.dispatch_emit.commit_request", "plan_deliverable_id"),
    ("coordinator_core.git.git_state", "head_branch"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_recovery_chunks"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_credit_absent_siblings"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_reconcile_prep"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_read_rel"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_close_kind"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_end_belt"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_ledger_gate"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_stamp_ancestry_gate"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_objective_gate"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_cited_sizing"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_stage_returns"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_grade"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_partial_chunks"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_credited_absent_chunks"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_read_credits"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_own_prefix_files"),
    ("coordinator_core.ops.dispatch_emit.land_run", "inherited_scope"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_widen_unguarded_breach"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_measured_record"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_run_record_paths"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_recorded_post_checkpoint"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_revise_widened_writes"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_stamp_usage"),
    ("coordinator_core.ops.dispatch_emit.land_run", "_within_handoffs_home"),
    ("coordinator_core.ops.dispatch_emit.review_floor", "floor_code_paths"),
    ("coordinator_core.ops.dispatch_emit.review_floor", "verdict_count"),
    ("coordinator_core.ops.dispatch_emit.upstream_behind", "check"),
    ("coordinator_core.ops.dispatch_emit.run_artifacts", "candidate_paths"),
    ("coordinator_core.ops.dispatch_emit.terminal_commit_ledger", "_ledger_departures"),
    ("coordinator_core.ops.workflow_fire.finalizer", "review_owner"),
    ("coordinator_core.ops.review_mint.wave_bookkeeping", "bookkeep_wave"),
    ("coordinator_core.ops.review_mint.wave_bookkeeping", "landing_run_diff"),
)


class StepMeter:
    """Wraps each `STEP_TARGETS` function so a call inside the script_read span records its process time
    and spawns (inclusive; `nested` when another step was already open). A module not yet imported is
    wrapped the moment `ImportMeter` sees it load, so a cold engine's first import stays a cold import."""

    def __init__(self, prof: "Profiler") -> None:
        self.prof = prof
        self.rows: list = []
        self.depth = 0
        self.pending = list(STEP_TARGETS)
        self.originals: list = []

    def _wrap(self, label: str, fn: "Callable") -> "Callable":
        prof = self.prof

        def wrapper(*a, **k) -> object:
            if not prof.in_span:
                return fn(*a, **k)
            t0, s0 = prof.tree_ms(), prof.spawns
            nested = self.depth > 0
            self.depth += 1
            try:
                return fn(*a, **k)
            finally:
                self.depth -= 1
                self.rows.append({"step": label, "process_time_ms": round(prof.tree_ms() - t0, 3),
                                  "spawns": prof.spawns - s0, "nested": nested})

        wrapper.__wrapped__ = fn
        return wrapper

    def patch_loaded(self) -> None:
        """Wrap every pending target whose module is in `sys.modules`."""
        still = []
        for mod_name, attr in self.pending:
            mod = sys.modules.get(mod_name)
            fn = getattr(mod, attr, None) if mod is not None else None
            if fn is None or not callable(fn):
                still.append((mod_name, attr))
                continue
            self.originals.append((mod, attr, fn))
            setattr(mod, attr, self._wrap(f"{mod_name.rsplit('.', 1)[-1]}.{attr}", fn))
        self.pending = still

    def install(self) -> "Callable[[], None]":
        self.patch_loaded()

        def undo() -> None:
            for mod, attr, fn in reversed(self.originals):
                setattr(mod, attr, fn)

        return undo

    def table(self) -> list:
        """One row per step name: calls, summed inclusive process ms and spawns, and the outermost-call
        subtotal (`outer_ms`), sorted by `outer_ms` descending."""
        by_step: dict = {}
        for r in self.rows:
            e = by_step.setdefault(r["step"], {"step": r["step"], "calls": 0, "process_time_ms": 0.0, "spawns": 0, "outer_ms": 0.0, "outer_spawns": 0})
            e["calls"] += 1
            e["process_time_ms"] = round(e["process_time_ms"] + r["process_time_ms"], 3)
            e["spawns"] += r["spawns"]
            if not r["nested"]:
                e["outer_ms"] = round(e["outer_ms"] + r["process_time_ms"], 3)
                e["outer_spawns"] += r["spawns"]
        return sorted(by_step.values(), key=lambda e: -e["outer_ms"])

    def outer_totals(self) -> tuple:
        """`(process_ms, spawns)` of the outermost step calls: what the steps explain of the span."""
        outer = [r for r in self.rows if not r["nested"]]
        return round(sum(r["process_time_ms"] for r in outer), 3), sum(r["spawns"] for r in outer)


class ImportMeter:
    """Times each outermost `import` inside the span that loaded a module (a cold load); warm imports cost nothing recorded."""

    def __init__(self, prof: "Profiler", steps: StepMeter) -> None:
        self.prof = prof
        self.steps = steps
        self.rows: list = []
        self.depth = 0
        self.real = None

    def _imp(self, name, *a, **k) -> object:
        if not self.prof.in_span or self.depth:
            try:
                return self.real(name, *a, **k)
            finally:
                if self.steps.pending:
                    self.steps.patch_loaded()
        before, t0 = len(sys.modules), time.process_time()
        self.depth += 1
        try:
            return self.real(name, *a, **k)
        finally:
            self.depth -= 1
            if len(sys.modules) > before:
                self.rows.append({"module": name, "process_time_ms": round((time.process_time() - t0) * 1000.0, 3),
                                  "new_modules": len(sys.modules) - before})
            if self.steps.pending:
                self.steps.patch_loaded()

    def install(self) -> "Callable[[], None]":
        import builtins

        self.real = builtins.__import__
        builtins.__import__ = self._imp

        def undo() -> None:
            builtins.__import__ = self.real

        return undo

    def summary(self) -> dict:
        top = sorted(self.rows, key=lambda r: -r["process_time_ms"])[:12]
        return {"cold_imports": len(self.rows), "process_time_ms": round(sum(r["process_time_ms"] for r in self.rows), 3),
                "new_modules": sum(r["new_modules"] for r in self.rows), "top": top}


def _git_command(argv: object) -> list | None:
    """The argv when it is a git executable, else None."""
    if isinstance(argv, (list, tuple)) and argv:
        head = str(argv[0]).replace("\\", "/").rsplit("/", 1)[-1].lower()
        if head in ("git", "git.exe"):
            return [str(part) for part in argv]
    return None


def _git_tree_costs(root: Path, cmds: list) -> list:
    """One `single_invocation_tree_process_time` per distinct git argv, cwd `root`."""
    from coordinator_core.benchmarks.process_time import single_invocation_tree_process_time

    out, seen = [], set()
    for cmd in cmds:
        key = tuple(cmd)
        if key in seen:
            continue
        seen.add(key)
        try:
            measured = single_invocation_tree_process_time(list(cmd), cwd=str(root))
        except OSError as exc:
            out.append({"argv": list(cmd), "process_time_ms": None, "error": str(exc)})
            continue
        out.append({
            "argv": list(cmd),
            "process_time_ms": measured["process_time_ms"],
            "procs": measured["procs"],
            "rc": measured["rc"],
        })
    return out


def bar_script_text(manifest_rel: str, size: int = SCRIPT_READ_BAR_BYTES) -> str:
    """An emitted-shape workflow script of exactly `size` bytes (ASCII): a header, the ask-run manifest
    marker naming `manifest_rel`, then agent-call lines and one closing comment line that makes up the remainder."""
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER

    head = f"// emitted\n{ASK_MANIFEST_MARKER}{manifest_rel}\n"
    lines = [head]
    need = size - len(head)
    i = 0
    while True:
        line = f"  const out{i:06d} = await agent('row C{i % 97}', {{ model: 'sonnet', brief: 'scratch/warp/run/briefs/C{i % 97}.md', tag: 'step-{i:06d}' }});\n"
        left = need - len(line)
        if left < 0 or 0 < left < 3:
            break
        lines.append(line)
        need = left
        i += 1
    if need >= 3:
        lines.append("//" + "p" * (need - 3) + "\n")
    return "".join(lines)


def install_ask_run(root: Path, base: str, run_id: str, script_text: Callable) -> dict:
    """An ask run for `run_id` in `root`: manifest, marker file, bound requirements ledger and a script
    `script_text(manifest_rel)` naming the manifest, written at `SCRIPT`. Returns the `land_run` params."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, StageManifest
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
    from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed

    manifest_rel = f"{RECORD_DIR_ROOT}/{run_id}/manifest.json"
    marker_rel = f"{RUN_DIR_ROOT}/{run_id}/commit-request.txt"
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=(PATH_P,)),), plan_path=PLAN)
    _write(root, marker_rel, render_marker(request) + "\n")
    manifest = StageManifest(run_dir=f"{RUN_DIR_ROOT}/{run_id}", rows=(), review_declared_paths=(), marker_path=marker_rel)
    _write(root, manifest_rel, json.dumps(manifest.to_json()))
    _write(
        root, BAR_SIZING,
        "schema: sizing-object\nintent: Script-read bar fixture, verbatim.\nestimate:\n  tshirt: S\n  provisional: true\n"
        "route: spec-dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
        "premise:\n  provenance: read\n  evidence: fixture\npm_verbatims:\n- turn: 1\n  text: ship p.py\n",
    )
    rl.start(root, run_id, all_of_pm_ask=False)
    rl.bind(root, run_id, BAR_SIZING)
    journal_edit(root, run_id)
    text = script_text(manifest_rel)
    _write(root, SCRIPT, text)
    review = {**reviewed(), "prep": {"run_base_sha": base}}
    params = {
        "script_path": SCRIPT, "incomplete_chunks": [], "inline_review": review, "session_id": SELF,
        "run_id": run_id, "run_base_sha": base,
        "ledger_verdict": {"items": [{"id": "R1", "status": "met", "met_by": PATH_P, "wired": True}]},
    }
    return params


def build_script_read_bar_fixture(tmp_path: Path, stack: ExitStack) -> dict:
    """The 1028da landing shape up to the `land_run.dirty_scan` mark: a clean checkpointed landing plus an
    ask run (record dir with manifest, run.json and bound requirements ledger; marker file under
    `scratch/warp`; a `SCRIPT_READ_BAR_BYTES` script naming the manifest) and a review-bearing
    `inline_review`, so the span is reached and not refused `unreviewed`.
    Returns `{root, base, run_id, script, params}`."""
    root, base = build_land_fixture(tmp_path, mode="clean", tracked=20, chain=3, stack=stack)
    for key, value in (("branch.main.remote", "origin"), ("branch.main.merge", "refs/heads/main"), ("remote.origin.url", str(tmp_path / "clean"))):
        _git(["config", key, value], root)
    _git(["update-ref", "refs/remotes/origin/main", base], root)  # HEAD is ahead of its upstream, as a live landing's is
    run_id = f"ask-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-1028da"
    params = install_ask_run(root, base, run_id, bar_script_text)
    return {"root": root, "base": base, "run_id": run_id, "script": SCRIPT, "params": params}


def _spans(prof: Profiler) -> list:
    """Each `script_read` mark to the next `dirty_scan` mark, per attempt: tree ms, own-process ms, spawns."""
    out, opened = [], None
    for (leg, ms, spawns, _r), (_leg, own) in zip(prof.marks, prof.own_marks):
        if leg == LEG_SCRIPT_READ:
            opened = (ms, own, spawns)
        elif leg == LEG_DIRTY_SCAN and opened is not None:
            out.append({"process_time_ms": round(ms - opened[0], 3), "child_cpu_ms": round(max(0.0, (ms - opened[0]) - (own - opened[1])), 3),
                        "spawns": spawns - opened[2]})
            opened = None
    return out


def _script_micro(root: Path, script_rel: str) -> dict:
    """Process ms of the standalone reads the span's text scans do: the read itself (outside the leg), one
    `parse_manifest_marker`, and the `splitlines` + `startswith` pass."""
    from coordinator_core.ops.dispatch_emit.commit_request import MARKER_PREFIX, parse_manifest_marker

    t0 = time.process_time()
    text = (root / script_rel).read_text(encoding="utf-8")
    t1 = time.process_time()
    parse_manifest_marker(text)
    t2 = time.process_time()
    any(ln.startswith(MARKER_PREFIX) for ln in text.splitlines())
    t3 = time.process_time()
    return {"script_bytes": len(text.encode("utf-8")), "read_text_ms": round((t1 - t0) * 1000.0, 3),
            "parse_manifest_marker_ms": round((t2 - t1) * 1000.0, 3), "splitlines_scan_ms": round((t3 - t2) * 1000.0, 3)}


def _land_to_dirty_scan(root: Path, params: dict) -> tuple:
    """One `land_run._handler` over `params`, stopped at the `land_run.dirty_scan` mark. Returns
    `(profiler, steps, imports, result_or_none, error)`."""
    from unittest import mock

    from coordinator_core.ops.dispatch_emit import land_run

    prof = Profiler(False, stop_at=LEG_DIRTY_SCAN)
    steps = StepMeter(prof)
    imports = ImportMeter(prof, steps)
    undo = _install(prof)
    undo_steps = steps.install()
    undo_imports = imports.install()
    result, error = None, ""
    prof.meter.start()
    prof.start_ms = prof.tree_ms()
    arm_read_counter()
    try:
        with mock.patch.object(land_run, "_launch_close_job", lambda *a, **k: True):
            result = land_run._handler(dict(params), repo_root=root / ".git")
    except StopBeforeCommit:
        error = ""
    except BaseException as exc:  # noqa: BLE001 -- a raised op is a row, not a crash of the harness
        error = type(exc).__name__
    finally:
        disarm_read_counter()
        undo_imports()
        undo_steps()
        undo()
        prof.meter.stop_ms()
    return prof, steps, imports, result, error


def measure_script_read(root: Path, params: dict, *, engine: str, warmup: bool) -> list:
    """The `leg:land_run.script_read` row (the land_deadline ledger) and the `land_run.script_read-span` row
    (the whole span, with per-step, import, spawn-site and standalone-read attribution), landing once at
    `dirty_scan`. `warmup` lands once first and discards it. Both rows say `reached` False when the landing
    refused or raised before the span closed."""
    if warmup:
        _land_to_dirty_scan(root, params)
    preloaded = len(sys.modules)
    prof, steps, imports, result, error = _land_to_dirty_scan(root, params)
    attempts = _spans(prof)
    reached = bool(attempts)
    worst = max(attempts, key=lambda a: a["process_time_ms"]) if attempts else {"process_time_ms": 0.0, "child_cpu_ms": 0.0, "spawns": 0}
    script_legs = [e for e in prof.ledger_legs if e.get("leg") == LEG_SCRIPT_READ]
    worst_leg = max(script_legs, key=lambda e: float(e.get("process_time_ms") or 0.0)) if script_legs else {}
    leg_attempts = [
        {"process_time_ms": float(e.get("process_time_ms") or 0.0), "child_cpu_ms": float(e.get("child_cpu_ms") or 0.0),
         "spawns": int(e.get("spawns") or 0)}
        for e in script_legs
    ]
    outcome = error and f"raised:{error}" or (_outcome(result) if result is not None else "stopped_at_dirty_scan")
    outer_ms, outer_spawns = steps.outer_totals()
    common = {"engine": engine, "reached": reached, "outcome": outcome, "preloaded_modules": preloaded,
              "error": (result or {}).get("error", "") if isinstance(result, dict) else ""}
    leg_row = AxisRow(
        AXIS_SCRIPT_READ_LEG, float(worst_leg.get("process_time_ms", 0.0)), int(worst_leg.get("spawns", 0)), 0,
        {**common, "source": "land_deadline.leg_costs", "bytes_read": worst_leg.get("bytes_read", 0),
         "measured": bool(script_legs), "attempts": leg_attempts},
        0, float(worst_leg.get("child_cpu_ms", 0.0)),
    )
    span_row = AxisRow(
        AXIS_SCRIPT_READ_SPAN, worst["process_time_ms"], worst["spawns"], 0,
        {**common, "attempts": attempts, "steps": steps.table(), "steps_outer_ms": outer_ms, "steps_outer_spawns": outer_spawns,
         "unattributed_ms": round(worst["process_time_ms"] - outer_ms, 3), "imports": imports.summary(),
         "spawn_sites": dict(sorted(prof.spawn_sites.items(), key=lambda kv: -kv[1])),
         "git_callees": _git_tree_costs(root, prof.git_cmds),
         "micro": _script_micro(root, params["script_path"]), "measured": reached},
        0, 0.0,  # process_time_ms is already tree time; the descendants' share is in attempts[].child_cpu_ms
    )
    return [leg_row, span_row]


def _bar_worker(root: Path, params_file: Path) -> int:
    """The cold-engine child: the engine's own module (`land_run`) loaded, nothing the span imports function-locally, then one land."""
    declare_benchmark_origin()
    _bind_session()
    from coordinator_core.ops.dispatch_emit import land_run  # noqa: F401

    params = json.loads(params_file.read_text(encoding="utf-8"))
    rows = measure_script_read(root, params, engine="cold", warmup=False)
    print(RESULT_MARK + json.dumps([asdict(r) for r in rows]))
    return 0


def run_script_read_bar(workdir: Path, *, cold: bool) -> list:
    """Build the 1028da-size fixture under `workdir` and measure the script_read leg and span: in a fresh
    `sys.executable` child when `cold`, else in this process after one discarded warm-up landing."""
    declare_benchmark_origin()
    _bind_session()
    with fixture_settings_home(workdir), ExitStack() as stack:
        fx = build_script_read_bar_fixture(workdir, stack)
        if not cold:
            return measure_script_read(fx["root"], fx["params"], engine="warm", warmup=True)
        params_file = workdir / "bar-params.json"
        params_file.write_text(json.dumps(fx["params"]), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--bar-worker", "--worker-root", str(fx["root"]), "--worker-params", str(params_file)],
            capture_output=True, text=True, timeout=WORKER_WAIT_SECS, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for line in reversed(proc.stdout.splitlines()):
            if line.startswith(RESULT_MARK):
                return [AxisRow(**r) for r in json.loads(line[len(RESULT_MARK):])]
        raise RuntimeError(f"cold-engine child rc={proc.returncode} printed no result: {proc.stderr.strip()[-600:]}")


def bar_verdict(rows: list) -> list:
    """Why the rows are over the bar: one line per breach of `SCRIPT_READ_BAR_MS` on `process_time_ms`
    (child CPU is not added), `SCRIPT_READ_BAR_SPAWNS`, a git callee's tree CPU, or a span the landing
    never closed. Empty when every row is inside. Each attempt is judged on its own, not summed."""
    out = []
    for r in rows:
        if r.attribution.get("reached") is False:
            out.append(f"{r.axis}: span not reached ({r.attribution.get('outcome')}: {r.attribution.get('error')})")
            continue
        if r.process_time_ms > SCRIPT_READ_BAR_MS:
            out.append(f"{r.axis}: {r.process_time_ms:.1f}ms process_time_ms over {SCRIPT_READ_BAR_MS:.0f}ms")
        if r.spawns > SCRIPT_READ_BAR_SPAWNS:
            out.append(f"{r.axis}: {r.spawns} spawns over {SCRIPT_READ_BAR_SPAWNS}")
        for i, a in enumerate(r.attribution.get("attempts", [])):
            if a["process_time_ms"] > SCRIPT_READ_BAR_MS or a["spawns"] > SCRIPT_READ_BAR_SPAWNS:
                out.append(f"{r.axis}: attempt {i} {a['process_time_ms']:.1f}ms {a['spawns']} spawns")
        for callee in r.attribution.get("git_callees") or []:
            ms = callee.get("process_time_ms")
            shown = " ".join(str(part) for part in (callee.get("argv") or [])[:3])
            if not isinstance(ms, (int, float)) or ms > SCRIPT_READ_BAR_MS:
                out.append(f"{r.axis}: git {shown} tree {ms}ms over {SCRIPT_READ_BAR_MS:.0f}ms")
    return out


def over_bar_legs(rows: list) -> list:
    """The `leg:<name>` axes whose `over_bar` is set against `PER_LEG_BAR_MS`; the excepted bulk retest is gated on its own process time, excluding its child scoped-test run."""
    return [r.axis for r in rows if r.axis.startswith(LEG_AXIS_PREFIX) and r.attribution.get("over_bar")]


def render(rows: list) -> str:
    out = [f"{'axis':42} {'proc_ms':>9} {'spawns':>6} {'reads':>6} {'parses':>6}  note"]
    for r in rows:
        bar = LEG_BAR_MS if r.axis != WHOLE_OP else BAR_MS
        if r.attribution.get("excepted"):
            bar = float("inf")
        calls = r.attribution.get("calls", [])
        note = r.attribution.get("outcome") or (
            "not_reached" if r.attribution.get("not_reached") else f"calls={calls if isinstance(calls, int) else len(calls)}" if "calls" in r.attribution else ""
        )
        out.append(f"{r.axis:42} {r.process_time_ms:9.1f} {r.spawns:6d} {r.reads:6d} {r.spine_parses:6d}  {'OVER ' if r.process_time_ms > bar or r.attribution.get('over_bar') else 'ok '}{note}")
    for r in rows:
        for leg in r.attribution.get("legs", []):
            out.append(f"  leg {leg['leg']:42} -> {leg['to']:40} {leg['process_time_ms']:9.1f}ms {leg['spawns']:4d} spawns {leg['reads']:5d} reads")
    for r in rows:
        for s in r.attribution.get("steps", []):
            out.append(f"  [{r.axis}] step {s['step']:52} {s['outer_ms']:9.1f}ms outer {s['process_time_ms']:9.1f}ms incl {s['spawns']:3d} spawns {s['calls']:3d}x")
        if "imports" in r.attribution:
            imp = r.attribution["imports"]
            out.append(f"  [{r.axis}] imports {imp['process_time_ms']:.1f}ms over {imp['cold_imports']} cold loads, {imp['new_modules']} modules; unattributed {r.attribution['unattributed_ms']:.1f}ms")
        for site, n in r.attribution.get("spawn_sites", {}).items():
            out.append(f"  [{r.axis}] spawn x{n} at {site}")
    for r in rows:
        for f in r.attribution.get("top_functions", []):
            out.append(f"  [{r.axis}] {f['cum_ms']:8.1f} cum {f['self_ms']:8.1f} self {f['calls']:6d}x {f['fn']}")
    return "\n".join(out)


def _halt_module(i: int, edited: bool) -> str:
    """Product module `i`: imports module `i - 1`, so the fixture's modules form one import chain."""
    head = [f'"""Halt-landing module {i}."""', ""]
    if i:
        head += [f"from pkg import m{i - 1:03d}", ""]
    body = [f"VALUE_{i} = {i}", ""]
    for j in range(HALT_MODULE_FUNCTIONS):
        prior = f"m{i - 1:03d}.fn_{j}(x)" if i else "x"
        body += ["", f"def fn_{j}(x):", f'    """Step {j}."""', f"    return {prior} + {j}", ""]
    if edited:
        body += ["", f"EDITED_{i} = True", ""]
    return "\n".join(head + body)


def _halt_test(i: int, edited: bool) -> str:
    want = f"    assert m{i:03d}.EDITED_{i}\n" if edited else "    pass\n"
    return f'"""Test of module {i}."""\n\nfrom pkg import m{i:03d}\n\n\ndef test_m{i:03d}():\n{want}'


def halt_landing_paths(files: int) -> tuple:
    """`(products, tests)`: the `files` changed paths of the fixture, each test importing one product."""
    if files < 2:
        raise ValueError(f"--halt-landing-files must be >= 2, got {files}")
    tests = files // 2
    return (tuple(f"pkg/m{i:03d}.py" for i in range(files - tests)),
            tuple(f"pkg/tests/test_m{i:03d}.py" for i in range(tests)))


def seed_peer_records(source_root: Path, root: Path) -> int:
    """Copy the source repo's `state/warp` peer records (`HALT_PEER_RECORDS`, mtimes kept) and its
    halt-withheld index into `root`; the parse caches are not copied. Returns the files copied."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.halted_withheld_index import INDEX_DIR

    copied = 0
    base = source_root / RECORD_DIR_ROOT
    for entry in (os.scandir(base) if base.is_dir() else ()):
        if not entry.is_dir():
            continue
        target = root / RECORD_DIR_ROOT / entry.name
        for name in HALT_PEER_RECORDS:
            src = os.path.join(entry.path, name)
            if os.path.isfile(src):
                target.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, target / name)
                copied += 1
    if (source_root / INDEX_DIR).is_dir():
        shutil.copytree(source_root / INDEX_DIR, root / INDEX_DIR, dirs_exist_ok=True)
    return copied


def build_halt_landing_fixture(source_root: Path, files: int, case: str, stack: ExitStack, peers: SharedCorpus | None = None) -> tuple:
    """A throwaway repo on `stack` holding `source_root`'s peer records and `files` changed Python and
    test paths named by the run's measured-rev.json, touch journal and manifest write baseline, under a
    `case` halt (`HALT_CASES`). For `dependents_unstarted` every other path has a recorded blob, so
    eviction splits them into landable and parked. With `peers` (a `SharedCorpus` of the peer records),
    records and index are lent until `stack` unwinds instead of copied. Returns `(root, run_id, params)`."""
    from coordinator_core.benchmarks.isolated_clone import record_fixture_repo
    from coordinator_core.git import commit as git_commit
    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit.ask_contract import (
        HALTED_RECORD_PARAM, RECORD_DIR_ROOT, RUN_DIR_ROOT, measured_rev_record_path,
    )
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
    from coordinator_core.ops.dispatch_emit import halt_tree_evict
    from coordinator_core.session import core as session_core
    from coordinator_core.session import scope as session_scope
    from coordinator_core.session import touch_record

    if case not in HALT_CASES:
        raise ValueError(f"unknown halt case {case!r}")
    products, tests = halt_landing_paths(files)
    changed = (*products, *tests)
    root = stack.enter_context(record_fixture_repo(source_root, (), prefix="lrhl", label="land_run halt-landing"))
    for key, value in (("user.email", "t@example.com"), ("user.name", "t"), ("core.autocrlf", "false"), ("commit.gpgsign", "false")):
        _git(["config", key, value], root)
    if peers is None:
        seed_peer_records(source_root, root)
    else:
        peers.attach(root)
        stack.callback(peers.detach, root)
        lend_index(source_root, root, stack)
    seeds = ["docs/plans/seed.md", "archive/.keep", "pkg/__init__.py", "pkg/tests/__init__.py"]
    _write(root, seeds[0], "seed\n")
    _write(root, seeds[1], "onboarded\n")  # `repo_standing.is_onboarded`: an unonboarded repo withholds every run artifact
    _write(root, seeds[2], "")
    _write(root, seeds[3], "")
    for i, rel in enumerate(products):
        _write(root, rel, _halt_module(i, edited=False))
    for i, rel in enumerate(tests):
        _write(root, rel, _halt_test(i, edited=False))
    _git(["add", "--", *seeds, *changed], root)
    _git(["commit", "-q", "-m", "halt-landing base"], root)
    head = run_git(["rev-parse", "HEAD"], cwd=str(root)).stdout.strip()
    common = resolve_git_common_dir(root)
    baseline = {rel: git_objects.write_object(common, b"blob", (root / rel).read_bytes()) for rel in changed}

    for i, rel in enumerate(products):
        _write(root, rel, _halt_module(i, edited=True))
    for i, rel in enumerate(tests):
        _write(root, rel, _halt_test(i, edited=True))
    blobs = {rel: git_commit.checkin_blob_sha(root, rel) for rel in changed}

    run_id = f"ask-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-aaaaaa"
    record = f"{RECORD_DIR_ROOT}/{run_id}"
    _write(root, f"{record}/ask.md", "ask\n")
    _write(root, f"{record}/run.json", "{}\n")
    _write(root, f"{record}/manifest.json",
           json.dumps({"rows": [], "doc_writes": [], "head_sha": head, "write_baseline": baseline}))
    measured = measured_rev_record_path(root, run_id)
    measured.parent.mkdir(parents=True, exist_ok=True)
    measured.write_text(json.dumps({"base_sha": head, "paths": list(changed), "removed": [], "blobs": blobs}), encoding="utf-8")
    if case == "dependents_unstarted":
        # evicted.json outranks withheld-own-delta.json, which the landing rewrites before eviction reads it.
        _write(root, f"{record}/{halt_tree_evict.EVICTED_FILE}",
               json.dumps({rel: {"blob": blobs[rel], "head": None} for rel in changed[::2]}))
    _write(root, f"{RUN_DIR_ROOT}/{run_id}/submission.json", json.dumps({"submitted_at": time.time() - 60.0}))
    _write(root, "reports/C1.md", "DONE: C1\n")
    marker = render_marker(CommitRequest(
        chunks=(ChunkCommit(id="C1", title="C1", paths=changed, report="reports/C1.md"),),
        session_id=None, repo_root=None, plan_path=None,
    ))
    _write(root, "run.mjs", f"{marker}\n")

    session_core.init(HALT_SESSION, cwd=str(root))
    sink = touch_record.sink_path(session_dir_for(root / ".git", HALT_SESSION))
    for rel in changed:
        session_scope.touch(HALT_SESSION, rel, cwd=str(root), kind="w")
        touch_record.append_event(
            sink, session_id=HALT_SESSION, agent_id=None, verb="T", path=rel,
            content_hash=touch_record.compute_content_hash(root / rel), kind="w",
        )
    halted = {"halted": case}
    if case == "review_blocked":
        halted.update(blocker="failing_test", failing=[f"{tests[0]}::test_m000"])
    params = {"script_path": "run.mjs", "run_id": run_id, "run_base_sha": head, "session_id": HALT_SESSION,
              HALTED_RECORD_PARAM: halted}
    return root, run_id, params


def _halt_worker(root: Path, params_file: Path, attribute: bool) -> int:
    """One cold halt landing in a fresh interpreter that has imported `land_run` only."""
    declare_benchmark_origin()
    from coordinator_core.ops.dispatch_emit import land_run  # noqa: F401

    params = json.loads(params_file.read_text(encoding="utf-8"))

    def call(land_root: Path, _base: str) -> dict:
        return _call_land_params(params, land_root)

    rows = profile_land(root, "", attribute=attribute, call=call, legs=True)
    print(RESULT_MARK + json.dumps([asdict(r) for r in rows]))
    return 0


def run_halt_landing(source_root: Path, files: int, attribute: bool) -> list:
    """Each halt case landed through the commit in its own fixture repo and fresh interpreter. Rows
    carry `halt_case`; the whole-op row also carries `committed`, `landed_files` (changed fixture paths the
    halt commit holds), `refused`, `sha` and `overrun`."""
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise
    from coordinator_core.benchmarks.record_corpus import SharedCorpus
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone

    rows: list = []
    saved = dict(os.environ)
    peers_dir = None
    try:
        declare_benchmark_origin()
        os.environ["COORDINATOR_SESSION_ID"] = HALT_SESSION
        os.environ.pop("CLAUDE_SESSION_ID", None)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        peers_dir = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="lrhl-peers-")
        peers = SharedCorpus(source_root, peers_dir, (RECORD_DIR_ROOT,), names=HALT_PEER_RECORDS)
        for case in HALT_CASES:
            workdir = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="lrhl-")
            try:
                with fixture_settings_home(workdir), ExitStack() as stack:
                    root, run_id, params = build_halt_landing_fixture(source_root, files, case, stack, peers)
                    params_file = workdir / "halt-params.json"
                    params_file.write_text(json.dumps(params), encoding="utf-8")
                    before = run_git(["rev-parse", "HEAD"], cwd=str(root)).stdout.strip()
                    proc = subprocess.run(
                        [sys.executable, str(Path(__file__).resolve()), "--halt-worker", "--worker-root", str(root),
                         "--worker-params", str(params_file)] + (["--attribute"] if attribute else []),
                        capture_output=True, text=True, timeout=WORKER_WAIT_SECS,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    after = run_git(["rev-parse", "HEAD"], cwd=str(root)).stdout.strip()
                    landed = run_git(["diff", "--name-only", before, after], cwd=str(root)).stdout.splitlines()
                    changed = {rel for group in halt_landing_paths(files) for rel in group}
            finally:
                rmtree_or_raise(workdir, label="land-run-halt-landing")
            for line in reversed(proc.stdout.splitlines()):
                if line.startswith(RESULT_MARK):
                    case_rows = [AxisRow(**r) for r in json.loads(line[len(RESULT_MARK):])]
                    break
            else:
                raise RuntimeError(f"halt worker {case} rc={proc.returncode} printed no result: {proc.stderr.strip()[-600:]}")
            for row in case_rows:
                row.attribution.update(halt_case=case, halt_files=files, run_id=run_id)
            case_rows[0].attribution.update(committed=after != before, landed_files=len(changed & set(landed)))
            rows.extend(case_rows)
    finally:
        os.environ.clear()
        os.environ.update(saved)
        if peers_dir is not None:
            rmtree_or_raise(peers_dir, label="land-run-halt-landing-peers")
    return rows


def halt_landing_breaches(rows: list, cases: tuple = HALT_CASES) -> list:
    """Why the halt-landing rows fail: a case that did not commit, or whose whole-op process time plus
    child CPU is not under `BAR_MS`. The per-leg 200ms default is not applied. Empty when both pass."""
    whole = {r.attribution.get("halt_case"): r for r in rows if r.axis == WHOLE_OP}
    out = []
    for case in cases:
        row = whole.get(case)
        if row is None:
            out.append(f"{case}: no {WHOLE_OP} row")
            continue
        if row.attribution.get("committed") is not True:
            out.append(f"{case}: no halt commit ({row.attribution.get('outcome')}: {row.attribution.get('error')})")
        total = row.process_time_ms + row.child_cpu_ms
        if total >= BAR_MS:
            out.append(f"{case}: {total:.1f}ms process time plus child CPU, bar {BAR_MS:.0f}ms")
    return out


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--siblings", type=int, default=None, help=f"unlanded sibling runs with a spine and no manifest (default {DEFAULT_SIBLINGS}, 0 with --live-siblings)")
    ap.add_argument("--live-siblings", type=int, default=0, metavar="N", help="N sibling processes landing their own runs in the same tree as the measured land_run")
    ap.add_argument("--worker", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--worker-root", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--worker-base", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--worker-sync", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--claims", type=int, default=0, metavar="N", help="N foreign claim dirs across memo/plan/row claims in the fixture hub, plus one handoff claim for the measured session")
    ap.add_argument("--tracked", type=int, default=DEFAULT_TRACKED)
    ap.add_argument("--chain", type=int, default=DEFAULT_CHAIN)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--attribute", action="store_true", help="cProfile top-20 per span")
    ap.add_argument("--dir", default=None)
    ap.add_argument("--real-record", default=None, metavar="RUN_ID", help="replay a recorded run read-only, stopping before the commit leg")
    ap.add_argument("--source-repo", default=str(_REPO), help="repo whose HEAD and run record --real-record clones")
    ap.add_argument("--halted-scale", type=int, default=1, metavar="K", help="with --real-record: multiply the clone's in-window halted runs K-fold")
    ap.add_argument("--cold-parse", action="store_true", help="with --real-record: skip seeding the parse-verdict cache (the landing parses every changed .py)")
    ap.add_argument("--script-read-bar", action="store_true", help="land a 372559-byte ask-run script and report the script_read leg and its whole span against the 200ms/1-spawn bar")
    ap.add_argument("--cold-engine", action="store_true", help="with --script-read-bar: measure in a fresh interpreter child (every function-local import paid)")
    ap.add_argument("--bar-worker", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--worker-params", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--halt-landing-files", type=int, default=None, metavar="N", help="halt landings of N changed files through the commit, cold, one per halt kind")
    ap.add_argument("--halt-worker", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.halt_worker:
        return _halt_worker(Path(args.worker_root), Path(args.worker_params), args.attribute)
    if args.halt_landing_files is not None:
        rows = run_halt_landing(Path(args.source_repo), args.halt_landing_files, args.attribute)
        print(json.dumps([asdict(r) for r in rows], indent=1) if args.json else render(rows))
        breaches = halt_landing_breaches(rows)
        for line in breaches:
            print(f"OVER-BAR: {line}", file=sys.stderr)
        return 1 if breaches else 0
    if args.bar_worker:
        return _bar_worker(Path(args.worker_root), Path(args.worker_params))
    if args.script_read_bar:
        from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone

        workdir = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="lrsr-") if args.dir is None else Path(args.dir)
        try:
            rows = run_script_read_bar(workdir, cold=args.cold_engine)
        finally:
            from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise

            rmtree_or_raise(workdir, label="land-run-script-read-bar")
        print(json.dumps([asdict(r) for r in rows], indent=1) if args.json else render(rows))
        breaches = bar_verdict(rows)
        for line in breaches:
            print(f"OVER-BAR: {line}", file=sys.stderr)
        return 1 if breaches else 0
    if args.worker:
        return _worker(args.worker, Path(args.worker_root), args.worker_base, Path(args.worker_sync), args.attribute)
    siblings = args.siblings if args.siblings is not None else (0 if args.live_siblings else DEFAULT_SIBLINGS)
    if args.real_record:
        rows = run_real_record(args.real_record, Path(args.source_repo), args.attribute, args.halted_scale, not args.cold_parse, args.live_siblings)
    else:
        if args.dir is None:
            from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone

            workdir = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="lrlb-")
        else:
            from coordinator_core.temp_layout import mkdtemp_in
            workdir = mkdtemp_in("lrlb-", args.dir)
        try:
            with fixture_settings_home(workdir):
                if args.live_siblings:
                    rows = run_live(workdir, args.live_siblings, siblings, args.tracked, args.chain, args.attribute)
                else:
                    rows = run(workdir, siblings, args.tracked, args.chain, args.attribute, args.claims)
        finally:
            from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise

            rmtree_or_raise(workdir, label="land-run-leg-budget")
    print(json.dumps([asdict(r) for r in rows], indent=1) if args.json else render(rows))
    if kill_gate(rows):
        print(f"KILL-GATE: {WHOLE_OP} over {BAR_MS:.0f}ms process time", file=sys.stderr)
        return 2
    if args.real_record:
        over = over_bar_legs(rows)
        for leg in over:
            print(f"OVER-BAR: {leg} over {PER_LEG_BAR_MS:.0f}ms process time", file=sys.stderr)
        return 1 if over else 0
    return 0 if all(r.process_time_ms < LEG_BAR_MS for r in rows if r.axis != WHOLE_OP and not r.attribution.get("excepted")) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
