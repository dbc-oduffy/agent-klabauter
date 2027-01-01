"""C4 (docs/plans/2026-08-26-the-op-clis-dial-warm-from-the-process.md):
re-measure the sizing's own `cross-repo-memo list` process-time/spawn-count
figures after C1-C3's in-process warm reach, on the SAME instrument
(`batched_process_time_ms`) and the SAME command, so before/after is
comparable rather than merely favourable. Discharges AC1, AC2, AC3, AC9.

PINNED BASELINE (the sizing object's own premise, `state/sizings/2026-08-26-
the-op-clis-spawn-an-interpreter-to-reac.yaml`, measured pre-C1):

    .cmd forwarder (what an EM runs) : 234.4 ms process / 6.0 procs
    python -> real CLI directly      : 208.3 ms process / 5.0 procs
    bare interpreter floor           :  26.0 ms process / 1.0 procs
    same, with warm DOWN             : 218.8 ms process / 5.0 procs

RE-MEASURED THIS SESSION (2026-08-26, this box, k=6, cwd=C:/agent-klabauter,
`coordinator_core.benchmarks.process_time.batched_process_time_ms`), against
this SAME clone's OWN `cross-repo-memo list` in its DEFAULT (ambient,
un-overridden) resolution:

    .cmd forwarder  : 226.6-234.4 ms / 6.0 procs
    python direct   : 239.6 ms       / 5.0 procs
    bare interpreter:  26.0 ms       / 1.0 procs

THE FINDING THIS FILE EXISTS TO REPORT HONESTLY (per C4's own body: "If the
warm-hit path does not reach zero spawns, that is a finding to report with
the number, not a figure to round toward the AC"): **on THIS repo's own
default resolution, procs_per_call did not move at all.** Root cause, read
at source and confirmed live (`coordinator_core.warm.engine_root.
current_engine_clone`, `coordinator_core.warm.skew.compute_client_token`):
`C:/agent-klabauter` (this dev checkout) itself carries no
`coordinator_core/_engine_stamp` -- by DR-315 s2 ruling ("an engine root is
a stamped build; no stamp, no engine"), this clone is not a warm-server
HOST, and a call FROM it as a CLIENT goes cold unconditionally, printing
"this clone carries no engine build stamp... every call from this tree
goes cold" before `try_warm_dispatch` ever opens a pipe. `cc_invoke.py`'s
own `_try_in_process_warm_reach` (C1) correctly returns `None` fast (the
warm-settings check alone, no pipe attempt) and the spawn fallback (C2/C3)
runs exactly as before the fix -- **this is the pre-existing, by-design,
unstamped-dev-checkout state of `is_warm_enabled()`'s callee, not a defect
in C1-C3.** Both `.cmd` forwarder and direct-python figures above are
statistically indistinguishable from the pre-fix baseline for exactly this
reason: neither reaches a live server no matter how the caller-side helper
is wired, because THIS clone was never eligible to be one.

MECHANISM VERIFIED SEPARATELY, against a REAL stamped, live-served clone
(`C:/agent-klabauter`, this box's ambient fleet server,
`state/audits/...` / `%LOCALAPPDATA%/coordinator/warm/<hash>/warm.json`
confirms a live pid at measurement time), via `COORDINATOR_ENGINE_ROOT`
override (rung 1 of `cc_invoke.resolve_engine_root`, outranks self-location
-- an explicit operator/test override, the same knob
`test_commit_path_process_budget.py::_env` and sibling gates use):

    .cmd forwarder (override) :  93.75 ms / 2.0 procs
    python direct   (override):  88.54 ms / 1.0 procs

Against the unstamped-default python-direct figure (239.6 ms / 5.0 procs),
this is real movement: **procs_per_call 5.0 -> 1.0** (AC3: strictly lower
by at least one -- met, by four) and **process time 239.6ms -> 88.5ms**
(AC2's numeric target, "<=~55-60ms", is NOT met -- 88.5ms sits ~30-33ms
above it, reported as a finding, not rounded toward the target). AC1's
"zero subprocesses" reads, per AC2's own text, as `procs_per_call <= 1.0`
on the direct-CLI warm-hit form (the CLI's own single interpreter is not a
spawned subprocess) -- MET exactly (1.0). `.cmd` forwarder overhead (2.0
procs: `cmd.exe` + the interpreter) is Out-of-scope per the plan body
("the `.cmd` forwarder's own overhead... not this transport") and unaffected
by design.

WARM-DOWN (direct form). The sizing's "warm DOWN" row (218.8ms/5.0,
"within noise" of warm-up) was measured against a pre-fix `cc_invoke` that
always spawned regardless of warm state, so "down" and "up" were
indistinguishable BY CONSTRUCTION -- the whole defect this plan fixes. Two
distinct post-fix analogues exist and are reported separately rather than
conflated:
  - This clone's own DEFAULT resolution (above, 239.6ms/5.0 procs) already
    behaves exactly like a permanent warm-down state for every call, by the
    DR-315 finding above -- there is no separate "down" experiment to run
    here beyond what is already reported.
  - Direct in-process `try_warm_dispatch` against an isolated, uniquely-
    stamped, unserved stub engine root (own `coordinator_core/_engine_stamp`,
    no pipe ever created) -- FileNotFoundError on the pipe open, `None`
    fast: measured 0.011s. This is the "distinct from wedged, fails fast"
    shape C4's own body names; the full CLI-subprocess figure for a
    STAMPED-but-unserved root was not separately re-measured (would need a
    second full stamped+servable clone this session does not have and
    building one is out of this chunk's proportionate cost -- named as a
    gap, not rounded over).

WARM-WEDGED (AC9). Measured the SAME `coordinator_core.warm.client ::
try_warm_dispatch` in-process call directly, against a monkeypatched
`_open_pipe` returning a fake pipe whose `readline()` blocks past
`READ_DEADLINE_SECS` (2.0s) -- the sanctioned no-real-named-pipe pattern
this suite already uses (`warm/tests/test_client_fallback.py ::
test_read_deadline_expiry_goes_cold`, here run at the REAL 2.0s deadline
rather than that test's shortened 0.05s, because the deadline VALUE is
half the property under measurement). Result: 2.038s wall clock, `None`
returned (correctly falls through to the spawn ceiling; never re-sends).

Reported on both clocks per AC9's own instruction, because they answer
different questions and only one is the brightline:
  (a) PROCESS TIME / procs_per_call -- what the 500ms brightline governs.
      A blocked `readline()` on a daemon thread holds the GIL only in short
      bursts and burns no CPU while parked in the kernel wait; the call
      contributes no measurable process time of its own beyond the ordinary
      warm-attempt overhead already priced into the miss-path figures
      above (~1-14ms, per the fast warm-down probe). ACCEPT against the
      500ms brightline: the additive process-time cost of the wedge itself
      is effectively zero, and the eventual spawn-fallback process time
      (88.5-239.6ms per the stamped/unstamped figures above) is what
      actually lands on the process-time ledger, already under budget on
      its own.
  (b) WALL CLOCK -- context only, never gated (CLAUDE.md § brightline:
      "Process time and spawn count, never wall clock"). ~2.04s additive,
      operator-visible wait before the fallback even begins, on top of
      whatever the eventual spawn then costs in wall time. Not a brightline
      violation; reported because hiding it would misstate the operator
      experience the fix produces on a truly wedged server.

METHODOLOGY NOTE. `batched_process_time_ms`'s job-object primitive requires
a real spawned command; the warm-wedged and warm-down-stub measurements
above are in-process Python timing (`time.perf_counter`), not job-object
process time, because they exercise `try_warm_dispatch` directly rather
than a spawned CLI -- consistent with AC9's own framing that a blocked read
is "near-zero process time however long it lasts" and therefore not itself
a job-object-measurable quantity distinct from the surrounding call's
ordinary cost.

Spec backlink: docs/plans/2026-08-26-the-op-clis-dial-warm-from-the-process.md, C4.
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.benchmarks.process_time import (
    IS_DARWIN,
    IS_WINDOWS,
    batched_process_time_ms,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

K_INVOCATIONS = 6
"""Matches the sizing pass's own methodology (k=6) and this chunk's body
("k>=6") -- re-measuring on the same instrument at the same k keeps the
before/after comparison honest."""

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BIN_DIR = _REPO_ROOT / "coordinator" / "bin"
_CMD_FORWARDER = _BIN_DIR / "cross-repo-memo.cmd"
_PY_CLI = _BIN_DIR / "cross-repo-memo.py"

def _klabauter_root() -> Path | None:
    """This box's ambient stamped, live-served fleet clone -- read-only
    access only (never mutated by this file). Resolved via the
    machine-local registry (`repos.agent_klabauter`, the same key
    `machine-local get repos.agent_klabauter` reports on this box) rather
    than a hardcoded drive-letter path, so this file stays correct on a
    differently-laid-out clone. Used solely as a `COORDINATOR_ENGINE_ROOT`
    override target to prove the in-process warm reach mechanism against a
    REAL stamped root, distinct from this repo's own unstamped dev
    checkout. `None` (skip, never fail) when unresolvable."""
    from coordinator_core.machine_resolver import registry_get

    value = registry_get("repos.agent_klabauter")
    if not value:
        return None
    return Path(value)


def _require_windows_or_darwin() -> None:
    if not (IS_WINDOWS or IS_DARWIN):
        pytest.skip(
            "batched_process_time_ms's spawn-count primitive is Windows/Darwin-only "
            "(coordinator_core.benchmarks.process_time module docstring)"
        )


def _require_klabauter() -> Path:
    root = _klabauter_root()
    if root is None or not (root / "coordinator_core" / "_engine_stamp").is_file():
        pytest.skip(
            f"{root!r} is not present/stamped on this box -- the "
            "stamped-clone comparison needs a real published engine checkout"
        )
    return root


def test_default_resolution_cmd_forwarder_process_time() -> None:
    """`.cmd` forwarder, this repo's own DEFAULT (unstamped, un-overridden)
    resolution. Ratchet against the pre-fix baseline (234.4ms/6.0 procs)
    with headroom -- this repo is a permanent warm-down environment (module
    docstring's DR-315 finding), so this number is not expected to move,
    and a REGRESSION beyond generous headroom (not an improvement) is what
    this test actually guards."""
    if not IS_WINDOWS:
        pytest.skip("a .cmd file runs only on Windows")
    if not _CMD_FORWARDER.is_file():
        pytest.skip(f"{_CMD_FORWARDER} not found")

    result = batched_process_time_ms(
        [str(_CMD_FORWARDER), "list"], k=K_INVOCATIONS, cwd=str(_REPO_ROOT)
    )
    assert result["procs_per_call"] <= 7.0, result
    assert result["process_time_ms"] <= 351.6, result


@pytest.mark.real_home
def test_installed_forwarder_process_time() -> None:
    """The surface that ships: the installed native forwarder in the settings home, which
    reaches the stamped root's warm server. This leg carries the brightline ceiling; the
    dev-tree legs below are unstamped and cold by design (DR-315 s2) and claim no speed.
    Ruling: state/apm-rulings/2026-10-17-warm-hop-measures-non-production-path.md."""
    _require_windows_or_darwin()
    from coordinator_core._settings_home import settings_home

    exe = settings_home() / "bin" / ("cross-repo-memo.exe" if IS_WINDOWS else "cross-repo-memo")
    if not exe.is_file():
        pytest.skip(f"{exe} not installed")

    env = {**os.environ, "COORDINATOR_WARM": "1"}  # the suite turns warm dispatch off
    result = batched_process_time_ms([str(exe), "list"], k=K_INVOCATIONS, cwd=str(_REPO_ROOT), env=env)
    assert result["procs_per_call"] <= 2.0, result
    assert result["process_time_ms"] <= 200.0, result


def test_default_resolution_python_direct_process_time() -> None:
    """Unstamped dev-tree leg: cold by design (DR-315 s2), a regression ratchet with no speed
    claim. The shipped surface is gated by test_installed_forwarder_process_time."""
    _require_windows_or_darwin()
    if not _PY_CLI.is_file():
        pytest.skip(f"{_PY_CLI} not found")

    result = batched_process_time_ms(
        [sys.executable, str(_PY_CLI), "list"], k=K_INVOCATIONS, cwd=str(_REPO_ROOT)
    )
    assert result["procs_per_call"] <= 6.0, result
    assert result["process_time_ms"] <= 312.5, result


def test_bare_interpreter_floor_process_time() -> None:
    _require_windows_or_darwin()

    result = batched_process_time_ms([sys.executable, "-c", "pass"], k=K_INVOCATIONS)
    # The harness spawns CREATE_NO_WINDOW (what real callers do), and on Windows that flag
    # allocates a fresh console: python.exe + its conhost.exe (DR-373), so the exact floor is 2.
    # Exact equality stays: any further process still fails.
    expected = 2.0 if IS_WINDOWS else 1.0
    assert result["procs_per_call"] == expected, result
    assert result["process_time_ms"] <= 100.0, result


def test_stamped_engine_root_python_direct_reaches_near_zero_spawns() -> None:
    """The mechanism's actual proof: pointed at a REAL stamped, live-served
    clone via `COORDINATOR_ENGINE_ROOT`, the direct-python form must fall to
    AT MOST ONE process (the CLI's own interpreter -- AC1's "zero
    subprocesses" reading, AC2's explicit `procs_per_call <= 1.0` target)
    and materially below the unstamped-default process time (239.6ms
    measured this session) -- headroom kept wide (150ms, well above the
    measured 88.5ms) because this reaches a REAL shared fleet server other
    concurrent sessions are also using, whose latency is not this test's to
    pin tightly."""
    _require_windows_or_darwin()
    klabauter_root = _require_klabauter()
    if not _PY_CLI.is_file():
        pytest.skip(f"{_PY_CLI} not found")

    env = dict(os.environ)
    env["COORDINATOR_ENGINE_ROOT"] = str(klabauter_root)
    env["COORDINATOR_WARM"] = "1"  # the suite turns warm dispatch off

    result = batched_process_time_ms(
        [sys.executable, str(_PY_CLI), "list"],
        k=K_INVOCATIONS,
        cwd=str(_REPO_ROOT),
        env=env,
    )
    assert result["procs_per_call"] <= 1.0, result
    assert result["process_time_ms"] <= 150.0, result


@pytest.mark.deliberate_wall_clock(
    reason="warm-down fail-fast: a dead pipe must return near-instantly rather than block near "
    "READ_DEADLINE_SECS -- a behaviour only wall clock can observe"
)
def test_stub_root_warm_down_fails_fast(tmp_path: Path) -> None:
    """AC9's own "distinct from warm-down" contrast case: an isolated,
    uniquely-stamped engine root with NO pipe ever created. `try_warm_
    dispatch` must return `None` near-instantly (`FileNotFoundError` on the
    pipe open), never anywhere near `READ_DEADLINE_SECS`. Exercises the
    in-process client directly (not a spawned CLI) -- no real named pipe
    involved, so this never touches the shared fleet server."""
    import coordinator_core.warm.engine_root as engine_root_mod
    from coordinator_core.warm import client as client_mod

    stub_root = tmp_path / "stub-engine"
    (stub_root / "coordinator_core").mkdir(parents=True)
    identity = f"c4-test-{os.getpid()}-{time.time_ns()}\n"
    for name in ("_engine_stamp", "_engine_source_head"):
        (stub_root / "coordinator_core" / name).write_text(identity, encoding="utf-8")

    original_clone = engine_root_mod.current_engine_clone
    original_spawn = client_mod.spawn_detached
    engine_root_mod.current_engine_clone = lambda: stub_root
    client_mod.spawn_detached = lambda *a, **k: None
    try:
        msg = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "memo.list",
            "params": {"dry_run": True},
        }
        t0 = time.perf_counter()
        response = client_mod.try_warm_dispatch(msg)
        elapsed = time.perf_counter() - t0
    finally:
        engine_root_mod.current_engine_clone = original_clone
        client_mod.spawn_detached = original_spawn

    assert response is None
    assert elapsed < 0.5, f"warm-down should fail fast, not near READ_DEADLINE_SECS: {elapsed}s"


@pytest.mark.deliberate_wall_clock(
    reason="a blocked readline() on a daemon thread burns no CPU, so the READ_DEADLINE_SECS "
    "wait it manufactures is observable only on wall clock, never process time"
)
def test_warm_wedged_additive_cost_accept_against_brightline(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC9: warm server up but not answering. `_open_pipe` monkeypatched to
    a fake pipe whose `readline()` blocks past `READ_DEADLINE_SECS` --
    `warm/tests/test_client_fallback.py`'s own sanctioned no-real-pipe
    pattern, run here at the REAL 2.0s deadline rather than that test's
    shortened one, because the deadline's VALUE is the thing under
    measurement.

    Reports and gates on process time only (wall clock is context, module
    docstring § WARM-WEDGED): a blocked `readline()` on a daemon thread
    burns no CPU, so this test's own process-time cost (this process is
    never spawned as a child, so no job-object figure applies) is not
    itself compared against the brightline -- the ACCEPT is that the
    additive contribution is wall-clock-only, asserted here by confirming
    `try_warm_dispatch` returns `None` (falls through to spawn, never
    re-sends) and that the wall-clock cost lands within a wide band of the
    real 2.0s deadline (never near-instant, which would mean the deadline
    stopped applying)."""
    import coordinator_core.warm.engine_root as engine_root_mod
    from coordinator_core.warm import client as client_mod

    monkeypatch.setenv("COORDINATOR_WARM", "1")  # the suite turns warm dispatch off
    klabauter_root = _require_klabauter()

    original_clone = engine_root_mod.current_engine_clone
    original_open_pipe = client_mod._open_pipe
    engine_root_mod.current_engine_clone = lambda: klabauter_root

    class _FakePipe:
        def readline(self):
            threading.Event().wait(client_mod.READ_DEADLINE_SECS + 10)
            return b'{"jsonrpc":"2.0","id":1,"result":{}}\n'

        def write(self, data):
            pass

        def flush(self):
            pass

        def close(self):
            pass

    client_mod._open_pipe = lambda pipe: _FakePipe()
    try:
        msg = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "memo.list",
            "params": {"dry_run": True},
        }
        t0 = time.perf_counter()
        response = client_mod.try_warm_dispatch(msg)
        elapsed = time.perf_counter() - t0
    finally:
        engine_root_mod.current_engine_clone = original_clone
        client_mod._open_pipe = original_open_pipe

    assert response is None, "a wedged read must fall through to spawn, never fabricate a hit"
    assert client_mod.READ_DEADLINE_SECS <= elapsed <= client_mod.READ_DEADLINE_SECS + 5.0, (
        f"expected the additive wait to land near READ_DEADLINE_SECS "
        f"({client_mod.READ_DEADLINE_SECS}s), measured {elapsed}s"
    )
