"""Recurrence guard: a warm test-suite run must create ZERO new directories
under the operator's real `%LOCALAPPDATA%\\coordinator\\warm\\`.

Spec backlink: state/handoffs/2026-08-20-warm-breadcrumbs-litter-the-operators-runtime-base.md

WHY THIS IS A SUBPROCESS RUN AND NOT AN IN-PROCESS ASSERTION
    The defect being guarded is a property of a whole pytest RUN: the warm
    tests pass a `tmp_path` as `engine_root`, which varies only `svc_dir`'s
    clone-hash component while the base stays the operator's real one, so
    each run minted a brand-new REAL directory per test and populated it
    with breadcrumb and telemetry fixtures nothing ever removed (measured
    2026-08-20 on the authoring box: 1027 clone-key directories, 412 with a
    `warm.json`, 244 holding obviously synthetic fixture content). Asserting
    in-process would test this process's own env, which the suite-wide
    quarantine has already redirected -- it could not observe the failure it
    exists to catch. Counting the real base across a child run can.

    The child deliberately runs with `COORDINATOR_WARM_RUNTIME_BASE`
    REMOVED from its environment, so it re-derives isolation the way a real
    suite run does -- through `coordinator_core/conftest.py`'s
    `_quarantine_real_home` -- rather than inheriting this process's
    already-quarantined value. Inheriting it would make the guard pass on a
    tree where the fixture had been deleted.

Reads the real base, never writes it: a failure here reports a count, and
the cleanup of any litter it finds is the operator's, not this test's.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REPO_ROOT = Path(__file__).resolve().parents[3]

# The writer-heaviest modules: every warm test that calls `write_breadcrumb`,
# `telemetry.flush`, or `supervisor.write_discovery` lives in one of these.
_WRITER_MODULES = (
    "coordinator_core/warm/tests/test_breadcrumb_and_spawn.py",
    "coordinator_core/warm/tests/test_warm_telemetry.py",
    "coordinator_core/warm/tests/test_supervisor.py",
    # C30 (W22a) -- test_no_writer_symbol_used_outside_writer_modules below
    # found this module calling breadcrumb.write_breadcrumb() without being
    # listed here, which is exactly the escape the docstring above warns
    # about: it ran outside this file's subprocess litter-guard.
    "coordinator_core/warm/tests/test_server_loop.py",
    # Added 2026-08-30 with C1's single-instance probe. It calls
    # `write_discovery` to stand up a first listener's record and prove the
    # second `main()` neither binds nor overwrites it, so it is a writer by
    # construction. Registered on this guard's first run against it, which is
    # this guard working as designed rather than an oversight being papered
    # over.
    "coordinator_core/warm/tests/test_http_listener_is_single_instance.py",
    # Added 2026-08-26 with the door credential (AC17). Registered on this
    # guard's first run against it, as intended: the module stands up a real
    # door and vouches for a real listener, so it writes a discovery record.
    # Its own `door` fixture sets `RUNTIME_BASE_ENV` to `tmp_path` before
    # anything is written, which is why the litter never reaches the operator's
    # base -- but the guard's contract is registration, not a promise, and a
    # future edit dropping that fixture line must fail here rather than
    # silently start writing into `%LOCALAPPDATA%` on a box running 50-70
    # sessions.
    "coordinator_core/warm/tests/test_front_door_authenticated_forward.py",
    # Added 2026-08-25 with the atomic-discovery-write fix. This guard caught it
    # on the first full-suite run, and it was right to: the same omission had
    # already bitten in an ad-hoc script that afternoon, which wrote 400 junk
    # records into the live per-user runtime base on a box running 50-70
    # sessions. `write_discovery(engine_root=...)` resolves through `svc_dir()`
    # to a per-clone hash under the REAL base, so passing a tmp_path does NOT
    # sandbox it -- the tmp root just hashes to a new directory beside the live
    # ones. Only this file's subprocess litter-guard actually contains it.
    "coordinator_core/warm/tests/test_discovery_write_is_atomic.py",
    # Added 2026-08-25 with the front door (C2/C3/C4). Both modules call
    # `front_door.write_discovery`, which resolves through `svc_dir()` against the
    # REAL `%LOCALAPPDATA%` exactly as the atomic-write note above describes --
    # a tmp_path HOME quarantine does not sandbox it, it just hashes to a fresh
    # directory beside the operator's live ones. Caught by this guard on the first
    # run against the in-flight chunks, which is the guard doing its job a second
    # time on the same shape.
    "coordinator_core/warm/tests/test_front_door.py",
    "coordinator_core/warm/tests/test_front_door_routing.py",
    # Added 2026-08-26. Landed at `4ac8fa019` calling `supervisor.write_discovery`
    # without registering here, so the full warm suite ran red on this guard --
    # the third time this exact omission has been caught, which is the guard
    # earning its place rather than a nuisance. The module itself is well
    # behaved: it passes `engine_root=` a `tmp_path`-derived stamped root at
    # every call site, so this registration records coverage, it does not
    # excuse litter.
    "coordinator_core/warm/tests/test_http_transport_telemetry.py",
    # Calls `write_discovery` to stand up the predecessor record a
    # publish-triggered successor warm-up reads.
    "coordinator_core/warm/tests/test_publish_warms_successor.py",
    # POSIX election arm; wraps `supervisor.write_discovery`.
    "coordinator_core/warm/tests/test_supervisor_posix_election.py",
    # Registered 2026-12-23, found by this guard: election, pair stop, handover and telemetry tests.
    "coordinator_core/warm/tests/test_boot_refuses_under_publish_marker.py",
    "coordinator_core/warm/tests/test_election.py",
    "coordinator_core/warm/tests/test_election_posix.py",
    "coordinator_core/warm/tests/test_pair_stop_drains_in_flight.py",
    "coordinator_core/warm/tests/test_pair_stop_preserves_run_tokens_spawns.py",
    "coordinator_core/warm/tests/test_pool_intent_reconcile.py",
    "coordinator_core/warm/tests/test_publish_handover_cut_mechanism.py",
    "coordinator_core/warm/tests/test_publish_swap_inflight_never_worker_died.py",
    "coordinator_core/warm/tests/test_request_telemetry_size_bounded.py",
    "coordinator_core/warm/tests/test_skew_drain_before_exit.py",
    "coordinator_core/warm/tests/test_stall_dump_engine_stamp_header.py",
    "coordinator_core/warm/tests/test_warm_request_telemetry.py",
)


def _real_warm_base() -> Path:
    """`<real LOCALAPPDATA>/coordinator/warm` -- resolved WITHOUT the test
    override, which is exactly the directory the defect littered."""
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / ".cache"
    return base / "coordinator" / "warm"


def _clone_key_dirs(base: Path) -> set[str]:
    if not base.is_dir():
        return set()
    return {entry.name for entry in base.iterdir() if entry.is_dir()}


_WRITER_SYMBOLS = ("write_breadcrumb", "telemetry.flush", "write_discovery")

_WARM_TESTS_DIR = _REPO_ROOT / "coordinator_core" / "warm" / "tests"

_WRITER_MODULE_NAMES = {Path(p).name for p in _WRITER_MODULES}

_SELF_MODULE_NAME = Path(__file__).name


def _other_warm_test_files() -> list[Path]:
    return sorted(
        p
        for p in _WARM_TESTS_DIR.glob("test_*.py")
        if p.name not in _WRITER_MODULE_NAMES and p.name != _SELF_MODULE_NAME
    )


def test_no_writer_symbol_used_outside_writer_modules() -> None:
    """C30 (W22a) -- the docstring above claims "every warm test that calls
    `write_breadcrumb`, `telemetry.flush`, or `supervisor.write_discovery`
    lives in one of these [`_WRITER_MODULES`]", but nothing mechanically
    checked that a fourth warm test module hadn't started calling one of the
    three writer symbols without also joining `_WRITER_MODULES` -- such a
    module would litter the real runtime base (per this file's own defect)
    while escaping the child-process guard above, since only `_WRITER_MODULES`
    is spawned into the subprocess run."""
    offenders: dict[str, list[str]] = {}
    for path in _other_warm_test_files():
        text = path.read_text(encoding="utf-8")
        hits = [symbol for symbol in _WRITER_SYMBOLS if symbol in text]
        if hits:
            offenders[str(path.relative_to(_REPO_ROOT))] = hits

    assert not offenders, (
        "warm test module(s) outside _WRITER_MODULES call a writer symbol, "
        f"so they litter the real runtime base without this file's subprocess "
        f"guard covering them: {offenders}. Add the module to _WRITER_MODULES."
    )


def test_no_warm_test_module_opts_out_via_real_home_marker() -> None:
    """C30 (W22b) -- this file's isolation rides `conftest.py`'s
    `_quarantine_real_home` autouse fixture, and `@pytest.mark.real_home` is
    the documented way to opt OUT of that fixture. No warm test uses that
    marker today; nothing else stops one being added, which would silently
    re-open the real-runtime-base litter this file exists to catch."""
    offenders = [
        str(path.relative_to(_REPO_ROOT))
        for path in sorted(_WARM_TESTS_DIR.glob("test_*.py"))
        if path.name != _SELF_MODULE_NAME
        and "mark.real_home" in path.read_text(encoding="utf-8")
    ]

    assert not offenders, (
        "warm test module(s) apply the real_home marker, which opts OUT "
        f"of _quarantine_real_home and can re-open real-runtime-base litter: "
        f"{offenders}"
    )


def test_a_warm_suite_run_creates_no_new_real_runtime_directories() -> None:
    real_base = _real_warm_base()
    before = _clone_key_dirs(real_base)

    child_env = dict(os.environ)
    child_env.pop(breadcrumb.RUNTIME_BASE_ENV, None)
    # An inherited engine root differs from the tmp roots the supervisor tests
    # stamp, and the supervisor refuses to boot on that divergence; the child
    # resolves its engine from `cwd`.
    child_env.pop("COORDINATOR_ENGINE_ROOT", None)
    # A child pytest that recursed back into this module would spawn its own
    # child, and so on. Deselect this file in the child run.
    child_env["PYTEST_ADDOPTS"] = ""

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-q",
            *_WRITER_MODULES,
        ],
        cwd=str(_REPO_ROOT),
        env=child_env,
        capture_output=True,
        text=True,
        timeout=900,
        **no_console_creationflags(),
    )

    after = _clone_key_dirs(real_base)
    minted = sorted(after - before)

    assert not minted, (
        f"a warm test-suite run minted {len(minted)} new directory(ies) under the "
        f"operator's real runtime base {real_base}: {minted[:10]}. The test seam "
        f"({breadcrumb.RUNTIME_BASE_ENV}, applied by coordinator_core/conftest.py's "
        "_quarantine_real_home) is not reaching every warm writer."
    )
    assert completed.returncode == 0, (
        "the child warm-test run failed, so its zero-litter result proves nothing:\n"
        f"{completed.stdout[-4000:]}\n{completed.stderr[-2000:]}"
    )
