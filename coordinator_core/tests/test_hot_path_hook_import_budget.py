"""Import-budget gate for the hottest hot-path hook/CLI interpreters.

Spec backlink: pln-spawn-storm-culprit-taxonomy-p-805aa9,
chunk D9 / AC11. Extended by chunk C12 of
`docs/plans/2026-08-22-the-import-path-costs-nothing.md`
(dispatch brief `state/dispatch-briefs/2026-08-22-the-import-path-costs-nothing/C12.md`)
to gate the `coordinator/bin/query-*.py` CLASS -- see "C12: gate the class,
not the named interpreters individually" below.

C12 reconciliation (do not re-derive, cite): C12's brief flagged that
`coordinator_core/benchmarks/import_budget.py` already exists, already
gates three of this file's named entrypoints (four at C12 authorship, six as
of C3 of `docs/plans/2026-08-25-the-post-commit-leg-stops-pushing-into-a-wall.md`,
four again as of C3 of `docs/plans/2026-08-25-the-staged-rollback-gate-dies-
without-blocking-a-commit.md` -- that chunk removed the `detect_staged_
rollback_fired` and `ops_detect_staged_rollback` rows along with the op and
CLI trampoline they measured, `hooks_auto_push` survives untouched -- see
this file's own `_TARGETS` tuple for the current count) via a
wall-clock-refusing,
`len(sys.modules)`-delta mechanism, and asked whoever executes C12 to either
(a) extend that mechanism to the newly-in-scope class or (b) reverse its
documented wall-clock refusal. THIS FILE ALREADY independently mirrors (a)'s
`module_count_ceiling` pattern -- it predates `import_budget.py`'s manifest
route and gates by the same deterministic module-set-cardinality logic, just
against hand-written `_Target` rows instead of `import-budget-manifest.json`
entries. C12's `writes:` scope covers this file and
`import-budget-manifest.json` but NOT `import_budget.py` itself, so (a) is
applied here as: extend THIS file's own already-existing mirror of that
pattern (`_Target` / `module_count_ceiling`) to the query-*.py class, via
`_discover_query_bin_scripts()` below, rather than editing the out-of-scope
sibling module. No reversal of the wall-clock refusal (b) is made; the
secondary CPU-time guard here stays the pre-existing catastrophic-only floor,
unchanged in kind.

C12: gate the class, not the named interpreters individually. `coordinator/
bin/query-*.py` (12 scripts at C12 authorship) was previously ungated on
process time entirely -- not one of the named `_Target` rows below (four at
C12 authorship, six as of C3 of
`docs/plans/2026-08-25-the-post-commit-leg-stops-pushing-into-a-wall.md`,
four again as of C3 of `docs/plans/2026-08-25-the-staged-rollback-gate-dies-
without-blocking-a-commit.md`),
not `test_pickup_assemble_import_perf`, not the amplification gate (spawn
count, not per-item cost). `_discover_query_bin_scripts()` globs the
directory rather than enumerating file names, so a future 13th `query-*.py`
script is swept in automatically; see that helper's own docstring for the
shared, class-wide ceiling sizing rationale (as opposed to the named hook
targets below, whose ceilings stay per-target/hand-tuned because their baselines
differ from each other by up to ~2.4x -- the query-bin class does not have
that spread).

Note on AC1 (`<50ms`, `coordinator_core.ops` import)/AC8 (`<80ms`,
`coordinator_core.hooks` unarmed import)/AC9 (`<50ms`, write-guard
discovery delta) statistic/load-regime pinning, named in C12's brief: those
three ACs belong to a different gate (measured against
`coordinator_core.ops`/`coordinator_core.hooks`/write-guard-discovery-delta
directly, not against this file's named `_Target` entrypoints (four at C12
authorship, six as of C3 of
`docs/plans/2026-08-25-the-post-commit-leg-stops-pushing-into-a-wall.md`,
four again as of C3 of `docs/plans/2026-08-25-the-staged-rollback-gate-dies-
without-blocking-a-commit.md`) or
the query-bin class), and are outside this file's `writes:` scope -- not
addressed by this edit. This file's own targets already carry their
pinned statistic (min-of-`_SAMPLE_COUNT` CPU-time samples) and load regime
(idle box at authorship) per-target, unchanged by this chunk except for the
newly-added query-bin class, which states the same pinning explicitly in
`_query_bin_targets()`'s docstring.

Targets one entrypoint per hook family, each a cold interpreter spawned by a
Coordinator-content-repo `coordinator/hooks/scripts/*.py` PLUMBING wrapper on every matching
tool call:

    1. `preuse-bash-dispatch.py`      -> coordinator_core.bash_guards.dispatch.evaluate_payload_json
    2. `preuse-write-dispatch.py`     -> coordinator_core.write_guards.engine.evaluate_payload_json
    3. `postuse-advisory-dispatch.py` -> coordinator_core.hooks.postuse_advisory_dispatch

Plus a fourth, in-tree module import (C3 of
`docs/plans/2026-08-25-the-post-commit-leg-stops-pushing-into-a-wall.md`,
dispatch brief `state/dispatch-briefs/2026-08-25-the-post-commit-leg-stops-
pushing-into-a-wall/C3.md`): `coordinator_core.hooks.auto_push`, the
post-commit hook's own payload module, gated as a plain `import` (not the
FULL trampoline form) since the post-commit leg's `sh` rung invokes this
module directly rather than through a separate CLI trampoline file.

HISTORICAL, REMOVED 2026-08-25 (C3 of `docs/plans/2026-08-25-the-staged-
rollback-gate-dies-without-blocking-a-commit.md`): this file used to also
target `coordinator/bin/detect-staged-rollback.py` (AC9's CLI-trampoline
form, `detect_staged_rollback_fired`) and a plain `import
coordinator_core.ops.detect_staged_rollback` (`ops_detect_staged_rollback`,
added by C3 of `docs/plans/2026-08-25-the-commit-gate-stops-importing-a
-subsystem.md`). Both rows are deleted along with the op module and its CLI
trampoline they measured -- agent-klabauter ends with no pre-commit hook on that
gate, so there is nothing left to target. See those plans' own history for
the shape this file used to gate; not restated here.

Why this gate targets COST PER INTERPRETER, not spawn count: the baseline audit
(`state/audits/2026-08-07-hot-path-spawn-baseline.md`) measured hook processes at
only ~7% of a Bash call's total process population (15 of ~214) -- hooks are not
where the spawn-count mass lives, and a gate here that chased spawn count would be
solving the wrong 7%. `docs/plans/2026-08-06-windows-hot-path-less-work-per-
interpreter.md` (status `implemented`) already concluded, and delivered against,
the actual lever for this cohort: each hot-path interpreter itself carries less
import weight. This gate is the regression guard for that lever staying paid for
-- it fails closed if a future change quietly re-inflates one target's import
graph, not if the number of interpreters changes.

Target 3's residual -- HISTORY, not current state (see
`state/bug-backlog/2026-08-21-postuse-advisory-dispatch-imports-765-mo-8aab68060095.yaml`
for the full record): importing `coordinator_core.hooks.postuse_advisory_dispatch`
first runs the `coordinator_core.hooks` package `__init__`, which carries a
lazy-registration channel (`COORDINATOR_CORE_LAZY_OPS` / `sys.
_coordinator_core_lazy_ops`, see its own module docstring) mirroring
`coordinator_core.ops`'s. At authorship, `postuse-advisory-dispatch.py` never
armed that channel, so this entrypoint paid the package's default-eager path
(all 15 `hooks.*` modules, 765 newly-imported modules total, 412.5ms process
time) -- and, being coordinator-content-repo-tree territory, was out of scope for this
(agent-klabauter-side) gate to fix directly.
<!-- Review: coordinator:code-reviewer ab67e1fde9751a8ff -- paragraph was stale,
contradicting the numbers a few hundred lines below it. -->
That gap is CLOSED: `postuse-advisory-dispatch.py` (coordinator-content-repo tree) now calls
`_arm_lazy_ops()` before importing its target, same as `preuse-bash-dispatch.py`
and `preuse-write-dispatch.py`. Re-measured 2026-08-31: 73 newly-imported
modules, 101.6ms process time / 2.00 procs per call (`batched_process_time_ms`,
K=20) -- under CLAUDE.md's 200ms per-process bar. The fix landed entirely on
the coordinator-content-repo side; nothing in agent-klabauter's own tree changed, which is why this
paragraph went stale here unnoticed -- the durable lesson for the next reader
of a cross-tree residual note is to re-check the OTHER tree before trusting
this file's account of it.

Shape: mirrors `coordinator_core.tests.test_pickup_assemble_import_perf`
verbatim -- read that file before touching this one. Per settled doctrine (do
not re-derive, cite):
  - `state/lessons/2026-08-03-wall-clock-assertions-in-a-parallel-test-bc800cb5a894.yaml`:
    prefer a deterministic assertion (imported-module set) over a timing proxy
    wherever the property admits one; where timing is unavoidable, measure CPU
    time, never wall-clock -- descheduling inflates elapsed time without
    inflating consumed CPU.
  - `state/lessons/2026-08-01-an-executors-measured-number-is-a-claim-about-its-
    machine-not-the-change.yaml`: a raw-ms budget is a claim about the
    measuring machine, not the code; any residual timing floor here is kept
    machine-relative (a wide multiple of THIS machine's own idle measurement),
    never an absolute imported number.

PRIMARY guard per target: a hard module-set-cardinality ceiling plus a named
heavy-module absence list, both from a single fresh-subprocess `sys.modules`
before/after diff -- deterministic, sampled once, no timing. Ceilings and
absence lists are NOT averaged across targets: each target gets its own, sized
to its own measured baseline (targets differ by ~2.4x in module count on this
machine, so a shared ceiling would either mask a regression on the small target
or permanently red the large one).

SECONDARY guard per target: a batch-amortised `batched_process_time_ms` (CPU
time, never wall-clock) catastrophic-regression floor -- coarse, not precise;
the module-set ceiling carries the precision now (see the cited "Primary
guard" reasoning in `test_pickup_assemble_import_perf`'s docstring, reused
here rather than re-derived). Batched rather than single-shot per invocation:
a fresh-subprocess `time.process_time()` read is ~15.6ms scheduler-tick
quantised on Windows (`coordinator_core.benchmarks.process_time` module
docstring, trap 2), close enough to this floor's tighter per-target
ceilings (as low as 150ms, a bare 9-10 ticks) that a single-shot read is
not a trustworthy figure.

Dead zone, explicitly (mirrors the model file's own dead-zone disclosure): the
module-count ceiling does NOT catch a same-module-set cost regression -- an
already-imported module doing MORE work at import time (a bigger module-scope
literal, slower C-extension init, a loop that grew) adds no new module to the
set and can push CPU time up substantially without tripping either guard here.
Neither guard is a stand-in for that case; only the CPU-time floor has any
chance of catching it, and only past a wide catastrophic threshold, not a tight
one -- see the "Secondary guard" test docstrings below.

The CPU floor is a catastrophic-blowup tripwire only, and is inert BY DESIGN on
sub-20ms rows: `write_guards_engine` (~15.6ms idle against a 150ms floor, ~9.6x)
and `hooks_auto_push` (15.6-31.3ms idle against 150ms, ~4.8-9.6x). The floor is
deliberately that wide there -- spawn noise and the ~15.6ms Windows tick are a
large fraction of so small a signal -- so it cannot fire before
`module_count_ceiling` and `heavy_modules_expected_absent` have; on those rows the
structural axes carry the guard alone. Do not read the floor as cover on a small
row, and do not tighten it to make it fire: a tight floor on a few-millisecond
baseline is tick-quantisation noise, not a signal. The rule is about baseline
size, not the file: a heavier row is not inert, and its floor is set tight
enough to trip on a real regression (`hooks_postuse_advisory_dispatch`: ~101.6ms
per call against a 600ms floor, ~1.45x per its own comment).

A SECOND dead zone this revision closes for module count specifically: a
module-count ceiling cannot see a path-only `sys.path` growth with zero new
modules -- exactly what a plain-path `.pth`-shaped fix (append a directory to
`sys.path` instead of importing anything) looks like on THIS gate's primary
axis. A future change trading imported modules for `sys.path` entries (e.g.
resolving a sibling repo's root onto `sys.path` instead of importing a local
shim of it) would tax every subsequent import on that interpreter -- longer
`sys.path` means more failed stat() probes before every hit -- while reading
as an IMPROVEMENT on the module-count axis alone. `sys_path_entry_ceiling`
below is the second, independent axis this closes: each target's own
`sys.path`-length growth (measured the same before/after-diff way as the
module set, in the same fresh subprocess, never averaged across targets --
see the per-target-not-shared rationale on `module_count_ceiling` above,
which applies identically here) is bounded on its own ceiling, orthogonal to
the module-count one.

TRAP for whoever next touches these numbers: the two ceilings can move in
OPPOSITE directions on the same change -- a plain-path `.pth`-shaped fix
trading N imported modules for a couple of new `sys.path` entries LOWERS
module_count_ceiling's measured value while RAISING sys_path_entry_ceiling's.
Re-baseline BOTH together against a fresh measurement on the changed code, or
this gate reds on a change that improves the very thing it sits beside.
WHAT DISCHARGES THAT OBLIGATION IS THE RATCHET BELOW, NOT A SUCCESSOR
REMEMBERING THIS PARAGRAPH -- ratchets read from source, not from a plan a
future editor is not necessarily holding.

RATCHET (AC10): every ceiling field on `_Target` is a hand-set source
constant, so LOWERING one (tightening the gate) is always free -- it is a
one-line diff with no companion change required anywhere else in this file.
RAISING one is never free in the sense that matters: it is a hand-edited
literal in a tracked file, so it can never happen silently -- it is always a
visible line in the diff a reviewer sees, never a value computed or read from
an external file this test could drift against without a diff to show for
it. The completeness pin below (`test_hot_path_hook_import_budget_axes_are_
complete`) is the third leg: `sys_path_entry_ceiling` has NO dataclass
default (unlike `heavy_modules_expected_absent` and `cpu_floor_ms`, both of
which are genuinely optional per-target), so a future target row that omits
it fails at construction, not at some later assertion a reviewer could miss;
the completeness test pins that property as a running, readable assertion
rather than leaving it as an inspection-only fact of the dataclass shape.

Numbers below (module counts, CPU-time samples) were measured on THIS machine
at authorship time via the probe helpers in this file, not copied from any
other document.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import pytest

from coordinator_core.benchmarks.process_time import batched_process_time_ms

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_REPO_ROOT = Path(__file__).resolve().parents[2]

# See module docstring's "Secondary guard" -- `k` passed to
# `batched_process_time_ms`, kept at 2 (not 1) purely as cheap redundancy
# against a one-off subprocess-spawn anomaly, matching
# test_pickup_assemble_import_perf's own _SAMPLE_COUNT rationale: each
# invocation spawns a fresh interpreter, so this stays low under the
# cadence tier.
_SAMPLE_COUNT = 2


@dataclass(frozen=True)
class _Target:
    name: str
    import_path: str
    # Modest margin above this machine's measured module count at authorship
    # time -- wide enough to absorb platform-specific stdlib substitutions
    # (POSIX vs Windows equivalents swapping names without changing net count
    # by much) without masking a genuine new subtree being pulled in. Each
    # target's margin is sized to ITS OWN baseline, not a shared percentage --
    # see module docstring, "NOT averaged across targets".
    module_count_ceiling: int
    # NEW AXIS (AC9/AC10) -- see module docstring's "second dead zone" and
    # "TRAP" paragraphs before touching this number. Modest margin above this
    # machine's measured `sys.path`-length growth at authorship time, same
    # per-target (not shared/averaged) sizing rationale as
    # `module_count_ceiling`. Deliberately NO DEFAULT (unlike the two fields
    # below): a target row that omits it fails at construction, which is the
    # completeness pin's first, structural leg -- see
    # `test_hot_path_hook_import_budget_axes_are_complete`. RATCHET: lowering
    # this value is always free; raising it is never silent -- it is a
    # hand-edited literal in this tracked file, always a visible diff line
    # (module docstring's RATCHET paragraph, AC10). When C8's plain-path
    # `.pth`-shaped fix lands (still gated on an external five-repo campaign
    # memo as of this writing, per the plan's C8 row -- may never land inside
    # this plan), re-measure BOTH this field and `module_count_ceiling`
    # together against the changed code and update both in the same diff --
    # they move in opposite directions on that change (module docstring
    # TRAP). This comment, not a plan a future editor may not be holding, is
    # what that obligation lives beside.
    sys_path_entry_ceiling: int
    # Absolute path to a CLI trampoline file to fire in its FULL form (see
    # module docstring's AC9 paragraph) instead of a plain `import
    # import_path`. When set, the probe `exec_module`s this file and calls
    # its own `_import_main()` to capture the deferred real import a bare
    # file-level `import` of the trampoline would miss. `None` (the default)
    # for the three targets that ARE already the real payload module, not a
    # CLI trampoline over it.
    cli_script_path: str | None = None
    # Whether firing a `cli_script_path` target should call the trampoline's
    # own `_import_main()` after `exec_module` (AC9's deferred-import shape --
    # the now-deleted `detect_staged_rollback_fired` row needed this, see
    # module docstring's HISTORICAL note) or stop at `exec_module` alone. The
    # `coordinator/bin/query-*.py` family (C12)
    # has no `_import_main()` split: every one of them does its real work via
    # module-level `import` statements already executed by `exec_module`
    # itself (confirmed by grep -- none of the 12 define `_import_main`), so
    # calling a nonexistent method there would be an AttributeError, not a
    # measurement. Ignored (must stay True, the default) for a target with no
    # `cli_script_path`.
    cli_call_import_main: bool = True
    # Named heavy modules confirmed ABSENT today for THIS target specifically.
    # Deliberately per-target, not a shared list: `yaml` is present in the
    # bash-dispatch and write-guards import graphs but absent from the
    # postuse-advisory-dispatch one, so a shared absence list would either
    # miss a real regression on the third target or false-fail on the first
    # two.
    heavy_modules_expected_absent: tuple = ()
    # Widened CATASTROPHIC-blowup-only CPU-time bound in ms (see module
    # docstring's "Secondary guard"), sized as a wide multiple of this
    # machine's own idle min-of-N measurement -- machine-relative per the
    # cited 2026-08-01 lesson, not an absolute figure carried over from
    # another host.
    cpu_floor_ms: float = 0.0


#: Declaration for the register-aging sweep (C5,
#: `docs/plans/2026-08-26-every-register-either-derives-or-fails-on-its-dead-rows.md`):
#: every row of `_TARGETS` names a whole importable module (`_Target.import_path`), never a
#: symbol living inside a parent module.
_TARGETS__SUBJECT_CLASS = "module"

_TARGETS: Sequence[_Target] = (
    _Target(
        name="bash_guards_dispatch",
        import_path="coordinator_core.bash_guards.dispatch",
        # P070-C3 re-baseline (2026-09-24, Linux-6.18.44-fc-v37-x86_64-with-
        # glibc2.39, CPython 3.11.15): measured 140 modules after deferring
        # dispatch.py's ~34 out-of-line guard-check imports (plus
        # `write_claim_record.record_write_claims`) from module top into
        # `_build_guard_chain`/`_any_declared_matchers`/
        # `_record_bash_write_claims`, the sole functions that reference them
        # -- lever (a), docs/plans/2026-09-11-every-bash-call-pays-23k-lines-
        # of-guard.md § "The permitted lever set at C3". Was 149 at
        # authorship, drifted to 174 then 208 (C1's HEAD re-check) before
        # this shed; the ceiling itself is unchanged and unraised.
        module_count_ceiling=165,
        # Measured 0 `sys.path` growth on this machine at authorship (this
        # target never touches `sys.path` itself). Small fixed margin, not a
        # percentage of zero.
        sys_path_entry_ceiling=2,
        heavy_modules_expected_absent=("pydantic", "asyncio"),
        # Idle min-of-2 CPU time measured 62.5ms on this machine. `yaml` and
        # `psutil` are the two heaviest confirmed-present modules in this
        # target's own set (see the dump this test's authorship used to build
        # the absence lists) -- 300ms leaves ~4.8x headroom over that idle
        # measurement without ever having been run under sustained parallel
        # contention (unlike test_pickup_assemble_import_perf's own floor,
        # which WAS re-measured under `-n 8` load); the wider multiple here
        # is deliberately compensating for that gap in evidence, not a
        # tighter, unverified guess.
        cpu_floor_ms=300.0,
    ),
    _Target(
        name="write_guards_engine",
        import_path="coordinator_core.write_guards.engine",
        # Measured 61 modules on this machine/Python version at authorship.
        # Smaller absolute baseline needs relatively more margin than a
        # percentage would give it (a handful of platform-substituted stdlib
        # modules is a bigger fraction of 61 than of 149) -- ~15% / 9-module
        # margin.
        module_count_ceiling=70,
        # Measured 0 `sys.path` growth on this machine at authorship.
        sys_path_entry_ceiling=2,
        heavy_modules_expected_absent=("pydantic", "asyncio"),
        # Idle min-of-2 CPU time measured 15.6ms on this machine -- the
        # smallest of the three targets, so subprocess-spawn noise is a
        # larger fraction of the signal; the floor uses a proportionally
        # wider multiple (~9.6x idle) for the same reason the module-count
        # margin above is wider than a flat percentage.
        cpu_floor_ms=150.0,
    ),
    _Target(
        name="hooks_postuse_advisory_dispatch",
        import_path="coordinator_core.hooks.postuse_advisory_dispatch",
        # RE-BASELINED 2026-08-31, DOWNWARD, because the cut landed. The
        # 2026-08-21 baseline pinned 765 measured modules / 412.5ms process
        # time behind an 890 ceiling, and said so explicitly -- "a REGRESSION
        # GUARD pinned to that reality, not an endorsement of the cost" --
        # routing the fix to its own backlog item
        # (state/bug-backlog/2026-08-21-postuse-advisory-dispatch-imports-765-mo-8aab68060095.yaml).
        # That item is now discharged: 73 newly-imported modules (cold
        # subprocess `sys.modules` before/after diff, 73/73/73 over three
        # runs) and 101.6ms process time / 2.00 procs per call
        # (`batched_process_time_ms`, K=20, DR-344's instrument) -- UNDER
        # CLAUDE.md's 200ms per-process bar, down from more than 2x over it.
        #
        # Lesson (guard_was_the_real_finding) lives in the backlog entry cited
        # above. 85 = 73 * ~1.16, the same ~16% margin this target used at
        # authorship (99 measured -> 115) and at the 2026-08-21 re-baseline.
        module_count_ceiling=85,
        # Measured 0 `sys.path` growth on this machine at re-baseline time
        # (unchanged from authorship).
        sys_path_entry_ceiling=2,
        # RESTORED to the absence tuple 2026-08-31. The 2026-08-21 re-baseline
        # removed `asyncio` and `yaml` because they were then confirmed
        # PRESENT, citing this file's own rule -- "do not list a heavy module
        # in an absence tuple before the cut that removes it lands". The cut
        # has landed and both are now confirmed ABSENT from the measured import
        # set, so the same rule puts them back: that is what makes their return
        # a failure rather than a fact nobody notices.
        heavy_modules_expected_absent=("pydantic", "asyncio", "yaml"),
        # RE-BASELINED: min-of-8 direct-probe samples at re-baseline time
        # ranged 328.1-375.0ms; the batched K=20 process-time figure above
        # (412.5ms) is the more reliable per-invocation estimate (job-object
        # amortised, beats scheduler-tick quantisation -- see
        # `batched_process_time_ms`'s own module docstring).
        #
        # TIGHTENED BY THE EM, same session, from a proposed 2000.0. A 4.8x
        # multiplier over measured was defended as matching another target's
        # convention, but a multiplier is not a convention -- the number it
        # produces is what the guard actually enforces. 2000ms is 10x
        # CLAUDE.md's 200ms-per-process ceiling and 4.8x this target's own
        # cost, which is not a regression bound: this hook could triple in
        # weight and still pass. The other three targets in this file sit at
        # 150/220/300ms. 600ms is ~1.45x the K=20 figure and ~1.6x the
        # highest direct sample -- clear of load noise on a 50-70-session
        # box, tight enough that a real regression trips it.
        #
        # It is still an ugly number and it is meant to look like one. The
        # gap between this ceiling and the other three is the finding.
        cpu_floor_ms=600.0,
    ),
    _Target(
        name="hooks_auto_push",
        import_path="coordinator_core.hooks.auto_push",
        # C3 of `docs/plans/2026-08-25-the-post-commit-leg-stops-pushing-into-a-wall.md`
        # (dispatch brief `state/dispatch-briefs/2026-08-25-the-post-commit-leg-stops-
        # pushing-into-a-wall/C3.md`). The post-commit leg's own payload module -- the
        # second-highest-frequency hook in the repo (module docstring's "why a _Target
        # row" section, plan Problem statement), previously absent from this file
        # entirely. Fired as a plain `import` (not the FULL CLI-trampoline form,
        # matching `bash_guards_dispatch`'s and `write_guards_engine`'s shape):
        # the post-commit `sh` rung imports
        # this module directly, with no separate trampoline file to exec.
        # Measured 64 modules on this machine/Python version post-C1 (fresh-subprocess
        # sys.modules before/after diff, idle box). Smaller absolute baseline needs
        # relatively more margin than a flat percentage would give it (module
        # docstring, same rationale as `write_guards_engine`'s comment) -- ~15% /
        # 10-module margin, matching `write_guards_engine`'s own ~15% convention.
        module_count_ceiling=74,
        # Measured 0 `sys.path` growth on this machine at this baseline (a bare module
        # import, no trampoline `sys.path.insert`). Small fixed margin, not a
        # percentage of zero, matching `bash_guards_dispatch`'s convention.
        sys_path_entry_ceiling=2,
        # `pydantic` and `asyncio` confirmed absent from this target's measured import
        # set, matching the convention of every other plain-`import` target in this
        # file (`bash_guards_dispatch`, `write_guards_engine`).
        heavy_modules_expected_absent=("pydantic", "asyncio"),
        # Idle min-of-3 CPU time measured 15.6-31.3ms on this machine (Windows
        # scheduler-tick quantisation dominates a sample this light, the same quantum
        # `write_guards_engine`'s own comment names). ~9.6x headroom over the min
        # sample, matching `write_guards_engine`'s multiplier for the same reason: the
        # smallest baselines in this file need the widest proportional floor since
        # spawn noise is a larger fraction of the signal. This is a structural bound
        # from this target's OWN measurement, not a threshold derived from C2's
        # separately-measured timer figures (module docstring's "Why a _Target row,
        # not a new probe" section of the C3 plan makes this distinction explicit).
        cpu_floor_ms=150.0,
    ),
)

def _discover_query_bin_scripts() -> Sequence[Path]:
    """The `coordinator/bin/query-*.py` CLASS this chunk (C12) gates.

    Glob, not an enumerated list: the whole point (per this file's dispatch
    brief, `state/dispatch-briefs/2026-08-22-the-import-path-costs-nothing/
    C12.md`) is that a future porter adding `query-whatever-new.py` to this
    family is caught by construction, not by remembering to hand-add a row
    here -- the north-star "make the correct path cheaper than the wrong
    one" this repo's CLAUDE.md names. Sorted for deterministic parametrize
    IDs across platforms/filesystems.
    """
    bin_dir = _REPO_ROOT / "coordinator" / "bin"
    return tuple(sorted(bin_dir.glob("query-*.py")))


def _query_bin_targets() -> Sequence[_Target]:
    """Build one `_Target` per discovered `query-*.py` script (AC9 shape:
    `cli_script_path` set, `cli_call_import_main=False` since none of these
    12 scripts defer real work behind an `_import_main()` split -- every one
    does its work via module-level imports that `exec_module` alone already
    exercises, per `cli_call_import_main`'s own field doc).

    Ceilings are a SHARED, class-wide budget, not twelve individually-tuned
    ones: measured on this machine at authorship (min-of-2 fresh-subprocess
    samples per script, idle box) the class clusters tightly --
    module-count 25-34, `sys.path` growth 1-3, CPU time 0.0-62.5ms -- because
    every member shares the same `coordinator/bin/lib/records_query.py` (or
    sibling lib) transport shape. `module_count_ceiling=45` (~32% above the
    34-module observed max), `sys_path_entry_ceiling=5` (2 above the 3
    observed max), `cpu_floor_ms=250.0` (~4x the 62.5ms observed max,
    matching this file's own convention of a wide catastrophic-only
    multiplier over idle-box measurement, see `bash_guards_dispatch`'s
    comment) are sized so ONE new heavy
    script joining the family with a materially different (bigger) import
    graph still trips the gate, while ordinary cross-script variance within
    the family does not. Per-target (not shared) sizing, elsewhere in this
    file, exists because those four targets differ from each other by up to
    ~2.4x in baseline size (module docstring); this family does not have
    that spread, so one shared ceiling is the correctly-scoped choice here,
    not a shortcut.

    Statistic and load regime (chunk C12's "pin the statistic" instruction):
    min-of-`_SAMPLE_COUNT` (2) CPU-time samples, same as every other target
    in this file (`test_hot_path_hook_import_floor`); measured on an idle
    box at authorship, same regime the other three named targets' comments
    record -- none of the four pre-existing targets in this file were
    re-measured under the ~50-peer load norm either, so this class does not
    newly diverge from that file-wide convention.
    """
    return tuple(
        _Target(
            name=f"query_bin_{script.stem.replace('-', '_')}",
            import_path=f"coordinator/bin/{script.name}",
            module_count_ceiling=45,
            sys_path_entry_ceiling=5,
            cli_script_path=str(script),
            cli_call_import_main=False,
            cpu_floor_ms=250.0,
        )
        for script in _discover_query_bin_scripts()
    )


_TARGETS = tuple(_TARGETS) + _query_bin_targets()
_TARGETS_BY_NAME = {t.name: t for t in _TARGETS}


def _probe_env() -> dict:
    """Env for every probe subprocess spawned by this file.

    Sets `COORDINATOR_ENGINE_ROOT` to this checkout explicitly: any
    `cli_script_path`-form target's FULL-form fire (`_fire_lines`,
    `cli_script_path` branch -- the `query-*.py` family today; the
    now-deleted `detect_staged_rollback_fired` row originally motivated this,
    see module docstring's HISTORICAL note) calls
    `require_dispatch_engine_on_path()`, whose registry/pointer-file rungs
    read `HOME`/`USERPROFILE` -- both of which this suite's own
    `coordinator_core/conftest.py::_quarantine_real_home` autouse fixture
    points at a throwaway per-test directory, which a probe subprocess
    spawned FROM a test inherits by default (no explicit `env=` previously
    meant `subprocess.run` copied the quarantined environment verbatim).
    This repo IS every such trampoline's own dispatch engine, so naming it
    explicitly, rung 1 of that resolution ladder (env var, outranking the
    pointer-file rungs the quarantine breaks), is correct regardless of HOME
    quarantine, CI, or any other environment this file runs under -- not a
    test-only workaround.
    """
    from coordinator_core.testing import hub_witness

    env = dict(os.environ)
    env["COORDINATOR_ENGINE_ROOT"] = str(_REPO_ROOT)
    # trap: conftest's hub witness loads itself and multiprocessing into every child; no real hook carries it.
    for name in (hub_witness.FILE_ENV, hub_witness.HUB_ENV):
        env.pop(name, None)
    return env


def _fire_lines(target: _Target) -> list:
    """The probe-body lines that actually exercise `target`: either the FULL
    form of a CLI trampoline (`cli_script_path` set -- `exec_module` the file
    and call its own `_import_main()`, per module docstring's AC9 paragraph)
    or a plain `import target.import_path` for a target that already IS the
    real payload module."""
    if target.cli_script_path is not None:
        lines = [
            "import importlib.util as _ilu",
            f"_spec = _ilu.spec_from_file_location('_hot_path_probe_target', {target.cli_script_path!r})",
            "_mod = _ilu.module_from_spec(_spec)",
            "_spec.loader.exec_module(_mod)",
        ]
        if target.cli_call_import_main:
            lines.append("_mod._import_main()")
        return lines
    return [f"import {target.import_path}"]


def _imported_module_names(
    target: _Target,
    extra_imports: Sequence[str] = (),
    extra_sys_path: str | None = None,
) -> tuple:
    """Return `(new_module_names, sys_path_growth)` for firing `target`.

    Runs in a fresh subprocess (no pollution from the test runner's own prior
    imports) and diffs `sys.modules` AND `len(sys.path)` before/after,
    returning the new module names and the `sys.path` growth as JSON on
    stdout -- one subprocess spawn covers both axes (module-set primary
    guard and the `sys_path_entry_ceiling` NEW AXIS, module docstring).
    `extra_imports` (each run BEFORE the fire step, after the "before"
    snapshot) and `extra_sys_path` exist solely for the planted-fixture
    demonstration test below -- production callers never pass them.
    """
    lines = ["import sys, json"]
    if extra_sys_path:
        lines.append(f"sys.path.insert(0, {extra_sys_path!r})")
    lines.append("before_mods = set(sys.modules)")
    lines.append("before_path_len = len(sys.path)")
    for extra in extra_imports:
        lines.append(f"import {extra}")
    lines.extend(_fire_lines(target))
    lines.append("after_mods = set(sys.modules)")
    lines.append("after_path_len = len(sys.path)")
    lines.append(
        "print(json.dumps({'modules': sorted(after_mods - before_mods), "
        "'sys_path_growth': after_path_len - before_path_len}))"
    )
    probe = "\n".join(lines) + "\n"
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        cwd=_REPO_ROOT,
        env=_probe_env(),
    )
    import json as _json

    payload = _json.loads(proc.stdout)
    return payload["modules"], payload["sys_path_growth"]


def _verify_every_invocation_succeeds(target: _Target, k: int) -> None:
    """Fires `target`'s probe body `k` times, each via a plain `check=True`
    `subprocess.run`, so ANY of the `k` invocations exiting non-zero raises
    `CalledProcessError` immediately.

    `batched_process_time_ms` (used by `_measure_import_cost_ms` below for
    the actual timing) reports only the LAST of its `k` invocations' exit
    codes (its own docstring is explicit that per-invocation health is the
    caller's job, not the primitive's) -- amortising K invocations through
    one job-object/getrusage read is what recovers sub-tick resolution on
    Windows, and that same amortisation is what makes an individual
    invocation's exit code unobservable from inside it. This restores the
    pre-batching guarantee (the old per-sample `subprocess.run(...,
    check=True)` loop this floor used before it adopted the shared
    primitive) as a separate, dedicated pass: correctness is checked here,
    timing is measured by the batched primitive, and neither call's result
    stands in for the other.
    """
    probe = "\n".join(_fire_lines(target)) + "\n"
    for _ in range(k):
        subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            cwd=_REPO_ROOT,
            env=_probe_env(),
        )


def _measure_import_cost_ms(target: _Target, k: int = _SAMPLE_COUNT) -> dict:
    """Batch-amortised CPU-time cost of firing `target` in a fresh
    subprocess, via the shared `batched_process_time_ms` primitive.

    CPU time, NOT wall-clock -- see module docstring's "Secondary guard"
    and the cited 2026-08-03 lesson for why: descheduling under a parallel
    test tier inflates wall-clock without inflating consumed CPU, so
    process time is the only one of the two that still measures the import
    rather than the machine's momentary load. Batched (never a single-shot
    self-reported `time.process_time()`) because that reads quantised in
    ~15.6ms steps on Windows (`coordinator_core.benchmarks.process_time`
    module docstring, trap 2) -- `batched_process_time_ms` amortises K
    invocations through one job object/getrusage read and divides by K,
    recovering sub-tick resolution honestly.

    Does NOT itself verify every invocation's exit status -- see
    `_verify_every_invocation_succeeds`, which callers of this function run
    first for that purpose.
    """
    probe = "\n".join(_fire_lines(target)) + "\n"
    return batched_process_time_ms(
        [sys.executable, "-c", probe],
        k=k,
        env=_probe_env(),
        cwd=str(_REPO_ROOT),
    )


def _assert_module_ceiling(target: _Target, imported: Sequence[str]) -> None:
    """The two module-set assertions, factored out so the planted-fixture
    demonstration test (below) can drive them with a deliberately inflated
    module list without duplicating the assertion logic it is proving."""
    imported_set = set(imported)

    for heavy in target.heavy_modules_expected_absent:
        present = any(mod == heavy or mod.startswith(heavy + ".") for mod in imported_set)
        assert not present, (
            f"{target.import_path} now transitively imports {heavy!r} (or a "
            f"submodule of it), which {target.name}'s named-absence list says "
            f"must stay clear of this target's import graph."
        )

    count = len(imported)
    assert count <= target.module_count_ceiling, (
        f"{target.import_path} pulled in {count} modules, exceeding "
        f"{target.name}'s ceiling of {target.module_count_ceiling} -- likely a "
        f"new heavy subtree dragged in transitively. Newly-imported modules: "
        f"{sorted(imported_set)}"
    )


def _assert_sys_path_ceiling(target: _Target, sys_path_growth: int) -> None:
    """NEW AXIS (AC9/AC10) assertion: `target`'s `sys.path` growth stays
    bounded, independently of the module-set ceiling above -- see module
    docstring's "second dead zone" paragraph for why this is a SEPARATE
    assertion, not folded into `_assert_module_ceiling`."""
    assert sys_path_growth <= target.sys_path_entry_ceiling, (
        f"{target.import_path} grew sys.path by {sys_path_growth} entries, "
        f"exceeding {target.name}'s sys_path_entry_ceiling of "
        f"{target.sys_path_entry_ceiling} -- likely a new path-only "
        f"`.pth`-shaped insert this gate's module-count axis cannot see on "
        f"its own (module docstring's second dead zone)."
    )


@pytest.mark.parametrize("target", _TARGETS, ids=lambda t: t.name)
def test_hot_path_hook_import_modules(target: _Target) -> None:
    """PRIMARY guard: each target's imported module SET stays bounded and
    heavy-module-clear, deterministically. See module docstring."""
    imported, _sys_path_growth = _imported_module_names(target)
    _assert_module_ceiling(target, imported)


@pytest.mark.parametrize("target", _TARGETS, ids=lambda t: t.name)
def test_hot_path_hook_import_sys_path_growth(target: _Target) -> None:
    """NEW AXIS (AC9/AC10) guard: each target's `sys.path` growth stays
    bounded, deterministically -- see module docstring's "second dead zone"
    and "TRAP" paragraphs."""
    _imported, sys_path_growth = _imported_module_names(target)
    _assert_sys_path_ceiling(target, sys_path_growth)


@pytest.mark.parametrize("target", _TARGETS, ids=lambda t: t.name)
def test_hot_path_hook_import_floor(target: _Target) -> None:
    """SECONDARY, catastrophic-regression-only guard: firing target.import_path
    (or, for a CLI-trampoline target, its FULL form) completes within a
    widened CPU-time sanity bound. NOT the precise guard -- see
    `test_hot_path_hook_import_modules` and the module docstring's dead-zone
    disclosure for what this floor does NOT catch.

    Verifies every one of the batched primitive's `_SAMPLE_COUNT`
    invocations exits zero via `_verify_every_invocation_succeeds` BEFORE
    measuring -- `batched_process_time_ms`'s own `rc` reflects only its
    LAST invocation (see that function's docstring), so a bare
    `result["rc"] == 0` check alone would miss a non-last invocation
    failing.
    """
    _verify_every_invocation_succeeds(target, _SAMPLE_COUNT)
    result = _measure_import_cost_ms(target)
    assert result["rc"] == 0, (
        f"{target.import_path} probe invocation exited non-zero (rc="
        f"{result['rc']}) while measuring the import-cost floor"
    )
    measured_ms = result["process_time_ms"]
    assert measured_ms <= target.cpu_floor_ms, (
        f"{target.import_path} import cost regressed: {measured_ms:.1f}ms "
        f"(batch-amortised over k={result['k']}), exceeding {target.name}'s "
        f"widened catastrophic-regression bound of {target.cpu_floor_ms}ms."
    )


def test_hot_path_hook_import_budget_axes_are_complete() -> None:
    """AC10 completeness pin: every target in the table carries BOTH ceiling
    axes (module count AND sys.path entries) as non-negative integers.
    `sys_path_entry_ceiling` has no dataclass default (see the field's own
    doc comment on `_Target`), so a future target row that omits it already
    fails at construction time -- this test pins that property as a running,
    readable assertion rather than leaving it as an inspection-only fact of
    the dataclass shape (module docstring's RATCHET paragraph, AC10)."""
    assert len(_TARGETS) >= 5, (
        f"expected at least the 3 original hook targets plus "
        f"`hooks_auto_push` plus at least one discovered `query-*.py` "
        f"target; found {len(_TARGETS)}."
    )
    for target in _TARGETS:
        assert isinstance(target.module_count_ceiling, int) and target.module_count_ceiling > 0, (
            f"{target.name}: module_count_ceiling must be a positive int"
        )
        assert isinstance(target.sys_path_entry_ceiling, int) and target.sys_path_entry_ceiling >= 0, (
            f"{target.name}: sys_path_entry_ceiling must be a non-negative int"
        )


def test_hot_path_hook_import_budget_gate_catches_a_planted_regression() -> None:
    """AC11 fixture demonstration: prove the module-count ceiling actually
    trips on a real regression, rather than trusting an assertion nobody has
    watched fail.

    Plants a scratch heavy import (`xml.etree.ElementTree`, `sqlite3`,
    `unittest`, `xml.dom.minidom` -- none of them present in ANY of the three
    targets' measured import sets, confirmed by inspection at authorship time)
    ahead of `write_guards_engine`'s own import, in the SAME fresh-subprocess
    probe the real gate uses (not a mock) -- simulating what a future
    regression transitively dragging in an unrelated heavy stdlib subtree
    would look like on `sys.modules`. `write_guards_engine` is chosen because
    it carries the smallest module-count baseline of the three, so this
    handful of extra imports reliably clears its ceiling margin without
    needing an oversized planted payload.

    Asserts the SAME `_assert_module_ceiling` helper the real gate calls
    raises AssertionError against the inflated count -- this is deliberately
    NOT a separate, weaker check: it is the production assertion logic,
    exercised against a known-bad input.

    Covers every row in `_TARGETS`, including `hooks_auto_push` and the
    query-bin family, without a dedicated per-target demonstration:
    `_assert_module_ceiling` is the exact function
    `test_hot_path_hook_import_modules` calls for every entry in `_TARGETS`,
    so proving it trips here proves it trips for any row -- a target-specific
    demonstration would exercise the same shared logic a second time, not
    different logic.
    """
    target = _TARGETS_BY_NAME["write_guards_engine"]
    imported, _sys_path_growth = _imported_module_names(
        target,
        extra_imports=("xml.etree.ElementTree", "sqlite3", "unittest", "xml.dom.minidom"),
    )
    assert len(imported) > target.module_count_ceiling, (
        "planted-fixture setup failure: the scratch heavy imports did not push "
        f"{target.name}'s module count ({len(imported)}) past its ceiling "
        f"({target.module_count_ceiling}) -- the demonstration below would "
        f"pass vacuously. Widen the planted import list."
    )
    with pytest.raises(AssertionError):
        _assert_module_ceiling(target, imported)


def test_import_floor_uses_batched_process_time_primitive() -> None:
    """Regression guard, same defect class as
    `test_cater_subagent_start_budget.py`'s own AC6 guard (state/bug-
    backlog/2026-08-21-process-time-on-windows-is-15-625ms-gran-
    c3711465cae3.yaml): the SECONDARY floor's probe used to self-report a
    single `time.process_time()` sample from inside the fired subprocess,
    quantised in ~15.6ms steps on Windows -- `batched_process_time_ms`
    (module docstring, `coordinator_core.benchmarks.process_time`)
    amortises K invocations through one job-object/getrusage read instead.
    Sourced from THIS file's own text rather than re-running the floor
    tests, since the failure mode this guards is "the measurement
    mechanism regressed to single-shot", not "the ceiling was breached"
    (already covered by `test_hot_path_hook_import_floor` above).
    """
    # Sliced ahead of THIS guard's own def so its assertion literals (which
    # necessarily name the very pattern being forbidden) cannot self-match.
    source = Path(__file__).read_text(encoding="utf-8")
    guarded_source, _, _ = source.partition(
        "def test_import_floor_uses_batched_process_time_primitive"
    )
    assert "t0 = time.process_time()" not in guarded_source, (
        "a raw single-shot time.process_time() probe reappeared in this "
        "file -- the import-cost floor must measure via the batch-"
        "amortised batched_process_time_ms primitive instead (Windows "
        "~15.6ms scheduler-tick quantisation)."
    )
    assert "batched_process_time_ms(" in guarded_source, (
        "expected the import-cost floor to measure via batched_process_time_ms"
    )


def test_verify_every_invocation_succeeds_catches_a_failing_probe() -> None:
    """Regression guard for the specific gap `batched_process_time_ms`'s own
    docstring names: its `rc` field reflects only the LAST of its `k`
    invocations, so a bare `result["rc"] == 0` check after it can pass
    even when an earlier invocation failed. `_verify_every_invocation_succeeds`
    is the dedicated pass that closes that gap -- this proves it actually
    raises on a failing probe, rather than trusting an assertion nobody has
    watched fail (same demonstration discipline as
    `test_hot_path_hook_import_budget_gate_catches_a_planted_regression`
    above).

    Uses a scratch `_Target` whose `import_path` names a module that does
    not exist, so every one of its `k` fired invocations raises `ImportError`
    inside the subprocess and exits non-zero -- deterministic across the
    whole loop, not a flaky probe.
    """
    bogus_target = _Target(
        name="scratch_nonexistent_module_probe",
        import_path="coordinator_core._this_module_does_not_exist_bogus",
        module_count_ceiling=1,
        sys_path_entry_ceiling=1,
    )
    with pytest.raises(subprocess.CalledProcessError):
        _verify_every_invocation_succeeds(bogus_target, k=2)
