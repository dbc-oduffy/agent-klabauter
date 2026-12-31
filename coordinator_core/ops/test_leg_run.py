"""test-leg-run: one bounded HEAD pytest over a test leg's scope, in the shape the halt re-verify
and review test legs return as `test`.

Runs pytest once over every target; reruns the reds once together (the ids passing there are
`passed_alone`); measures those reds once at `--base-sha` through reverify_base_measure. One
deadline covers the whole invocation. A bulk test run, outside the op budget by design.

With `--touched <path>` (repeatable; the landing's changed files) the leg runs the touched tests, the targets
and the direct importers of each touched module in the working tree on the current branch (no copy or clone),
re-runs the reds at `--base-sha`, and reports `new_red`: red post-land, not red at base.

Without `--touched` the targets run in the same working tree. A peer's uncommitted edit can therefore reach the
verdict; a red in a file the run did not touch is attributed to its live owner, not charged to the run, and a green
whose imports reach such an edit is run once more with those files at their committed bytes (`_without_peer_edits`).

Usage: python -m coordinator_core.ops.test_leg_run [--base-sha <sha>] [--head-sha <sha>]
       [--base-export-out <path>] [--budget-s N] [--touched <path>]... [--repo-root <path>] --out <path> -- <ids and test files...>

`--repo-root` names the run's repo; the leg partitions targets and runs pytest there, not in the cwd's checkout.
Leg prompts pass it because the bound engine command can start in the engine clone. A root that is not a git
checkout is refused (`zero_run_cause` repo-root-unresolved), never replaced by the cwd.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import contextvars
import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Collection, Mapping, Optional, Sequence

from coordinator_core.ops import js_test_runner as jtr
from coordinator_core.ops import pester_test_runner as ptr
from coordinator_core.ops import reverify_base_measure, reverify_scope
from coordinator_core.ops import test_path_resolve as tpr
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.ops.dispatch_emit import repo_gate_env
from coordinator_core.ops.dispatch_emit import test_leg_freshness
from coordinator_core.ops.dispatch_emit.test_selection_prune import prune_selection
from coordinator_core.ops.dispatch_emit.ledger_test_freshness import TESTS_RAN_AT_KEY, stamp_green_leg
from coordinator_core.ops.dispatch_emit.interpreter_pin import InterpreterPinDefect
from coordinator_core.ops.review_reverify import _RED_LINE
from coordinator_core import pyresolve, temp_layout
from coordinator_core.git import call_io_scope, git_state
from coordinator_core.testing import committed_bytes, leg_batch, scoped_pytest
from coordinator_core.win_portability import no_console_creationflags

#: Minutes one test leg may occupy the box; the whole command must finish inside the 10-minute
#: Bash tool ceiling the leg prompts set.
TEST_LEG_MINUTES_BUDGET = 9
#: Seconds held back from the cwd leg's deadline for the importer-tripwire phase.
TRIPWIRE_BUDGET_S = 120.0
#: Seconds of the leg budget the clean-mirror prep may spend before the pytest clock starts; the pytest phases then
#: get `budget_s` minus this slice from the moment prep ends, so a slow prep never shortens them and the leg still
#: ends by its start plus `budget_s`. Capped at a quarter of a smaller `--budget-s`.
# invariant: measured 2026-12-14 at base through `python -m coordinator_core.ops.test_leg_run --touched
# coordinator_core/ops/test_leg_run.py -- <one test file>`: leg start to the per_run_dirs call 28.4s of 38.1s total
# (warm mirror, no run id); a quarter of the 540s leg budget is 135s, 4.7x that span.
PREP_BUDGET_S = TEST_LEG_MINUTES_BUDGET * 60.0 / 4
#: Seconds one test may run under pytest-timeout before the leg names it `timeout.hung_test`.
# invariant: measured 2026-12-14 from the leg duration store (`leg_batch.load_durations`, 643 files): median file
# 1.86s, slowest file 435.86s (a whole file, many tests); a third of the 540s leg budget is 180s, so a hung test is
# named with two thirds of the leg still left for the rest.
PER_TEST_TIMEOUT_S = int(TEST_LEG_MINUTES_BUDGET * 60 // 3)
#: `timeout.cause` of a leg that named a hung test; `timeout.hung_test` holds its node id.
TIMEOUT_CAUSE_PER_TEST = "per_test"
HUNG_TEST_KEY = "hung_test"
#: Result key recording whether the per-test timeout was enforced; `missing_plugin` names the plugin that was absent.
PER_TEST_TIMEOUT_KEY = "per_test_timeout"
_TIMEOUT_PLUGIN = "pytest-timeout"
#: Findings of a test that failed before the leg's deadline; the deadline leaves the verdict inconclusive.
FAILED_BEFORE_DEADLINE_KEY = "failed_before_deadline"
#: Environment variable naming the engine checkout the leg's pytest imports from.
ENGINE_ROOT_ENV = pyresolve.ENGINE_ROOT_ENV
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_TIMEOUT = 3
ZERO_RUN_NO_REPO = "repo-root-unresolved"
ZERO_RUN_PIN_DEFECT = "interpreter-pin-defect"
ZERO_RUN_ARGV_DEFECT = "engine-defect-rejected-argv"
ZERO_RUN_SELECTOR_ERROR = "selector-error"
SELECTOR_ERROR_TEXT = "pytest rejected the test selector (exit 4, zero tests run): a target was read as an option value"
USAGE = ("usage: test_leg_run [--base-sha <sha>] [--head-sha <sha>] [--base-export-out <path>] "
         "[--budget-s N] [--touched <path>]... [--repo-root <path>] --out <path> -- <ids and test files...>")
_PYTEST = ["-rap", "-p", "no:cacheprovider"]
#: An empty `-m` after the repo's own `addopts -m`: every target the run handed to the leg runs whatever its marker.
_ALL_MARKERS = ["-m", ""]
_PYTEST_ENCODING = "utf-8"
_PYTEST_STDOUT_LIMIT = 16384
#: Runs pytest over the ids listed one per line in `sys.argv[1]`, with `sys.argv[2:]` as its flags: argv carries
#: no id list, so a list of any size spawns.
_IDS_RUNNER = ("import sys, pytest, importlib.util\n"
               f"spec = importlib.util.spec_from_file_location('leg_reporter', {leg_batch.PLUGIN_FILE!r})\n"
               "rep = importlib.util.module_from_spec(spec)\n"
               "spec.loader.exec_module(rep)\n"
               f"spec = importlib.util.spec_from_file_location('leg_committed_bytes', {committed_bytes.PLUGIN_FILE!r})\n"
               "com = importlib.util.module_from_spec(spec)\n"
               "spec.loader.exec_module(com)\n"
               "ids = [i for i in open(sys.argv[1], encoding='utf-8').read().split('\\n') if i]\n"
               "sys.exit(pytest.main([*sys.argv[2:], '--', *ids], plugins=[rep, *com.install(sys.argv[1])]))\n")


def selector_argv(flags: Sequence[str], targets: Sequence[str], marker: Optional[str] = None) -> list[str]:
    """The argv `_IDS_RUNNER` hands `pytest.main`: `flags`, a non-empty `marker` only as `-m <expr>`, then `--` and
    every file or node-id target positionally, so no target is ever read as an option value."""
    return [*flags, *(["-m", marker] if marker else []), "--", *targets]


def _drop_empty_marker(flags: Sequence[str]) -> list[str]:
    """`flags` without a `-m` whose expression is empty: a bare `-m` would take the next token as its expression."""
    out, at = [], 0
    while at < len(flags):
        if flags[at] == "-m" and (at + 1 >= len(flags) or not flags[at + 1].strip()):
            at += 2
            continue
        out.append(flags[at])
        at += 1
    return out


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # type: ignore[override]
        raise ValueError(message)


def _parser() -> argparse.ArgumentParser:
    p = _Parser(prog="test_leg_run", add_help=False)
    p.add_argument("--base-sha")
    p.add_argument("--head-sha")
    p.add_argument("--base-export-out")
    p.add_argument("--budget-s", type=float)
    p.add_argument("--touched", action="append", default=[])
    p.add_argument("--repo-root")
    p.add_argument("--run-id")
    p.add_argument("--measured", action="store_true")
    p.add_argument("--measured-tree", action="store_true", help="test the measured commit without subsequent run edits")
    p.add_argument("--out", required=True)
    return p


# (stderr, stdout) of each `_pytest` child since the last `_cwd_phase` start; the CLI runs one phase at a time.
_RAW: list[tuple[str, str]] = []
#: `{node id: outcome}` of the current leg; stored beside its verdict, never part of the result.
_NODE_OUTCOMES: dict[str, str] = {}
#: The run's repo root, set by `run`; the interpreter pin is read from it.
_LEG_ROOT: list[Path] = []
#: The interpreter the last pytest of this leg ran under; `_tally` records it as `interpreter`.
_RAN_PY: list[str] = []
#: Receipt key naming the last pytest process of a zero-test leg: `interpreter`, `cwd`, `argv`, `exit_code`.
PYTEST_PROCESS_KEY = "pytest_process"
#: The last `_pytest` child's facts since `run` began.
_PROCESS: list[dict] = []


#: The leg's monotonic deadline, set by `run`; bounds the gate script's timeout.
_LEG_DEADLINE: list[float] = []
#: `[(prep_by, pytest_s, prep_s)]` while `_run_once` runs: the monotonic instant mirror prep must end by, the seconds
#: the pytest phases get from the moment it ends, and the prep slice. Empty outside `_run_once`.
_LEG_SLICES: list[tuple[float, float, float]] = []

#: Share of the leg budget the stages before pytest (foreign-untracked scan, closure, clean export, reuse key) may
#: consume together; the rest is pytest's.
PRE_PYTEST_SHARE = 0.5
#: The monotonic deadline of those stages; empty once pytest starts (later exports are bounded by the leg alone).
_PRE_PYTEST_DEADLINE: list[float] = []
#: Phases the current leg cut short at `_PRE_PYTEST_DEADLINE`, stamped on the result as `pre_pytest_bounded`.
_BOUNDED_PHASES: list[str] = []


def _bounded_stage(phase: str, fn: Callable, *args, **kwargs):
    """`fn(*args, **kwargs)` inside the pre-pytest deadline, else `cov.ExportError` naming `phase`: may this stage
    consume the whole leg budget? No. Unbounded when no deadline is set. A cut stage's worker thread is abandoned
    (daemon); the leg process exits with its verdict."""
    if not _PRE_PYTEST_DEADLINE:
        return fn(*args, **kwargs)
    left = _PRE_PYTEST_DEADLINE[0] - time.monotonic()
    if left <= 0:
        _BOUNDED_PHASES.append(phase)
        raise cov.ExportError(f"pre-pytest {phase} stage exhausted its share of the leg budget before it started")
    box: dict = {}
    ctx = contextvars.copy_context()

    def work() -> None:
        try:
            box["value"] = ctx.run(fn, *args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 -- re-raised in the caller's thread
            box["error"] = exc

    worker = threading.Thread(target=work, name=f"test-leg-{phase}", daemon=True)
    worker.start()
    worker.join(left)
    if worker.is_alive():
        _BOUNDED_PHASES.append(phase)
        raise cov.ExportError(f"pre-pytest {phase} stage timed out: exceeded its share of the leg budget")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _gate_env(env: dict, fallback_root: Optional[Path] = None, *, cwd=None) -> dict:
    """`env` with the leg repo's declared gate env applied. Call it as the last env step, after any step that sets
    PYTHONPATH. The script runs once per leg from the live leg root; RepoGateEnvRefused propagates to `run`."""
    root = _LEG_ROOT[0] if _LEG_ROOT else fallback_root
    if root is None:
        return env
    from coordinator_core.ops.dispatch_emit.interpreter_pin import pytest_probe_environment

    def prepared(command):
        return repo_gate_env.gate_env_for(env, root, command, deadline=_LEG_DEADLINE[0] if _LEG_DEADLINE else None)

    with pytest_probe_environment(cwd or root, prepared, repo_root=root) as env_for:
        py = _RAN_PY[0] if cwd is not None and _RAN_PY else _python(root)
        effective = env_for(py)
    if cwd is not None:
        _RAN_PY[:] = [py]
    return effective


def _python(root: Path) -> str:
    """The interpreter every pytest of this leg runs under: the shared resolver the clean-overlay gate uses,
    so an engine interpreter without pytest never zeroes the leg."""
    return pyresolve.pytest_python(root)


def _stamp_unpinned(result: dict) -> None:
    """Names the undeclared pin when the leg ran an unpinned foreign repo's tests, so a red from a missing repo
    dependency is readable as one."""
    from coordinator_core.ops.dispatch_emit import interpreter_pin as pin_mod

    if not _LEG_ROOT or not pin_mod.is_foreign(_LEG_ROOT[0]):
        return
    if pin_mod.resolve_targeted_test_python(_LEG_ROOT[0]).source == pin_mod.SOURCE_NONE:
        result["interpreter_note"] = f"no `{pin_mod.SOURCE_KEY}` pin is declared; {pin_mod.remedy_for(_LEG_ROOT[0])}"


def _stamp_pin_defect(result: dict, exc: InterpreterPinDefect, touched: Collection[str]) -> None:
    """No pytest ran: record the foreign repo's pin defect as the zero-run cause. `interpreter` is the declared
    pin (None when none), never the engine's own."""
    message = str(exc)
    result.update({
        "status": "error", "status_after": "fail", "tests_run": 0, "tests_failed": 0,
        ltt.ZERO_RUN_CAUSE_KEY: ZERO_RUN_PIN_DEFECT, "interpreter": exc.pin, "interpreter_defect": exc.defect,
        "summary": message, "over_budget": False, "cwd": os.getcwd(),
    })
    result["failing_detail"] = [*result["failing_detail"], {"node_id": "test_leg_run", "message": message}]
    if touched:
        result.setdefault("new_red", [])


def _declared_writes(root: Path, run_id: Optional[str]) -> list[str]:
    """The paths the run's own manifest declares writing (row writes, doc writes, write baseline); empty with no
    `run_id` or an unreadable manifest, so a peer's file the manifest does not name never reaches the mirror."""
    if not run_id:
        return []
    try:
        from coordinator_core.ops.dispatch_emit import stranded_sibling
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.halted_record_request import _manifest_doc

        return sorted(stranded_sibling._declared_paths(_manifest_doc(record_dir(root, run_id))))
    except (OSError, ValueError):
        return []


def _declared_test_targets(root: Path, run_id: Optional[str]) -> list[str]:
    """The pytest targets the run's manifest records as plan-declared (explicit); empty with no `run_id`, an
    unreadable manifest or no such key."""
    if not run_id:
        return []
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.halted_record_request import _manifest_doc

        held = _manifest_doc(record_dir(root, run_id)).get("declared_test_targets")
    except (OSError, ValueError):
        return []
    return [t for t in held if isinstance(t, str)] if isinstance(held, list) else []


def _leg_declared_targets(cwd: Path, run_id: Optional[str]) -> list[str]:
    """`_declared_test_targets` read from the checkout that holds the run's record (`measured_rev._run_owning_root`),
    each target made relative to `cwd` when that checkout is an enclosing one and the target lies under `cwd`;
    identical to `_declared_test_targets(cwd, run_id)` when `cwd` holds the record."""
    if not run_id:
        return []
    try:
        from coordinator_core.ops.dispatch_emit.measured_rev import _run_owning_root

        owning = _run_owning_root(cwd, run_id)
    except (OSError, ValueError):
        return _declared_test_targets(cwd, run_id)
    if owning == cwd:
        held = _declared_test_targets(cwd, run_id)
        return held or _subproject_declared_targets(cwd, run_id)
    try:
        prefix = cwd.resolve().relative_to(owning.resolve()).as_posix() + "/"
    except ValueError:
        return _declared_test_targets(owning, run_id)
    mapped: list[str] = []
    for t in _declared_test_targets(owning, run_id):
        norm = t.replace("\\", "/")
        mapped.append(norm[len(prefix):] if norm.startswith(prefix) else t)
    return mapped


def _subproject_declared_targets(cwd: Path, run_id: str) -> list[str]:
    """`_declared_test_targets` of a sub-project checkout directly under `cwd` that holds the run's record dir,
    each target prefixed with that sub-project's directory; empty when no immediate child holds the record."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT

    try:
        children = sorted(c for c in cwd.iterdir() if c.is_dir() and not c.name.startswith("."))
    except OSError:
        return []
    for child in children:
        if (child / RECORD_DIR_ROOT / run_id).is_dir() or (child / RUN_DIR_ROOT / run_id).is_dir():
            return [f"{child.name}/{t.replace(chr(92), '/')}" for t in _declared_test_targets(child, run_id)]
    return []


ZERO_RUN_EXACT_PIN = "exact-list-pin-unreadable"
ZERO_RUN_EXACT_EMPTY = "exact-list-ran-zero-tests"
#: The pinned exact list and the targets it dropped for the `run` in flight; unset outside a pinned run.
_EXACT_PIN: "contextvars.ContextVar[Optional[tuple[str, ...]]]" = contextvars.ContextVar("test_leg_exact_pin", default=None)
_EXACT_NOT_RUN: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar("test_leg_exact_not_run", default=None)


class _Fire:
    """One invocation's credit identity (`run_id`, `fire` id) and the files it has credited, keyed by path."""

    def __init__(self, run_id: str, fire: str) -> None:
        self.run_id, self.fire = run_id, fire
        self.credited: dict[str, dict] = {}

    def add(self, entries: Sequence[dict]) -> None:
        self.credited.update({e["file"]: e for e in entries})


#: The fire of the `main` in flight; unset without a run id, and then nothing is credited or recorded.
_FIRE: "contextvars.ContextVar[Optional[_Fire]]" = contextvars.ContextVar("test_leg_fire", default=None)


def _take_fire(root: Path, run_id: Optional[str]) -> Optional[_Fire]:
    """The run's next fire; None without a run id or when the counter cannot be stored."""
    if not run_id:
        return None
    from coordinator_core.testing import leg_credit

    fire = leg_credit.next_fire(root, run_id)
    return _Fire(run_id, fire) if fire else None


def _forget_fire_credit(root: Path) -> None:
    """Drop the credit the fire in flight used and stored: a pass that read a peer's edit is no proof for a later fire."""
    fire = _FIRE.get()
    if fire is None:
        return
    from coordinator_core.testing import leg_credit

    fire.credited.clear()
    store = leg_credit._store_path(root, fire.run_id)
    if store is None:
        return
    data = leg_credit._read_store(store)
    kept = {k: e for k, e in data["entries"].items() if not (isinstance(e, dict) and e.get("fire") == fire.fire)}
    if len(kept) != len(data["entries"]):
        leg_credit._write_store(store, {**data, "entries": kept})


def _stamp_credited(result: dict) -> None:
    """`credited_files` and `tests_credited` for the fire's credited files; neither key when there are none."""
    fire = _FIRE.get()
    if fire is None or not fire.credited:
        return
    result["credited_files"] = list(fire.credited.values())
    result["tests_credited"] = sum(e["passed"] for e in fire.credited.values())


def _exact_pin_for_leg(cwd: Path, run_id: Optional[str]) -> Optional[tuple[str, ...]]:
    """The run's exact test list, paths relative to `cwd`; None only when the run has no pin. The pin is read
    from the checkout that holds the run's record, as `_leg_declared_targets` does, so a sub-project `cwd`
    never reads as an ordinary run. Raises `ExactTestsPinError` on an unreadable pin."""
    if not run_id:
        return None
    from coordinator_core.ops.dispatch_emit import exact_tests

    try:
        from coordinator_core.ops.dispatch_emit.measured_rev import _run_owning_root

        owning = _run_owning_root(cwd, run_id)
    except (OSError, ValueError):
        owning = cwd
    held = exact_tests.read_pin(owning, run_id)
    if held is None and owning == cwd:
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT

        try:
            children = sorted(c for c in cwd.iterdir() if c.is_dir() and not c.name.startswith("."))
        except OSError:
            children = []
        for child in children:
            if (child / RECORD_DIR_ROOT / run_id).is_dir() or (child / RUN_DIR_ROOT / run_id).is_dir():
                sub = exact_tests.read_pin(child, run_id)
                return None if sub is None else tuple(f"{child.name}/{t}" for t in sub)
        return None
    if held is None or owning == cwd:
        return held
    try:
        prefix = cwd.resolve().relative_to(owning.resolve()).as_posix() + "/"
    except ValueError:
        return held
    return tuple(t[len(prefix):] if t.startswith(prefix) else t for t in held)


def _exact_error(cause: str, message: str, **extra) -> dict:
    return {"status": "error", "status_after": "error", "tests_run": 0, "tests_failed": 0, "zero_run_cause": cause,
            "failing_detail": [{"node_id": "test_leg_run", "message": message}], "over_budget": False, **extra}


def _exact_gate(cwd: Path, run_id: Optional[str], handed: Sequence[str]) -> tuple[Optional[tuple[str, ...]], Optional[dict]]:
    """(pin, refusal verdict). A pinned run handed a target its list does not cover is `exact-list-drift`; an
    unreadable pin is an error. No pytest runs for either. (None, None) for a run with no pin."""
    from coordinator_core.ops.dispatch_emit import exact_tests

    try:
        pin = _exact_pin_for_leg(cwd, run_id)
    except exact_tests.ExactTestsPinError as exc:
        return None, _exact_error(ZERO_RUN_EXACT_PIN, str(exc))
    if pin is None:
        return None, None
    bad = exact_tests.drift(pin, [t for t in handed if t != SYNTHETIC_LEG_ID and not t.startswith("-")])
    if bad:
        return pin, _exact_error(exact_tests.DRIFT, "a target outside the run's exact test list was handed to the leg: "
                                 + ", ".join(bad), drift=bad)
    return pin, None


def _exact_narrow(targets: Sequence[str]) -> list[str]:
    """`targets` the in-flight pinned run's list covers; the rest join its not_run. Unpinned: `targets` as is."""
    pin = _EXACT_PIN.get()
    if pin is None:
        return list(targets)
    from coordinator_core.ops.dispatch_emit import exact_tests

    kept = [t for t in targets if t.startswith("-") or exact_tests.covers(pin, t)]
    dropped = _EXACT_NOT_RUN.get()
    if dropped is not None:
        dropped.extend(t for t in targets if t not in kept)
    return kept


def _exact_skip_entries(skipped: Sequence[str]) -> list[dict]:
    from coordinator_core.ops.dispatch_emit import exact_tests

    return [{"test": t, "reason": exact_tests.SKIP_REASON} for t in skipped]


def _no_test_target(root: Path, run_id: Optional[str]) -> Optional[dict]:
    """The run manifest's `no_test_target` record (the locator found no runnable target for the run's writes);
    None with no `run_id`, an unreadable manifest or no such record."""
    if not run_id:
        return None
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.halted_record_request import _manifest_doc

        held = _manifest_doc(record_dir(root, run_id)).get("no_test_target")
    except (OSError, ValueError):
        return None
    return held if isinstance(held, dict) and held else None


UNDECLARED_RUN_WRITE_PREFIX = "undeclared run write: "


def _undeclared_selected_paths(root: Path, run_id: Optional[str], dropped: Sequence[dict]) -> set[str]:
    """Paths among `dropped` that the run's plan selected (`declared_test_targets`) and no row's writes declare:
    a file the run needs but never declared writing. Empty with no `run_id` or no readable manifest."""
    if not run_id:
        return set()
    selected = {posixpath.normpath(_file_part(t).replace("\\", "/")) for t in _declared_test_targets(root, run_id)}
    written = {posixpath.normpath(w.replace("\\", "/")) for w in _declared_writes(root, run_id)}
    return {
        p for p in (str(d["path"]).replace("\\", "/") for d in dropped)
        if posixpath.normpath(_file_part(p)) in selected - written
    }


def _stamp_selected_test_missing(
    result: dict, dropped: Sequence[dict], undeclared: frozenset[str] = frozenset(),
) -> None:
    """Indeterminate verdict: a selected test is absent at the measured tree. One `selected-test-missing: <path>`
    detail per path, or `undeclared run write: <path>` when the run selects that path and no row declares it;
    one of those makes the cause `overlay_incomplete`, whose remedy is to declare the path. Never `pass`, never
    a test failure."""
    lines = [
        f"{UNDECLARED_RUN_WRITE_PREFIX}{d['path']}"
        if str(d["path"]).replace("\\", "/") in undeclared else f"selected-test-missing: {d['path']}"
        for d in dropped
    ]
    result["status_after"] = "indeterminate"
    result[ltt.ZERO_RUN_CAUSE_KEY] = (
        cov.OVERLAY_INCOMPLETE if any(ln.startswith(UNDECLARED_RUN_WRITE_PREFIX) for ln in lines)
        else ltt.ZERO_RUN_SELECTED_TEST_MISSING)
    result["summary"] = "; ".join(lines)
    result["failing_detail"] = [*result.get("failing_detail", []),
                                *({"node_id": "test_leg_run", "message": ln} for ln in lines)]
    result["status"] = "error"


def _declared_overlay(root: Path, run_id: Optional[str]) -> tuple[list[str], dict[str, bytes]]:
    """`(paths, overrides)` the mirror carries for the run: its declared writes plus its own written paths
    (`cov.own_delta`), each at its worktree bytes, and a path a halted peer run also holds at HEAD plus only
    this run's own hunks (`overrides`); a live sibling's hunks stay in the worktree bytes. A shared path the
    run declared with no splittable own hunks reaches the mirror at its worktree bytes (`cov.own_delta`), never HEAD or absent. Empty with no `run_id` or an
    unreadable delta."""
    paths, overrides, _excluded = _declared_overlay_detail(root, run_id)
    return paths, overrides


def _declared_overlay_detail(root: Path, run_id: Optional[str]) -> tuple[list[str], dict[str, bytes], dict[str, list[str]]]:
    """`_declared_overlay` plus `excluded`: `{path: peer run ids}` for each overridden path whose peer hunks the
    mirror leaves out (a halted peer's; a live sibling's hunks stay in the worktree bytes). The named exclusion a
    verdict reports as `overlay_excluded`: a red on that path that passes on the live tree is overlay-only."""
    if not run_id:
        return [], {}, {}
    from coordinator_core.git import call_io_scope

    def split() -> tuple:
        try:
            paths, overrides, excluded = cov.own_delta_detail(root, run_id, _declared_writes(root, run_id))
        except Exception:  # noqa: BLE001 -- the overlay only widens the mirror; an unreadable delta leaves HEAD
            return [], {}, {}
        return list(dict.fromkeys(paths)), dict(overrides), dict(excluded)

    paths, overrides, excluded = call_io_scope.memo("declared-overlay", f"{root}\0{run_id}", split)
    return list(paths), dict(overrides), {k: list(v) for k, v in excluded.items()}


def _reviewed_scope(root: Path, run_id: Optional[str]) -> list[str]:
    """Repo-relative paths the run's review prep snapshots froze (the reverify's `edited` source), minus any a
    live peer run declared: a module the run created that no declared write names, which only the snapshot
    manifest carries. Spawn-free; empty with no `run_id` or an unreadable snapshot or session set."""
    if not run_id:
        return []
    try:
        from coordinator_core.ops.dispatch_emit import review_edits

        sibling = {review_edits.norm(p) for p in review_edits.live_sibling_declared(root, run_id)}
        return [p for p in cov._snapshot_scope(root, run_id) if p not in sibling]
    except Exception:  # noqa: BLE001 -- the scope only widens the mirror; an unreadable snapshot leaves HEAD
        return []


def _live_only(root: Path, dest: Path, targets: Sequence[str], declared: Sequence[str] = ()) -> list[str]:
    """Repo-relative file parts of `targets`, then the run's `declared` writes, that are files in the live `root`
    but absent from the mirror `dest`: an untracked file the run wrote (a test or the source module it imports),
    which a HEAD mirror cannot hold until it is overlaid."""
    out: dict[str, None] = {}
    for t in targets:
        path = _file_part(t)
        if path and not t.startswith("-") and (root / path).is_file() and not (dest / path).exists():
            out[path] = None
    for path in declared:
        if path and not path.startswith("-") and (root / path).is_file() and not (dest / path).exists():
            out[path] = None
    return list(out)


_CLOSURE_DEPTH = 3


_PAIR_CAP = 40


def _foreign_pairs(root: Path, changed: Collection[str], carried: Collection[str], partial: Collection[str],
                   seed: str) -> Optional[list[str]]:
    """The dirty files that must travel with the foreign dirty file `seed`: its connected component in the
    dirty-import graph (each dirty file that imports it or that it imports, transitively), minus paths already
    carried. None when a member cannot be carried (deleted, a shared path held to its own hunks, or past `_PAIR_CAP`)."""
    from coordinator_core.ops.dispatch_emit import test_reach

    modules = test_reach._module_map(frozenset(changed))
    edges: dict[str, set[str]] = {}
    for rel in changed:
        if not (root / rel).is_file():
            continue
        for base, names in test_reach._resolved_imports(rel, test_reach._records_for(root, rel)):
            for name in (base, *(f"{base}.{n}" for n in names)):
                hit = modules.get(name)
                if hit is not None and hit != rel:
                    edges.setdefault(rel, set()).add(hit)
                    edges.setdefault(hit, set()).add(rel)
    group = {seed}
    frontier = [seed]
    while frontier:
        for nxt in sorted(edges.get(frontier.pop(), ())):
            if nxt not in group:
                group.add(nxt)
                frontier.append(nxt)
    if len(group) > _PAIR_CAP:
        return None
    out: list[str] = []
    for rel in sorted(group):
        if rel in partial or not (root / rel).is_file():
            return None
        if rel not in carried:
            out.append(rel)
    return out


def _dirty_closure(root: Path, overlay: Sequence[str], depth: int = _CLOSURE_DEPTH,
                   own: Optional[Collection[str]] = None, partial: Collection[str] = ()) -> list[str]:
    """Dirty modules (and their dirty package inits) the overlay's Python files import within `depth` hops, outside `overlay`.
    With `own` (the run's whole-overlaid paths) a dirty module outside it is a peer's and travels only with every
    dirty file it pairs with (`_foreign_pairs`); when the pair cannot all be carried it stays at HEAD. `partial`
    are overlay paths carried at the run's own hunks only. `own=None` carries every dirty module alone."""
    seeds = [p.replace("\\", "/") for p in overlay if p.endswith(".py")]
    if not seeds:
        return []
    from coordinator_core.ops.dispatch_emit import test_reach
    from coordinator_core.ops.dispatch_emit.worktree_snapshot import changed_python_paths

    try:
        changed = changed_python_paths(root)
    except Exception:  # noqa: BLE001
        return []
    carried = {p.replace("\\", "/") for p in overlay}
    outside = {p for p in (changed or ()) if p not in carried and (root / p).is_file()}
    if not outside:
        return []
    modules = test_reach._module_map(outside)
    found: dict[str, None] = {}
    frontier = list(seeds)
    for _ in range(max(depth, 0)):
        nxt: list[str] = []
        for rel in frontier:
            for base, names in test_reach._resolved_imports(rel, test_reach._records_for(root, rel)):
                for name in (base, *(f"{base}.{n}" for n in names)):
                    hit = modules.get(name)
                    if hit is not None and hit not in found:
                        found[hit] = None
                        nxt.append(hit)
        frontier = nxt
        if not frontier:
            break
    if own is not None:
        mine = {p.replace("\\", "/") for p in own}
        every = {p.replace("\\", "/") for p in changed}
        for rel in [r for r in found if r not in mine]:
            pairs = _foreign_pairs(root, every, carried, partial, rel)
            if pairs is None:
                del found[rel]
                continue
            for pair in pairs:
                found.setdefault(pair)
    for rel in list(found):
        parent = rel
        while "/" in parent:
            parent = parent.rpartition("/")[0]
            init = f"{parent}/__init__.py"
            if init in outside:
                found.setdefault(init)
    return list(found)


def _tracked_at_head(root: Path, paths: Sequence[str]) -> set[str]:
    """The `paths` HEAD tracks; every path when HEAD cannot be read (so none is carried as foreign dirt)."""
    if not paths:
        return set()
    try:
        from coordinator_core.git.git_state import head_blobs

        return set(head_blobs(root, list(paths)))
    except Exception:  # noqa: BLE001 -- unreadable HEAD: hold every closure path at the mirror's commit
        return set(paths)


def _foreign_untracked_found(root: Path, run_id: Optional[str], paths: Sequence[str], own: Collection[str] = ()) -> dict:
    """`co_tenant_owner.foreign_untracked` over `paths` for `run_id` (node ids cut at `::`, flags skipped); {} with no run id or no match."""
    if not run_id:
        return {}
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    try:
        return _bounded_stage("foreign_untracked", co_tenant_owner.foreign_untracked, root, run_id,
                              [p for p in paths if p and not p.startswith("-")], own=own)
    except cov.ExportError:  # an unfinished scan excludes nothing, as an unreadable record does
        return {}


def _stamp_foreign_untracked(result: dict, found: dict) -> None:
    """Merge `found` into the receipt keys `foreign_untracked` (live owner), `foreign_untracked_parked` (non-live owner) and `foreign_untracked_owners`."""
    if not found:
        return
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    fresh = co_tenant_owner.receipt_fields(found)
    for key in (co_tenant_owner.CAUSE_FOREIGN_UNTRACKED, co_tenant_owner.CAUSE_FOREIGN_UNTRACKED_PARKED):
        result[key] = sorted({*result.get(key, ()), *fresh[key]})
    result["foreign_untracked_owners"] = {**result.get("foreign_untracked_owners", {}), **fresh["foreign_untracked_owners"]}


def _prepare_live(root: Path, mroot: Path, sha: str, overlay: Sequence[str],
                  overrides: Optional[dict[str, bytes]], carried: Optional[list[str]] = None,
                  own: Optional[Collection[str]] = None, hold: Collection[str] = (),
                  own_only: bool = False, foreign_held: Optional[list[str]] = None,
                  run_id: Optional[str] = None, foreign_found: Optional[dict] = None) -> Path:
    """The mirror with `overlay` and its `_dirty_closure` laid over `sha`; `carried` receives the closure paths added.
    `own` and `hold` as `_dirty_closure`'s `own` and the closure paths kept at `sha`. With `own_only` a closure
    path HEAD tracks is a foreign uncommitted change (the overlay already holds every attributed own path) and
    stays at `sha`'s bytes, named in `foreign_held`; an untracked closure path is still carried, for it has no
    bytes at `sha`, unless another run claims it and `run_id` never touched it (`foreign_untracked`, recorded in
    `foreign_found`)."""
    held = {p.replace("\\", "/") for p in hold}
    extra = [p for p in _bounded_stage("closure", _dirty_closure, root, overlay, own=own, partial=tuple(overrides or ()))
             if p not in held]
    if run_id and extra:
        found = _foreign_untracked_found(root, run_id, extra, [*overlay, *(own or ())])
        if found:
            extra = [p for p in extra if p not in found]
            if foreign_found is not None:
                foreign_found.update(found)
    if own_only and extra:
        tracked = _tracked_at_head(root, extra)
        if foreign_held is not None:
            foreign_held.extend(p for p in extra if p in tracked and p not in foreign_held)
        extra = [p for p in extra if p not in tracked]
    if extra:
        overlay = [*overlay, *extra]
        if carried is not None:
            carried.extend(p for p in extra if p not in carried)
    return root


def _pytest(targets: list[str], cwd: str, remaining: float,
            env: Optional[Mapping[str, str]] = None) -> tuple[int, list[str]]:
    """Return pytest's exit code and output lines, including bounded stderr on abnormal exits.

    `env` entries overlay the child's environment (a concurrent leg passes its own results path);
    None keeps today's inherited environment.

    On ordinary exits retain only the session-Temp residue diagnostics from stderr. A timeout
    kills the child before raising subprocess.TimeoutExpired. The child's raw stderr and stdout go to
    `_RAW` for the receipt's `pytest_phases`.
    """
    _PRE_PYTEST_DEADLINE.clear()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("pytest", 0)
    env = pyresolve.with_engine_root({**os.environ, "PYTHONIOENCODING": _PYTEST_ENCODING, **dict(env or {})})
    session, basetemp, tmp = scoped_pytest.per_run_dirs(Path(cwd), f"test-leg-{scoped_pytest.new_run_slug()}")
    try:
        env = _gate_env(scoped_pytest.tmp_env(env, tmp), Path(cwd), cwd=cwd)
        py = _RAN_PY[0]
        with tempfile.TemporaryDirectory(prefix="test-leg-ids-") as holder:
            id_file = _write_ids(Path(holder), targets)
            proc = subprocess.run([py, "-c", _IDS_RUNNER, str(id_file), *_PYTEST, *_ALL_MARKERS, *_timeout_flags(py),
                                   f"--basetemp={basetemp}"], cwd=cwd,
                                  capture_output=True, encoding=_PYTEST_ENCODING, errors="replace", timeout=remaining,
                                  env=env,
                                  **no_console_creationflags())
    finally:
        shutil.rmtree(session, ignore_errors=True)
    _RAW.append((proc.stderr, proc.stdout))
    _PROCESS[:] = [{"interpreter": py, "cwd": cwd, "exit_code": proc.returncode,
                    "argv": " ".join([py, *_PYTEST, *targets, f"--basetemp={basetemp}"])}]
    _note_hung(f"{proc.stdout}\n{proc.stderr}", env.get(leg_batch.RESULTS_ENV))
    stderr_lines = (
        proc.stderr[-2000:].splitlines()
        if proc.returncode not in (0, 1)
        else cov.temp_residue_lines(proc.stderr)
    )
    return proc.returncode, [*proc.stdout.splitlines(), *stderr_lines]


def _conftest_constants(*names: str) -> dict[str, str]:
    """String constants `names` read from the engine conftest's source: importing it mutates sys.path and
    the environment, so the lines it prints are parsed against its own values without running it."""
    out: dict[str, str] = {}
    try:
        tree = ast.parse((Path(__file__).resolve().parents[1] / "conftest.py").read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return out
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in names and isinstance(node.value, ast.Constant)):
            out[node.targets[0].id] = node.value.value
    return out


def _temp_leaks(text: str) -> list[tuple[str, str]]:
    """(node id, message) per session-Temp leak in `text`, [] when it carries no residue forced exit. A
    `left by <label>: <entry>` line charges the leaving test (the file for an `(after last test)` label); a
    residue with no such line (a conftest older than the seam) is charged per entry as `managed-temp:<entry>`."""
    lines = cov.temp_residue_lines(text)
    if not lines:
        return []
    const = _conftest_constants("MANAGED_TEMP_LEFT_BY_PREFIX", "MANAGED_TEMP_AFTER_LAST_TEST")
    prefix = const.get("MANAGED_TEMP_LEFT_BY_PREFIX")
    after = const.get("MANAGED_TEMP_AFTER_LAST_TEST", "")
    leaks: list[tuple[str, str]] = []
    for ln in lines:
        if prefix and ln.startswith(prefix):
            label, _, entry = ln[len(prefix):].rpartition(": ")
            node = label[:-len(after)] if after and label.endswith(after) else label
            if node.startswith("<no test>"):
                node = f"managed-temp:{entry}"
            leaks.append((node, f"managed-temp leak: {entry} left by {label}"))
    if leaks:
        return leaks
    entry_prefix = f"managed-temp: {cov._RESIDUE_CAUSE}: "
    return [(f"managed-temp:{ln[len(entry_prefix):]}", f"managed-temp leak: {ln[len(entry_prefix):]} {cov._RESIDUE_CAUSE}")
            for ln in lines if ln.startswith(entry_prefix)]


def _stamp_leaks(result: dict, leaks: Sequence[tuple[str, str]]) -> list[str]:
    """Record `leaks` as the leg's failures and return their node ids (deduped, first-seen order)."""
    ids = list(dict.fromkeys(node for node, _ in leaks))
    result["failing"] = ids
    result["failing_detail"] = [{"node_id": node, "message": msg} for node, msg in leaks]
    result["status_after"] = "fail"
    return ids


def _write_ids(holder: Path, targets: Sequence[str]) -> Path:
    """`targets` one per line in `holder/ids.txt`, the file `_IDS_RUNNER` reads in place of argv, and beside it the
    open `_BYTES_PLAN`, by which the child reports what it read and reads the served files at other bytes."""
    id_file = holder / "ids.txt"
    if _BYTES_PLAN:
        Path(f"{id_file}{committed_bytes.PLAN_SUFFIX}").write_text(json.dumps(_BYTES_PLAN), encoding="utf-8")
    id_file.write_text("\n".join(targets) + "\n", encoding="utf-8", newline="\n")
    return id_file


def _reds(lines: list[str]) -> dict[str, str]:
    """Red node id -> short message, in first-seen order, from pytest's `-rfE` summary lines."""
    reds: dict[str, str] = {}
    for raw in lines:
        text = raw.strip()
        hit = _RED_LINE.match(text)
        if hit and hit.group(1) not in reds:
            reds[hit.group(1)] = text[hit.end(1):].lstrip(" -")
    return reds


_SECTION = re.compile(r"^_+ (.+?) _+$")
_COLLECTING = "ERROR collecting "
_PLAIN_ERR = re.compile(r"^\S+:\d+: \w")
_EXCEPTION_LINE = re.compile(r"^(?:\w+\.)*\w*(?:Error|Exception|Unresolved)(?::|$)")


def _file_part(node: str) -> str:
    """The forward-slash path before `::` (or pytest's ` > ` chain) of a node id."""
    return re.split(r"::| > ", node.replace("\\", "/"), maxsplit=1)[0].strip()


def _is_non_test(node: str) -> bool:
    """True when `node` names a `.py` file that is not a test module (`cov._is_test_path` false): pytest collects
    its production `test_*` helpers as fixture-less tests. Options and directory targets are never non-tests."""
    if node.startswith("-"):
        return False
    path = _file_part(node)
    return path.endswith(".py") and not cov._is_test_path(path)


def _split_not_a_test(nodes: Sequence[str], root: Optional[Path] = None) -> tuple[list[str], list[str]]:
    """Separate non-test files, retaining directories and missing paths for target resolution."""
    tests: list[str] = []
    non: list[str] = []
    for n in nodes:
        path = _file_part(n)
        if root is None:
            non_test = _is_non_test(n)
        else:
            non_test = (root / path).is_file() and (not path.endswith(".py") or _is_non_test(n))
        if non_test:
            if n not in non:
                non.append(n)
        else:
            tests.append(n)
    return tests, non


def _same_file(path: str, shown: str) -> bool:
    """True when a `ERROR collecting` title path names `path`: pytest prints the title relative to its rootdir
    (`bash_guards/tests/x.py` under `coordinator_core`) while the node id carries the repo-relative path."""
    shown = shown.replace("\\", "/").strip()
    return bool(path) and bool(shown) and (path == shown or path.endswith("/" + shown) or shown.endswith("/" + path))


def _section_line(lines: Sequence[str], node: str) -> str:
    """The first `E   ` line (else the first `file:line: Error` line) of `node`'s traceback section, or ""."""
    leaf = node.split("::")[-1]
    path = _file_part(node)
    body: list[str] = []
    inside = False
    for raw in lines:
        hit = _SECTION.match(raw.strip())
        if hit and not re.fullmatch(r"[_ ]+", hit.group(1)):
            title = hit.group(1)
            inside = (title == leaf or title.endswith("." + leaf)
                      or (title.startswith("ERROR at ") and title.endswith(" of " + leaf))
                      or (title.startswith(_COLLECTING) and _same_file(path, title[len(_COLLECTING):])))
            continue
        if hit:
            if inside:
                body.append(raw)
        elif raw.startswith("====") or raw.startswith("----"):
            inside = False
        elif inside:
            body.append(raw)
    for raw in body:
        line = raw.strip()
        if line.startswith("E ") and line[1:].strip():
            return line[1:].strip()
        if _EXCEPTION_LINE.match(line):
            return line
    return next((r.strip() for r in body if _PLAIN_ERR.match(r.strip())), "")


def _collection_error(text: str, path: str) -> str:
    """The exception line (first `E ` line naming an exception, else the first `E ` line) inside pytest's
    `ERROR collecting <path>` section of `text`, `path` matched by `_same_file`; "" when there is no such section."""
    path = path.replace("\\", "/")
    body: list[str] = []
    inside = False
    for raw in text.splitlines():
        hit = _SECTION.match(raw.strip())
        if hit:
            title = hit.group(1)
            inside = title.startswith(_COLLECTING) and _same_file(path, title[len(_COLLECTING):])
            continue
        if raw.startswith("====") or raw.startswith("----"):
            inside = False
        elif inside:
            body.append(raw.strip())
    errs = [line[1:].strip() for line in body if line.startswith("E ") and line[1:].strip()]
    return next((e for e in errs if _EXCEPTION_LINE.match(e)), errs[0] if errs else "")


def _detail(text: str, ids: Sequence[str], junit: Optional[dict[str, str]] = None) -> dict[str, str]:
    """Red id -> non-empty message: the summary line's text (the id's traceback line when pytest cut the summary
    with "..."), else the id's traceback assertion line, else a statement that pytest printed none. Summary keys are matched after stripping, as `failing_ids` strips ids."""
    lines = text.splitlines()
    reds = {k.strip(): v for k, v in _reds(lines).items()}
    out: dict[str, str] = {}
    for i in ids:
        msg = reds.get(i.strip(), "").strip()
        if not msg or msg.endswith("..."):  # pytest cuts a summary line to the terminal width with "..."
            msg = _section_line(lines, i) or msg
        if re.search(r"\bSettingsKeyUnresolved:", msg):
            msg = f"environment: machine-local settings key unreadable ({msg})"
        out[i] = (msg or (junit or {}).get(i, "") or _collection_error(text, _file_part(i)) or cov.collection_traceback(text)
                  or "\n".join(p for p in ("FAILED; pytest printed no exception or assertion detail", _summary_tail(text)) if p))
    return out


_SUMMARY_MARK = "short test summary info"


def _summary_tail(text: str) -> str:
    """pytest's `-rA` summary: from the `short test summary info` frame line to the end of `text`, the last
    `_PYTEST_STDOUT_LIMIT` characters at most; "" when `text` holds no such section."""
    at = text.find(_SUMMARY_MARK)
    if at < 0:
        return ""
    return text[text.rfind("\n", 0, at) + 1:].rstrip("\n")[-_PYTEST_STDOUT_LIMIT:]


def _no_id_message(rc: object, text: str, tail: str = "") -> str:
    """`pytest exit <rc> with no failing id`, then pytest's collection traceback (stdout's ERRORS section) when
    the output holds one, then `tail`, then the `-rA` summary tail unless `tail` already carries it."""
    message = f"pytest exit {rc} with no failing id"
    found = cov.kept_collection_traceback(text, tail).rstrip("\n")
    summary = "" if _SUMMARY_MARK in tail else _summary_tail(text)
    return "\n".join(part for part in (message, found, tail, summary) if part)


# An xfailed/xpassed test ran to its expected outcome; a leg whose only test is xfail-marked is not empty.
_COUNT = re.compile(r"(\d+) (passed|failed|xfailed|xpassed)\b")
_SUMMARY_TAIL = re.compile(r"\bin \d+(?:\.\d+)?s\b")
_SKIPPED = re.compile(r"(\d+) skipped\b")
_ERRORS = re.compile(r"\b\d+ errors?\b")
_FRAME = re.compile(r"""^\s*(?:File ")?(\S+?\.py)(?:",\s*line |:)(\d+)\b""")
_IMPORT_FAIL = re.compile(r"^(?:E\s+)?(?:ImportError|ModuleNotFoundError)\b")
_ENGINE_PATH = re.compile(r"(?:^|/)(coordinator_core/.+\.py)$")
IMPORT_ERROR_KEY = "import_error"
#: pytest's line for a handed path it cannot find: the leg gave it a wrong path, so no test code ran.
_PATH_NOT_FOUND = re.compile(r"\bfile or directory not found\b", re.IGNORECASE)
_MISSING_IMPORT = re.compile(r"ImportError: cannot import name '([^']+)' from '([^']+)'")
#: Scratch key `_tally` leaves for `_name_foreign_dependency`; never reaches the verdict.
_MISSING_KEY = "_missing_import"


def _import_error_path(lines: Sequence[str]) -> Optional[str]:
    """Repo-relative POSIX path of the innermost `coordinator_core` `.py` traceback frame (the importing
    file, not the module the message names) above the first ImportError / ModuleNotFoundError line; None
    when no engine frame precedes one."""
    frame: Optional[str] = None
    for raw in lines:
        hit = _FRAME.match(raw)
        if hit:
            found = _ENGINE_PATH.search(hit.group(1).replace("\\", "/"))
            if found:
                frame = found.group(1)
            continue
        if _IMPORT_FAIL.match(raw.strip()) and frame:
            return frame
    return None


def _partition(targets: Sequence[str], root: Path) -> tuple[list[str], list[str]]:
    """(present, absent): a target is absent when its path part (before `::`) does not exist under `root`;
    an option-shaped target is never a path and stays present."""
    present: list[str] = []
    absent: list[str] = []
    for t in targets:
        path = t.split("::", 1)[0]
        (present if t.startswith("-") or (root / path).exists() else absent).append(t)
    return present, absent


def _untracked_files(root: Path) -> list[str]:
    """Repo-relative POSIX paths of untracked, non-ignored files under `root` (one `git ls-files --others`);
    empty when git cannot answer."""
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--others", "--exclude-standard"], capture_output=True, text=True,
            timeout=tpr._LS_FILES_TIMEOUT_S, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode != 0:
        return []
    return [line.replace("\\", "/") for line in out.stdout.splitlines() if line]


def _listed_files(leg_root: Path) -> list[str]:
    """Tracked files of `leg_root` plus its untracked non-ignored ones: a test the run just wrote under a
    subproject is not yet tracked, yet is the one file a subproject-relative target names."""
    return list(dict.fromkeys([*tpr.tracked_files(leg_root), *_untracked_files(leg_root)]))


def _map_subproject_targets(targets: Sequence[str], tree: Path, leg_root: Path) -> tuple[list[str], dict[str, list[str]]]:
    """(targets, ambiguous): each target absent under `tree` that names exactly one tracked or untracked file of
    `leg_root` is replaced by that repo-relative path; a target matching several stays as handed and is listed in
    `ambiguous` with its candidates. `git ls-files` is read only when a target is absent."""
    mapped: list[str] = []
    ambiguous: dict[str, list[str]] = {}
    for target, hit in zip(targets, tpr.resolve_targets(tree, targets, lambda: _listed_files(leg_root))):
        if hit.resolved:
            mapped.append(hit.path)
        else:
            mapped.append(target)
            if len(hit.candidates) > 1:
                ambiguous[target] = list(hit.candidates)
    return list(dict.fromkeys(mapped)), ambiguous


def _stamp_all_missing(result: dict, absent: Sequence[str]) -> None:
    """No handed target exists on disk: no pytest ran. Records `missing_targets` and stamps the engine-side
    `missing-target` zero-run cause, its summary naming every absent path."""
    result["missing_targets"] = list(absent)
    result["summary"] = "missing target(s) absent from disk: " + ", ".join(absent)
    result["failing_detail"] = [{"node_id": "test_leg_run", "message": result["summary"]}]
    result["status_after"] = "fail"
    _tally(result, 5, (), missing_only=True)


#: Windows exit codes of a forcibly terminated child (STATUS_CONTROL_C_EXIT, unsigned and signed).
_WINDOWS_FORCED_RCS = frozenset({0xC000013A, -1073741510})
#: POSIX returncodes of a child ended by a kill-class signal (SIGHUP, SIGINT, SIGKILL, SIGTERM); a crash signal
#: (SIGSEGV, SIGABRT) is a deterministic failure, not an unfinished leg, and is never stamped as a timeout.
_POSIX_KILL_RCS = frozenset({-1, -2, -9, -15})


def _exc_output(exc: BaseException) -> str:
    """The stdout a deadline expiry captured (`exc.output`, or its cause's for a `LegTimeout`), as text."""
    raw = getattr(exc, "output", None)
    if raw is None:
        raw = getattr(getattr(exc, "__cause__", None), "output", None)
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw if isinstance(raw, str) else ""


def _progress_node(text: str) -> str:
    """Where pytest output stopped: the last node id it printed, else its last non-blank line, else `unrecorded`."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for ln in reversed(lines):
        node = next((tok for tok in ln.split() if "::" in tok), None)
        if node:
            return node[-300:]
    return lines[-1][-200:] if lines else "unrecorded"


_HUNG: list[str] = []
_THREAD_TIMEOUT = re.compile(r"^\++ Timeout \++\s*$", re.MULTILINE)
_TIMEOUT_FAILURE = "from pytest-timeout"
_FAILED_TIMEOUT_LINE = re.compile(r"^FAILED (\S+::\S.*?) - (?:Failed: )?Timeout \(>[\d.]+s\) from pytest-timeout",
                                  re.MULTILINE)


def _timeout_flags(py: str) -> list[str]:
    """`--timeout=<PER_TEST_TIMEOUT_S>` when `py` imports pytest-timeout (retest_targeted's plugin probe), else []
    with the plugin recorded in `_PLUGIN_GAP` for `_stamp_plugin_gap`; never a silent pass."""
    from coordinator_core.ops.dispatch_emit import retest_targeted as rt

    here = os.path.normcase(os.path.dirname(os.path.realpath(sys.executable)))
    own = os.path.normcase(os.path.dirname(os.path.realpath(py))) == here
    if rt._unimportable(sys.executable if own else py, [rt._PLUGIN_MODULES[_TIMEOUT_PLUGIN]]) == []:
        return [f"--timeout={PER_TEST_TIMEOUT_S}"]
    if _TIMEOUT_PLUGIN not in _PLUGIN_GAP:
        _PLUGIN_GAP.append(_TIMEOUT_PLUGIN)
    return []


_PLUGIN_GAP: list[str] = []


def _note_hung(text: str, events: Optional[str]) -> None:
    """Record into `_HUNG` the node pytest-timeout ended: a test whose recorded failure is its timeout message
    (`events`, the leg reporter's file, then the `-rA` FAILED lines), else, when the run was killed by the thread
    method (`+++ Timeout +++` in the output), the last test the reporter started and never finished."""
    found: list[str] = []
    recorded = leg_batch.read_events(Path(events)) if events else []
    found += [e["id"] for e in recorded
              if e.get("k") == "done" and e.get("outcome") == "failed" and _TIMEOUT_FAILURE in str(e.get("msg") or "")]
    if not found:
        found += _FAILED_TIMEOUT_LINE.findall(text)
    if not found and _THREAD_TIMEOUT.search(text):
        finished = {e["id"] for e in recorded if e.get("k") == "done"}
        started = [e["id"] for e in recorded if e.get("k") == "start" and e["id"] not in finished]
        found += started[-1:]
    _HUNG.extend(n for n in dict.fromkeys(found) if n not in _HUNG)


def _stamp_plugin_gap(result: dict) -> None:
    """Record whether the per-test timeout held for this leg: `per_test_timeout.enforced` False and `missing_plugin`
    naming pytest-timeout when the leg interpreter lacked it."""
    if _PLUGIN_GAP:
        result[PER_TEST_TIMEOUT_KEY] = {"enforced": False, "missing_plugin": _PLUGIN_GAP[0]}
    else:
        result[PER_TEST_TIMEOUT_KEY] = {"enforced": True, "timeout_s": PER_TEST_TIMEOUT_S}


def _stamp_timeout(result: dict, cause: str, node: str, budget_s: Optional[float],
                   hung: Optional[str] = None) -> None:
    """Record a deadline or kill as a `timeout` block on an inconclusive (`error`, `test_infra`) verdict; `tests_failed` stays the real count.
    `hung`, the node pytest-timeout ended, is `timeout.hung_test` and replaces the `node` guess."""
    result[ltt.TIMEOUT_KEY] = {"cause": cause, "tests_completed": int(result.get("tests_run") or 0),
                               "node_in_progress": hung or node, "budget_s": budget_s}
    if hung:
        result[ltt.TIMEOUT_KEY][HUNG_TEST_KEY] = hung
    result["status"] = "error"
    result["leg_type"] = "test_infra"


def _tally(result: dict, rc: Optional[int], lines: Sequence[str], stderr: Optional[str] = None,
           *, missing_only: bool = False) -> None:
    """Stamp `tests_run`, `tests_failed`, `status` and, when no test completed, `zero_run_cause` onto `result`.
    `rc` None is a deadline expiry; a negative `rc` is a POSIX signal kill.
    The counts come from pytest's terminal summary line
    (errors are not completed tests). `missing_only`: no pytest ran because every target was absent."""
    if stderr is not None:
        result["pytest_exit_code"] = rc
        result["pytest_stderr"] = stderr[-4096:]
    counts = {"passed": 0, "failed": 0, "xfailed": 0, "xpassed": 0}
    skipped, errored = 0, False
    for raw in reversed(list(lines)):
        if _SUMMARY_TAIL.search(raw):
            for n, word in _COUNT.findall(raw):
                counts[word] = int(n)
            skipped = sum(int(n) for n in _SKIPPED.findall(raw))
            errored = bool(_ERRORS.search(raw))
            break
    run_n = counts["passed"] + counts["failed"] + counts["xfailed"] + counts["xpassed"]
    result["tests_run"] = run_n
    result["tests_failed"] = counts["failed"]
    if _RAN_PY:
        result["interpreter"] = _RAN_PY[0]
        _stamp_unpinned(result)
    if result.get("status_after") == "pass" and run_n:
        result["status"] = "pass"
    else:
        result["status"] = "fail" if counts["failed"] or result.get("failing") else "error"
    result.pop(ltt.ZERO_RUN_CAUSE_KEY, None)
    result.pop(IMPORT_ERROR_KEY, None)
    if run_n:
        if rc is not None and (rc in _POSIX_KILL_RCS or rc in _WINDOWS_FORCED_RCS):
            _stamp_timeout(result, ltt.TIMEOUT_CAUSE_KILLED, _progress_node("\n".join(lines)), None)
        return
    if skipped and rc in (0, 5) and not missing_only and not errored and not result.get("failing"):
        # Selection skipped wholesale (e.g. a POSIX-only module on Windows): not-applicable, not an empty selection.
        result.update(status="pass", status_after="pass", tests_skipped=skipped, selection_skipped=True)
        if [d.get("node_id") for d in result.get("failing_detail") or []] == ["pytest"]:
            result["failing_detail"] = []
        return
    if missing_only:
        cause = ltt.ZERO_RUN_MISSING_TARGET
    elif rc is None:
        cause = ltt.ZERO_RUN_BUDGET
    elif rc < 0:
        cause = ltt.ZERO_RUN_KILLED
    elif rc == 0 or rc == 5:
        cause = ltt.ZERO_RUN_EMPTY
    elif cov.zero_run_cause("\n".join(lines)) == ltt.ZERO_RUN_PACK_READ_STALL:
        cause = ltt.ZERO_RUN_PACK_READ_STALL
    elif rc == 4 and cov.first_setup_error("\n".join(lines)):
        cause = ltt.ZERO_RUN_COLLECTION
    elif any(_PATH_NOT_FOUND.search(ln) for ln in lines):
        cause = ltt.ZERO_RUN_ENGINE_PATH_FAULT
    elif rc == 4:
        cause = ZERO_RUN_SELECTOR_ERROR
    else:
        missing = next((m.groups() for m in map(_MISSING_IMPORT.search, lines) if m), None)
        if missing:
            result[_MISSING_KEY] = missing
        dirty = _import_error_path(lines)
        if dirty:
            cause = ltt.ZERO_RUN_IMPORT_ERROR
            result[IMPORT_ERROR_KEY] = {"path": dirty, "run_id": None}
        elif cov.collection_error(rc, "\n".join(lines)):
            cause = ltt.ZERO_RUN_COLLECTION
        else:
            cause = ltt.ZERO_RUN_PROCESS_ERROR
    result[ltt.ZERO_RUN_CAUSE_KEY] = cause
    result["status"] = "error"
    # Names where pytest ran: interpreter and process cwd, no spawn.
    result["interpreter"], result["cwd"] = (_RAN_PY[0] if _RAN_PY else sys.executable), os.getcwd()
    _stamp_unpinned(result)
    no_module = next((ln.strip() for ln in lines if _IMPORT_FAIL.match(ln.strip())), None)
    if no_module:
        result["import_error_text"] = no_module
    # A mirror leg can collect tests and then deliberately exclude their entire tier.
    if rc == 0 and any(line.startswith("every collected test is in an excluded tier (") for line in lines):
        return
    result["status_after"] = "fail"
    if not result.get("failing_detail"):
        message = f"ran zero tests ({cause})"
        if cause == ZERO_RUN_SELECTOR_ERROR:
            message = f"{message}: {SELECTOR_ERROR_TEXT}"
        found = cov.collection_traceback("\n".join(lines))
        result["failing_detail"] = [
            {"node_id": "test_leg_run", "message": f"{message}\n{found}" if found else message},
        ]


def _mirror_env(env: dict, dest: Path) -> dict:
    """`cov._mirror_env`, keeping the resolved engine root when the mirror carries no `coordinator_core` (a foreign repo)."""
    out = cov._mirror_env(env, dest)
    if not (dest / "coordinator_core").is_dir():
        out[pyresolve.ENGINE_ROOT_ENV] = env[pyresolve.ENGINE_ROOT_ENV]
    return out


def _next_junit(holder: Path) -> Path:
    """The run-scratch JUnit XML path for the next pytest invocation under `holder` (one file per phase)."""
    return holder / f"junit-{len(list(holder.glob('junit-*.xml')))}.xml"


def junit_failing_ids(holder: Path, dest: Path) -> list[str]:
    """Node ids of every failed or errored testcase in the `junit-*.xml` files under `holder`, as
    `path::Class::name` resolved against `dest`; `[]` when none parses. Ids are first-seen order, deduped.
    A classname's longest dotted prefix naming a `.py` file under `dest` is the module; the rest are classes."""
    import xml.etree.ElementTree as ET

    found: dict[str, None] = {}
    for xml_file in sorted(holder.glob("junit-*.xml")):
        try:
            tree = ET.parse(xml_file)
        except (OSError, ET.ParseError):
            continue
        for case in tree.iter("testcase"):
            if case.find("failure") is None and case.find("error") is None:
                continue
            parts = (case.get("classname") or "").split(".") if case.get("classname") else []
            name = case.get("name") or ""
            module = next((len(parts) - n for n in range(len(parts)) if (dest / "/".join(parts[:len(parts) - n])).with_suffix(".py").is_file()), None)
            if module is not None and name:
                found.setdefault("::".join(["/".join(parts[:module]) + ".py", *parts[module:], name]))
    return list(found)


def junit_failure_messages(holder: Path, dest: Path) -> dict[str, str]:
    """`{node id: first non-empty line of its junit failure/error message or text}` for every failed or errored
    testcase under `holder`, ids shaped as `junit_failing_ids` shapes them; `{}` when none parses."""
    import xml.etree.ElementTree as ET

    found: dict[str, str] = {}
    for xml_file in sorted(holder.glob("junit-*.xml")):
        try:
            tree = ET.parse(xml_file)
        except (OSError, ET.ParseError):
            continue
        for case in tree.iter("testcase"):
            failure = case.find("failure")
            node = failure if failure is not None else case.find("error")
            if node is None:
                continue
            parts = (case.get("classname") or "").split(".") if case.get("classname") else []
            name = case.get("name") or ""
            module = next((len(parts) - n for n in range(len(parts)) if (dest / "/".join(parts[:len(parts) - n])).with_suffix(".py").is_file()), None)
            if module is None or not name:
                continue
            text = node.get("message") or node.text or ""
            line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            if line:
                found.setdefault("::".join(["/".join(parts[:module]) + ".py", *parts[module:], name]), line[:300])
    return found


def _with_junit(ids: Sequence[str], holder: Path, dest: Path) -> list[str]:
    """`ids` (from pytest's `-rA` text) followed by the JUnit-only failures: a run whose output carried no
    summary lines still names its reds."""
    merged = dict.fromkeys(ids)
    merged.update(dict.fromkeys(junit_failing_ids(holder, dest)))
    return list(merged)


INCOMPLETE_IDS = "incomplete evidence: failing ids unavailable"


def ids_unrecoverable(returncode: object, ids: Sequence[str], not_a_test: Sequence[str]) -> bool:
    """True for a pytest exit 1 that named no failing id of any kind: graded `INCOMPLETE_IDS`, never a pass."""
    return returncode == 1 and not ids and not not_a_test


def _argv(root: Path, dest: Path, basetemp: Path, targets: Sequence[str], named: bool = False) -> list:
    """The clone leg's pytest argv with `targets` moved to `basetemp.parent/ids.txt` (the per-run holder, removed
    with the run): `_IDS_RUNNER` takes the flags `cov._pytest_argv` built and reads the ids from that file.
    `named`: the targets are ones the run handed to the leg, so an empty `-m` overrides the tier and the repo's
    own marker expression; the importer tripwires the leg adds itself keep both."""
    argv = cov._pytest_argv(root, dest, basetemp, targets, "" if named else None,
                            python=_RAN_PY[0] if _RAN_PY else None)
    _RAN_PY[:] = [argv[0]]
    argv.insert(argv.index("--rootdir"), "--continue-on-collection-errors")
    argv.insert(argv.index("--rootdir"), "-rap")
    for flag in reversed(_timeout_flags(argv[0])):
        argv.insert(argv.index("--rootdir"), flag)
    argv.insert(argv.index("--rootdir"), f"--junitxml={_next_junit(basetemp.parent)}")
    flags = argv[3:len(argv) - len(targets)]
    id_file = _write_ids(basetemp.parent, targets)
    return [argv[0], "-c", _IDS_RUNNER, str(id_file), *(flags if named else _drop_empty_marker(flags))]


def _run_phased(root: Path, dest: Path, basetemp: Path, picked: Sequence[str], importers: Sequence[str],
                env: dict, left) -> tuple[subprocess.CompletedProcess, bool]:
    """(result, importer_overrun). The diff-named and handed targets run first, bounded to `left()` less a reserve of
    `min(TRIPWIRE_BUDGET_S, left() / 4)` held back for the importer tripwires, which run second under the remaining
    deadline; an overrun there keeps the first phase's results instead of zeroing the leg. A first-phase timeout
    raises `subprocess.TimeoutExpired`."""
    imp = set(importers)
    first = [t for t in picked if t.split("::", 1)[0] not in imp]
    second = [t for t in picked if t.split("::", 1)[0] in imp]
    if not first or not second:
        argv = _argv(root, dest, basetemp, picked, named=bool(first))
        return cov._tier_empty_as_green(cov._run_pytest_retrying(argv, dest, env)), False
    reserve = min(TRIPWIRE_BUDGET_S, left() / 4)
    # trap: `cov._run` ignores `timeout` whenever `stall_s` is set, so the bounded first phase runs without the stall watch.
    one = cov._tier_empty_as_green(cov._run(_argv(root, dest, basetemp, first, named=True), dest, max(1, int(left() - reserve)), env=env))
    if left() <= 0:
        return one, True
    try:
        two = cov._tier_empty_as_green(cov._run(_argv(root, dest, basetemp, second), dest, max(1, int(left())), env=env))
    except subprocess.TimeoutExpired:
        return one, True
    rcs = [one.returncode, two.returncode]
    rc = next((r for r in rcs if r not in (0, 5)), 0 if 0 in rcs else 5)
    counts = {w: 0 for w in ("passed", "failed", "xfailed", "xpassed")}
    for p in (one, two):
        for n, w in _COUNT.findall(_summary_line(p.stdout)):
            counts[w] += int(n)
    merged = ", ".join(f"{n} {w}" for w, n in counts.items() if n) + " in 0s"
    return subprocess.CompletedProcess(one.args, rc, one.stdout + two.stdout + "\n" + merged + "\n", one.stderr + two.stderr), False


def _summary_line(stdout: str) -> str:
    for raw in reversed(stdout.splitlines()):
        if _SUMMARY_TAIL.search(raw):
            return raw
    return ""


def _node_measurement(targets: list[str], rc: int, stdout: str, prefixes: Sequence[str]) -> Optional[dict]:
    """Outcome evidence from one actual pytest invocation, before phase summaries are merged."""
    if len(targets) != 1 or "::" not in targets[0] or len(_RAW) != 1:
        return None
    summary = _summary_line(stdout).strip("= ")
    match = re.fullmatch(r"(\d+ \w+(?:, \d+ \w+)*) in \d+(?:\.\d+)?s(?: \(\d+:[0-5]\d:[0-5]\d\))?", summary)
    if not match:
        return None
    counts = dict.fromkeys(("passed", "failed", "xfailed", "xpassed", "skipped", "errors", "deselected"), 0)
    for n, word in re.findall(r"(\d+) (\w+)", match[1]):
        if word in ("warning", "warnings"):
            continue
        word = "errors" if word == "error" else word
        if word not in counts or counts[word]:
            return None
        counts[word] = int(n)
    tail = stdout.rpartition(_SUMMARY_MARK)[2] if _SUMMARY_MARK in stdout else ""
    prefix = prefixes[0] + "/" if prefixes else ""
    passed = [prefix + line.removeprefix("PASSED ").strip()
              for line in tail.splitlines() if line.startswith("PASSED ")]
    return {"targets": list(targets), "exit_code": rc, "counts": counts, "passed_nodes": passed}


def _can_reconcile_reds(rc: int, lines: Sequence[str]) -> bool:
    if rc not in (0, 1):
        return False
    summary = _summary_line("\n".join(lines))
    return not (re.search(r"\b\d+ errors?\b", summary) and not _COUNT.search(summary))


def _pytest_clock(left: Callable[[], float]) -> Callable[[], float]:
    """The `left` the pytest phases read once mirror prep is done: seconds of the fixed pytest slice, counted from
    now, and `_LEG_DEADLINE` (the gate script's bound) follows it. Prep that ran past its slice raises
    `subprocess.TimeoutExpired`. `left` itself outside `_run_once` (no slices set)."""
    if not _LEG_SLICES:
        return left
    prep_by, pytest_s, prep_s = _LEG_SLICES[0]
    prep_done = time.monotonic()
    if prep_done > prep_by:
        raise subprocess.TimeoutExpired("mirror prep", prep_s)
    deadline = prep_done + pytest_s
    _LEG_DEADLINE[:] = [deadline]
    return lambda: deadline - time.monotonic()


def _clone_leg(targets: list[str], touched: list[str], base_sha: Optional[str], post_rev: str, root: Path,
               left, run_id: Optional[str] = None, hold: Collection[str] = (), drop: Collection[str] = ()) -> dict:
    """The new-red verdict: touched-file tests, `targets` and the direct importers of each touched module run in
    the working tree (`cov.clean_export` yields the live worktree, no copy or clone); the red ids, normalized by
    `failing_ids`, are attributed to base or owner by the verdict. `new_red` is red post-land and not red at base; an unmeasured base excuses nothing.
    A peer's dirty module travels only with its dirty pairs; `hold` paths stay at `post_rev` and `drop` files leave the selection.
    Raises ExportError when the mirror cannot be prepared, TimeoutExpired past the deadline."""
    run_holder = None
    dropped = {p.replace("\\", "/") for p in drop}
    with cov.clean_export(root, "test-leg-run", []) as mroot:
        post = cov._commit_sha(root, post_rev)
        owned, overrides, excluded = _declared_overlay_detail(root, run_id)
        mine = _own_whole_paths(root, run_id)
        foreign_found: dict = {}
        dest = _prepare_live(root, mroot, post, owned, overrides, own=mine, hold=hold, run_id=run_id, foreign_found=foreign_found)
        live = _live_only(root, dest, _map_subproject_targets(targets, root, root)[0], _reviewed_scope(root, run_id))
        if live:
            dest = _prepare_live(root, mroot, post, [*owned, *live], overrides, own=mine, hold=hold, run_id=run_id,
                                 foreign_found=foreign_found)
        rels = [t.replace("\\", "/") for t in touched]
        foreign_found.update(_foreign_untracked_found(root, run_id, rels, [*owned, *mine]))
        rels = [t for t in rels if t not in foreign_found]
        own = [t for t in rels if cov._is_test_path(t) and (dest / t).is_file()]
        targets, ambiguous = _map_subproject_targets(targets, dest, root)
        targets, not_a_test = _split_not_a_test(targets, dest)
        present, absent = _partition(targets, dest)
        seeds = tuple(dict.fromkeys([*present, *own]))
        picked, note = cov._with_importers(dest, seeds, rels, skip=lambda names: _foreign_untracked_found(root, run_id, names, [*owned, *mine]))
        importers = list(picked[len(seeds):])
        try:
            base_rev = cov._commit_sha(root, base_sha) if base_sha else None
        except cov.ExportError:
            base_rev = None
        picked = cov.narrow_touched_tests(root, dest, base_rev, post, picked, rels)
        picked = [p for p in picked if _file_part(p).replace("\\", "/") not in dropped]
        picked = _exact_narrow(picked)
        out: dict = {"importer_targets": importers, "note": note, "new_red": [], "targets_run": list(picked),
                     "not_a_test": not_a_test}
        if excluded:
            out["overlay_excluded"] = excluded
        _stamp_foreign_untracked(out, foreign_found)
        if absent:
            out["missing_targets"] = absent
        if ambiguous:
            out["ambiguous_targets"] = ambiguous
        if not picked:
            out.update(status_after="pass", failing=[], failing_detail=[], pre_existing=[])
            if absent and not present:
                _stamp_all_missing(out, absent)
            else:
                _tally(out, 5, ())
            return out
        left = _pytest_clock(left)
        try:
            run_holder, basetemp, tmp = scoped_pytest.per_run_dirs(root, f"test-leg-{os.getpid()}")
            env = _gate_env(_mirror_env(pyresolve.with_engine_root(scoped_pytest.tmp_env(os.environ, tmp)), dest),
                            root, cwd=dest)
            if left() <= 0:
                raise subprocess.TimeoutExpired("pytest", 0)
            ran, overrun = _run_phased(root, dest, basetemp, picked, importers, env, left)
            text = ran.stdout + ran.stderr
            if overrun:
                out["importer_overrun"] = True
            ids, red_non = _split_not_a_test(_with_junit(cov.failing_ids(text), basetemp.parent, dest))
            junit_msgs = junit_failure_messages(basetemp.parent, dest)
            not_a_test.extend(n for n in red_non if n not in not_a_test)
            detail = _detail(text, ids, junit_msgs)
            at_base: frozenset = (
                cov._peer_attributed_reds(root, run_id or "", text, tmp) & frozenset(ids) if ids else frozenset()
            )
        finally:
            if run_holder is not None:
                shutil.rmtree(run_holder, ignore_errors=True)
    new_red = [i for i in ids if i not in at_base]
    out.update(failing=ids, pre_existing=[i for i in ids if i in at_base], new_red=new_red,
               failing_detail=[{"node_id": i, "message": detail[i]} for i in ids], not_a_test=not_a_test)
    leaks = _temp_leaks(text) if ran.returncode == 1 and not ids else []
    if leaks:
        new_red = _stamp_leaks(out, leaks)
        out["new_red"] = new_red
    elif ran.returncode not in (0, 1) and not ids and not cov.hygiene_only_exit(ran.returncode, text):
        out["failing_detail"] = [{"node_id": "pytest", "message": _no_id_message(ran.returncode, text)}]
        out["status_after"] = "fail"
    elif ids_unrecoverable(ran.returncode, ids, not_a_test):
        out["failing_detail"] = [{"node_id": "pytest", "message": f"{INCOMPLETE_IDS}: {_no_id_message(ran.returncode, text)}"}]
        out["incomplete_evidence"] = INCOMPLETE_IDS
        out["status_after"] = "fail"
    else:
        out["status_after"] = "fail" if new_red else "pass"
    _tally(out, ran.returncode, text.splitlines(), ran.stderr)
    return out


def _files(nodes: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(_file_part(n) for n in nodes))


def _split_phases(present: list[str], base_sha: Optional[str], head_sha: Optional[str],
                  cwd: str) -> tuple[list[str], list[str]]:
    """(first, second): `second` holds the targets whose file is an importer tripwire of the diff, capped or
    cut (`tripwires` or `tripwires_not_selected`), so the owned-first split holds past the cap; one phase
    (second empty) with no `base_sha`, an unreadable diff, or nothing on either side of the split.
    A pinned run drops a target its exact list does not cover, into `not_run`."""
    present = _exact_narrow(present)
    if not base_sha:
        return list(present), []
    try:
        picked = reverify_scope.select_tests(Path(cwd), base_sha, head_sha or "HEAD")
        tripwires = set(picked.get("tripwires") or ()) | set(picked.get("tripwires_not_selected") or ())
    except ValueError:
        return list(present), []
    second = [t for t in present if _file_part(t) in tripwires]
    first = [t for t in present if _file_part(t) not in tripwires]
    return (first, second) if first and second else (list(present), [])


def _cwd_phase(targets: list[str], cwd: str, left, all_reds: dict, shown: dict,
               red_non: list[str], batch: Optional[dict] = None) -> tuple[int, list[str], list[str], str, str]:
    """One phase in `cwd`: (rc, lines, charged red ids, raw stderr, raw stdout); folds the phase's reds into the
    shared maps. The targets run as sequential legs sized to the cap (`leg_batch`); over-cap files land in
    `batch["slow"]`."""
    _RAW.clear()
    fire, credit = _FIRE.get(), None
    # invariant: a pass that serves files at other bytes neither uses nor records credit, whose digest is the worktree's.
    if fire is not None and _LEG_ROOT and not _BYTES_PLAN.get("served"):
        from coordinator_core.testing import leg_credit

        root = _LEG_ROOT[0]
        py = _RAN_PY[0] if _RAN_PY else _python(root)
        _RAN_PY[:] = [py]
        credit = leg_credit.for_run(root, Path(cwd), fire.run_id, fire.fire,
                                    [py, *_PYTEST, *_ALL_MARKERS, *_timeout_flags(py)])
    try:
        rc, lines, info = leg_batch.run_legs(targets, cwd, _pytest, left, TEST_LEG_MINUTES_BUDGET * 60.0,
                                             temp_layout.fleet_temp_root() / "test-leg" / scoped_pytest.new_run_slug(),
                                             credit=credit)
    except leg_batch.LegTimeout as exc:
        if fire is not None:
            fire.add(exc.credit.get("credited", ()))
        raise
    if fire is not None:
        fire.add(info.get("credited", ()))
    stderr, stdout = "\n".join(e for e, _ in _RAW if e), "".join(o for _, o in _RAW)
    if batch is not None:
        batch.setdefault("slow", []).extend(info["slow"])
        batch.setdefault("outcomes", {}).update(info.get("outcomes", {}))
        for key in ("missing", "unchecked"):
            batch.setdefault(key, []).extend(info.get(key, ()))
    found = _reds(lines)
    kept, non = _split_not_a_test(list(found))
    red_non.extend(non)
    all_reds.update({n: found[n] for n in kept})
    shown.update(_detail("\n".join(lines), kept))
    return rc, lines, kept, stderr, stdout


def _rootdir_groups(targets: Sequence[str], tree: Path) -> dict[Path, list[str]]:
    """`targets` grouped by pytest rootdir under `tree`; one `tree` group (the targets untouched) when an
    option-shaped target is present, since an option has no rootdir of its own."""
    if any(t.startswith("-") for t in targets):
        return {tree: list(targets)}
    return tpr.group_by_rootdir(tree, targets)


def _repo_node_id(node: str, group: Path, tree: Path) -> str:
    """`node` repo-relative. Trap: a reporter nodeid is relative to pytest's rootdir, which can sit above the
    group directory the run started in (a `conftest.py` there, the ini higher up)."""
    path = node.split("::", 1)[0]
    inside = (d for d in (group, *group.parents) if d == tree or tree in d.parents)
    base = next((d for d in inside if (d / path).is_file()), group)
    return node if base == tree else f"{base.relative_to(tree).as_posix()}/{node}"


def _rooted_phase(targets: list[str], run_cwd: str, left, all_reds: dict, shown: dict,
                  red_non: list[str], batch: Optional[dict] = None,
                  ran_in: Optional[list[str]] = None) -> tuple[int, list[str], list[str], str, str]:
    """`_cwd_phase` per pytest rootdir: each group runs from its rootdir with targets relative to it, and its
    red ids come back repo-relative. A single repo-root group is `_cwd_phase` itself. `ran_in` collects the
    repo-relative rootdir of every subproject group that ran."""
    tree = Path(run_cwd)
    groups = _rootdir_groups(targets, tree)
    if set(groups) <= {tree}:
        return _cwd_phase(targets, run_cwd, left, all_reds, shown, red_non, batch)
    merged: Optional[tuple[int, list[str]]] = None
    reds: list[str] = []
    errs: list[str] = []
    outs: list[str] = []
    for rootdir, rel_targets in groups.items():
        prefix = "" if rootdir == tree else rootdir.relative_to(tree).as_posix() + "/"
        if prefix and ran_in is not None:
            ran_in.append(prefix.rstrip("/"))
        g_reds: dict[str, str] = {}
        g_shown: dict[str, str] = {}
        g_non: list[str] = []
        g_batch: dict = {}
        rc, lines, kept, stderr, stdout = _cwd_phase(rel_targets, str(rootdir), left, g_reds, g_shown, g_non, g_batch)
        if batch is not None:
            batch.setdefault("slow", []).extend(g_batch.get("slow", []))
            for key in ("missing", "unchecked"):
                batch.setdefault(key, []).extend(prefix + n for n in g_batch.get(key, ()))
            batch.setdefault("outcomes", {}).update(
                {_repo_node_id(n, rootdir, tree): v for n, v in g_batch.get("outcomes", {}).items()})
        all_reds.update({prefix + n: v for n, v in g_reds.items()})
        shown.update({prefix + n: v for n, v in g_shown.items()})
        red_non.extend(prefix + n for n in g_non)
        reds.extend(prefix + n for n in kept)
        errs.append(stderr)
        outs.append(stdout)
        merged = (rc, lines) if merged is None else _merge_phases(merged[0], merged[1], rc, lines)
    assert merged is not None
    return merged[0], merged[1], reds, "\n".join(filter(None, errs)), "".join(outs)


def _merge_phases(rc1: int, lines1: list[str], rc2: int, lines2: list[str]) -> tuple[int, list[str]]:
    """The two phases as one run: first non-green exit, and a summary line carrying the summed counts."""
    rcs = [rc1, rc2]
    rc = next((r for r in rcs if r not in (0, 5)), 0 if 0 in rcs else 5)
    counts = {"passed": 0, "failed": 0, "xfailed": 0, "xpassed": 0}
    for lines in (lines1, lines2):
        for n, word in _COUNT.findall(_summary_line("\n".join(lines))):
            counts[word] += int(n)
    return rc, [*lines1, *lines2, ", ".join(f"{n} {w}" for w, n in counts.items() if n or w in ("passed", "failed")) + " in 0s"]


def _current_head(base_sha: str, cwd: str) -> Optional[str]:
    """Resolved HEAD of `cwd` when it differs from resolved `base_sha`; None otherwise or when unresolvable."""
    try:
        head = cov._commit_sha(Path(cwd), "HEAD")
    except cov.ExportError:
        return None
    return head if head != reverify_base_measure._resolve(base_sha, cwd) else None


DISJOINT_CATEGORIES = ("pre_existing", "passed_at_base", "foreign", "sibling_owned", "overlay_only")
REVISION_MISMATCH = "incomplete evidence: revision mismatch"


def assert_disjoint(result: dict) -> None:
    """Raise ValueError naming a node id that sits in two of `DISJOINT_CATEGORIES` of `result`."""
    seen: dict[str, str] = {}
    for category in DISJOINT_CATEGORIES:
        for node in result.get(category) or ():
            if seen.setdefault(node, category) != category:
                raise ValueError(f"receipt node {node!r} is in both {seen[node]} and {category}")


def seal_receipt(result: dict, *, measured_rev: Optional[str], actual_head: Optional[str]) -> dict:
    """Grade `result` only at the measured head. A differing `actual_head` stamps `REVISION_MISMATCH` naming
    both revisions and grades nothing; without a measured rev the receipt is left as built. Otherwise a failing node that passed at base moves out of
    `pre_existing` into `run_caused` (and `new_red`), and the categories must then be disjoint (raises)."""
    if measured_rev and actual_head and measured_rev != actual_head:
        result.update(status_after="fail", incomplete_evidence=REVISION_MISMATCH, pre_existing=[], run_caused=[])
        result["failing_detail"] = [*result.get("failing_detail", []), {
            "node_id": "test_leg_run",
            "message": f"{REVISION_MISMATCH}: ran at {actual_head}, measured rev {measured_rev}"}]
        return result
    if not (measured_rev and actual_head):
        return result
    green_at_base = set(result.get("passed_at_base") or ())
    caused = [n for n in result.get("failing") or () if n in green_at_base]
    if caused:
        result["run_caused"] = caused
        result["pre_existing"] = [n for n in result.get("pre_existing") or () if n not in caused]
        result["new_red"] = list(dict.fromkeys([*(result.get("new_red") or ()), *caused]))
        result["passed_at_base"] = [n for n in result.get("passed_at_base") or () if n not in caused]
    assert_disjoint(result)
    return result


RETRY_DELAY_S = 4.0


def _settle(result: dict, reds: list[str], cwd: str, base_sha: Optional[str], head_sha: Optional[str],
            base_export_out: Optional[str], left, exported: dict, run_cwd: Optional[str] = None) -> None:
    """Rerun `reds` alone (in `run_cwd`, default `cwd`) and measure them at `base_sha` from `cwd`, folding into
    `result`; `exported` accumulates the measures so the base export file always holds every phase settled so
    far. Raises TimeoutExpired."""
    if not reds:
        return
    t0 = time.monotonic()
    rc, lines = _pytest(list(reds), run_cwd or cwd, left())
    again = _reds(lines)
    attempts = [{"attempt": 1, "nodes": list(reds), "failing": sorted(again), "exit_code": rc,
                 "elapsed_s": round(time.monotonic() - t0, 3)}]
    if rc in (0, 1):
        result["passed_alone"].extend(n for n in reds if n not in again)
    stuck = [n for n in reds if n in again] if rc in (0, 1) else []
    if stuck and left() > RETRY_DELAY_S:
        time.sleep(RETRY_DELAY_S)
        t1 = time.monotonic()
        rc2, lines2 = _pytest(stuck, run_cwd or cwd, left())
        again2 = _reds(lines2)
        attempts.append({"attempt": 2, "nodes": stuck, "failing": sorted(again2), "exit_code": rc2,
                         "delay_s": RETRY_DELAY_S, "elapsed_s": round(time.monotonic() - t1, 3)})
        if rc2 in (0, 1):
            result["passed_alone"].extend(n for n in stuck if n not in again2)
    result.setdefault("retry_attempts", []).extend(attempts)
    if not base_sha:
        return
    measured = reverify_base_measure.measure(base_sha, head_sha or _current_head(base_sha, cwd), list(reds), cwd,
                                             max(left(), 0.0))
    if measured["export"] == "timeout":
        raise subprocess.TimeoutExpired("baseline_export", 0)
    result["pre_existing"].extend(measured["red"])
    result["passed_at_base"].extend(measured["passed_at_base"])
    if measured["export"] != "ok" or measured["runner_exit"] not in (0, 1, 4):
        unverified = result.setdefault("unverified_at_base", [])
        unverified.extend(n for n in reds if n not in unverified)
    if base_export_out:
        exported.update(export=measured["export"], runner_exit=measured["runner_exit"],
                        red=[*exported.get("red", []), *measured["red"]],
                        passed_at_base=[*exported.get("passed_at_base", []), *measured["passed_at_base"]])
        reverify_base_measure.write_export(exported, Path(base_export_out))


def _own_whole_paths(root: Path, run_id: Optional[str]) -> frozenset[str]:
    """The run's recorded write set minus every path a live peer run also declared: the paths the mirror carries
    at the run's whole worktree bytes, so no foreign hunk of theirs is withheld from it. A path a peer shares
    is excluded (its foreign hunks stay out of the mirror). Spawn-free; empty with no `run_id` or an unreadable record."""
    if not run_id:
        return frozenset()
    try:
        from coordinator_core.ops.dispatch_emit import review_edits

        sibling = {review_edits.norm(p) for p in review_edits.live_sibling_declared(root, run_id)}
        return frozenset(p for p in map(review_edits.norm, cov._own_write_set(root, run_id)) if p not in sibling)
    except Exception as exc:  # noqa: BLE001 -- an unknown own set attributes as before
        print(f"own-whole-paths unreadable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return frozenset()


def _name_foreign_dependency(result: dict, root: Path, own: "Collection[str] | Callable[[], Collection[str]]" = ()) -> None:
    """A zero-run whose ImportError names a symbol defined only in a dirty (uncommitted) worktree file is a
    peer's uncommitted code under this run's committed hunk, not a test failure: restamps the
    `uncommitted-foreign-dependency` cause with `import_error.{symbol,module,source_path}`. Any other
    zero-run keeps its cause. `own` are the run's own whole-overlaid paths (`_own_whole_paths`): a file the
    mirror carries at the run's bytes is never the foreign source. An untracked module file at the imported
    module's path counts as dirty (one index read). Advisory: a git or read failure leaves the verdict as tallied."""
    missing = result.pop(_MISSING_KEY, None)
    if not missing or result.get("tests_run"):
        return
    symbol, module = missing
    defn = re.compile(rf"^\s*(?:async\s+def|def|class)\s+{re.escape(symbol)}(?!\w)|^{re.escape(symbol)}\s*[:=]", re.M)
    try:
        out = subprocess.run(["git", "-C", str(root), "diff", "--name-only", "HEAD", "--", "*.py"],
                             capture_output=True, text=True, timeout=10,
                             **no_console_creationflags()).stdout
        mod = module.replace(".", "/")
        found = [p for p in out.splitlines() if p.endswith(".py")]
        from coordinator_core.ops.dispatch_emit import test_reach

        tracked = test_reach._tracked(root)
        found += [p for p in (mod + ".py", mod + "/__init__.py")
                  if p not in found and p not in tracked and (root / p).is_file()]
        skip = {p.replace("\\", "/") for p in (own() if callable(own) else own)}
        dirty = sorted((p for p in found if p.replace("\\", "/") not in skip),
                       key=lambda p: not (p == mod + ".py" or p == mod + "/__init__.py"))
        source = next((p for p in dirty[:50] if defn.search((root / p).read_text(encoding="utf-8", errors="replace"))), None)
    except (subprocess.SubprocessError, OSError):
        return
    if source is None:
        return
    result[ltt.ZERO_RUN_CAUSE_KEY] = ltt.ZERO_RUN_FOREIGN_DEPENDENCY
    result["failing"] = []
    if "new_red" in result:
        result["new_red"] = []
    result[IMPORT_ERROR_KEY] = {"path": source, "run_id": None, "symbol": symbol, "module": module,
                                "source_path": source}
    result["failing_detail"] = [{"node_id": "test_leg_run", "message":
                                 f"ran zero tests (uncommitted-foreign-dependency): '{symbol}' is imported from "
                                 f"'{module}' but defined only in uncommitted {source}"}]


_PEER_MODULE_NAMED = re.compile(r"No module named '([\w.]+)'|cannot import name \S+ from '([\w.]+)'")


def _peer_module_hit(text: str, held: Collection[str]) -> tuple[str, str]:
    """(path, line) of the first line of `text` naming a module whose `a/b.py` or `a/b/__init__.py` is in `held`; ("", "") when none."""
    for line in text.splitlines():
        for found in _PEER_MODULE_NAMED.finditer(line):
            base = (found.group(1) or found.group(2)).replace(".", "/")
            for cand in (base + ".py", base + "/__init__.py"):
                if cand in held:
                    return cand, line.strip()
    return "", ""


def _name_peer_untracked_dependency(result: dict) -> None:
    """A red whose import names a module a live peer holds untracked (`foreign_untracked`), raised by a test file
    this run overlaid, is the peer's uncommitted module missing from the clean mirror, not a failure of the run: the
    matched ids leave `failing`/`new_red`/`failing_detail` and are recorded in `peer_untracked_dependency`. When
    every remaining red matched (tests run or not) the receipt carries `zero_run_cause` co-tenant-wait and
    `co_tenant` {owner, owners, module, importer, collection_error}; an unmatched red leaves no cause, so it still
    halts. A message with no module name falls back to the `ERROR collecting` section of the leg's raw output."""
    held = {p.replace("\\", "/"): p for p in result.get("foreign_untracked") or ()}
    owners = {k.replace("\\", "/"): v for k, v in (result.get("foreign_untracked_owners") or {}).items()}
    overlaid = {p.replace("\\", "/") for p in (result.get("own_tree") or {}).get("overlaid", [])}
    if not held or not overlaid:
        return
    messages = {d.get("node_id"): d.get("message") or "" for d in result.get("failing_detail") or ()}
    raw = "".join(out or "" for _, out in _RAW)
    reds = list(result.get("new_red") if "new_red" in result else result.get("failing") or ())
    matched: list[dict] = []
    for node in reds:
        importer = _file_part(node).replace("\\", "/")
        if importer not in overlaid:
            continue
        mod, line = _peer_module_hit(messages.get(node, ""), held)
        if not mod:
            err = _collection_error(raw, importer)
            mod, line = _peer_module_hit(err, held)
        owner = owners.get(mod)
        if mod and owner:
            matched.append({"node": node, "path": importer, "module": mod, "owner_run": owner, "error": line})
    if not matched:
        return
    gone = {m["node"] for m in matched}
    rows = [{k: m[k] for k in ("path", "module", "owner_run")} for m in matched]
    result["peer_untracked_dependency"] = [*result.get("peer_untracked_dependency", ()), *rows]
    result["failing"] = [i for i in result.get("failing") or () if i not in gone]
    if "new_red" in result:
        result["new_red"] = [i for i in result["new_red"] if i not in gone]
    result["failing_detail"] = [d for d in result.get("failing_detail") or () if d.get("node_id") not in gone]
    if [i for i in reds if i not in gone]:
        return
    first = min(matched, key=lambda m: (m["owner_run"], m["node"]))
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    result[ltt.ZERO_RUN_CAUSE_KEY] = co_tenant_owner.PARKED
    result["co_tenant"] = {"owner": first["owner_run"], "owners": sorted({m["owner_run"] for m in matched}),
                           "module": first["module"], "importer": first["path"], "collection_error": first["error"]}
    result["status"] = "error"
    result.pop(_MISSING_KEY, None)


def _imports_from_overlaid_target(result: dict, targets: Sequence[str]) -> bool:
    """True when a target file the mirror overlaid from the run's own uncommitted bytes is what failed to import:
    its missing name can live only in a peer's uncommitted worktree code. A committed importer failing in the mirror
    is a committed break, never a peer's dirt."""
    overlaid = {p.replace("\\", "/") for p in (result.get("own_tree") or {}).get("overlaid", [])}
    return any(t.split("::", 1)[0].replace("\\", "/") in overlaid for t in targets)


def _own_import_error(result: dict, root: Path) -> None:
    """Fill `import_error.run_id` with the newest run record under `state/warp` whose touched-blobs entry
    for the dirty path holds the worktree's current blob; None (unowned) when no record claims it."""
    err = result.get(IMPORT_ERROR_KEY)
    if not isinstance(err, dict) or not err.get("path"):
        return
    from coordinator_core.ops.dispatch_emit import kept_work, stranded_sibling

    try:
        blob = kept_work.fingerprint(root, err["path"])
        if blob is None:
            return
        owners = [(mtime, run_id) for run_id, _dir, mtime, rec in stranded_sibling.read_records(root / "state" / "warp")
                  if (rec.get(err["path"]) or {}).get("run") == blob]
    except Exception:  # noqa: BLE001 -- ownership is advisory; the leg's verdict never fails on it
        return
    if owners:
        err["run_id"] = max(owners)[1]


def _run_blob_paths(root: Path, exclude: str, run_id: Optional[str] = None,
                    remeasured: Optional[list[str]] = None) -> list[str]:
    """Paths a run record under `state/warp` lists, `exclude` left out. With `run_id` only that run's record
    counts, so a peer run's uncommitted blob never reaches the leg: every path it lists whose file exists is kept
    at its worktree bytes (a path whose recorded blob equals its base is no edit of the run's and stays out), and
    `remeasured` (when given) receives those whose bytes are no longer the recorded blob. Without `run_id` a path is kept only while its bytes are still a recorded blob."""
    from coordinator_core.ops.dispatch_emit import kept_work, stranded_sibling

    owned: dict[str, None] = {}
    for rid, _dir, _mtime, rec in stranded_sibling.read_records(root / "state" / "warp"):
        if run_id is not None and rid != run_id:
            continue
        for path, entry in rec.items():
            if path == exclude or not entry.get("run") or (run_id is not None and entry["run"] == entry.get("base")):
                continue
            now = kept_work.fingerprint(root, path)
            if run_id is None:
                if now == entry["run"]:
                    owned[path] = None
            elif (root / path).is_file():
                owned[path] = None
                if now != entry["run"] and remeasured is not None and path not in remeasured:
                    remeasured.append(path)
    return list(owned)


def _foreign_aware_clone(result: dict, targets: list[str], touched: list[str], base_sha: Optional[str],
                         post_rev: str, root: Path, left: Callable[[], float], decl: Optional[str]) -> None:
    """Fold `_clone_leg`'s verdict into `result`. A `ForeignSplitError` on a peer's module (outside the run's own
    whole paths) whose importer is also a peer's holds that module at `post_rev`, drops the importer from the
    selection and retries once (`foreign_dropped`); a peer's module under the run's own importer, or a second split,
    stamps `uncommitted-foreign-dependency` with `foreign_split.peer_path`. Any other ExportError propagates."""
    own = {p.replace("\\", "/") for p in _own_whole_paths(root, decl)}
    hold: list[str] = []
    drop: list[str] = []
    for attempt in (0, 1):
        try:
            out = _clone_leg(targets, touched, base_sha, post_rev, root, left, decl,
                             hold=tuple(hold), drop=tuple(drop))
        except cov.ForeignSplitError as exc:
            importer, target = exc.importer.replace("\\", "/"), exc.target.replace("\\", "/")
            if target in own:
                raise
            if attempt == 0 and importer not in own:
                hold.append(target)
                drop.append(importer)
                continue
            summary = (f"ran zero tests (uncommitted-foreign-dependency): {importer} needs names {', '.join(exc.missing)} "
                       f"that uncommitted {target} no longer defines")
            result.update(summary=summary, failing_detail=[{"node_id": "test_leg_run", "message": summary}],
                          new_red=[], failing=[], foreign_split={"importer": importer, "target": target,
                                                                 "peer_path": target})
            _tally(result, 2, ())
            result[ltt.ZERO_RUN_CAUSE_KEY] = ltt.ZERO_RUN_FOREIGN_DEPENDENCY
            return
        if drop:
            out["foreign_dropped"] = list(drop)
        result.update(out)
        return


def _own_tree(stack: contextlib.ExitStack, root: Path, head_sha: Optional[str], result: dict,
              run_id: Optional[str] = None, measured: bool = False,
              targets: Sequence[str] = (), declared_run: Optional[str] = None,
              left: Optional[Callable[[], float]] = None, in_place: bool = False) -> str:
    """The directory the no-touched leg runs pytest in: always `root`, the live worktree on the current branch (no
    copy, clone or overlay). A non-git `root` is refused for a measured test. A peer's uncommitted edit in the
    worktree is attributed to its owner by the verdict, never excluded by copying. `own_tree` records the commit."""
    if not (root / ".git").exists():
        if measured:
            raise OSError("measured test requires a Git repository")
        return str(root)
    if in_place and not measured:
        result["own_tree_skipped"] = "rerun in place"
        return str(root)
    try:
        sha = cov._commit_sha(root, head_sha or "HEAD")
        if not measured:
            _stamp_foreign_untracked(result, _foreign_untracked_found(root, declared_run, [*targets], []))
    except (cov.ExportError, OSError, ValueError, subprocess.SubprocessError) as exc:
        if measured:
            raise OSError(f"{MEASURED_TREE_UNAVAILABLE}: {exc}") from exc
        result["own_tree_skipped"] = f"{type(exc).__name__}: {exc}"[:300]
        return str(root)
    result["own_tree"] = {"at": sha, "overlaid": []} if measured else {"at": sha, "overlaid": [], "remeasured": []}
    return str(root)


def _stamp_slow(result: dict, slow: list[dict]) -> None:
    """Name the over-cap files the plan excluded: typed test_infra, never a pass; the test owner splits them."""
    result["slow_targets"] = slow
    result["unrun_targets"] = [s["file"] for s in slow]
    result["leg_type"] = "test_infra"
    result["status_after"] = "fail"
    if result.get("status") == "pass":
        result["status"] = "error"
    result["failing_detail"] = [
        *result["failing_detail"],
        *({"node_id": s["file"], "message": f"slow target: {s['seconds']:g}s alone exceeds the "
           f"{TEST_LEG_MINUTES_BUDGET * 60}s leg cap; split it (test_infra)"} for s in slow)]


LEG_INFRA_FAULT_KEY = "leg_infra_fault"


def _foreign_dirt_reaches(root: Path, overlaid: Sequence[str], nodes: Sequence[str]) -> bool:
    """True when uncommitted Python outside `overlaid` is, or is imported by, a file of `nodes`: the live tree then
    differs from the export by more than the run's own paths, so a pass in place proves nothing."""
    from coordinator_core.ops.dispatch_emit.worktree_snapshot import changed_python_paths

    owned = {p.replace("\\", "/") for p in overlaid}
    files = list(dict.fromkeys(_file_part(n) for n in nodes))
    try:
        changed = {p.replace("\\", "/") for p in (changed_python_paths(root) or ())}
    except Exception:  # noqa: BLE001 -- an unreadable worktree cannot vouch for an in-place pass
        return True
    return any(f in changed and f not in owned for f in files) or bool(_dirty_closure(root, [*owned, *files]))


def _recheck_in_place(result: dict, root: Path, run_id: Optional[str], declared_run: Optional[str],
                      remaining: float) -> None:
    """Rerun once in the live `root` (no mirror, no base measure) the reds still failing after `_settle`; an id that
    passes there failed only in the exported tree, so it moves from `failing` to `leg_infra_fault`. Nothing moves
    when the rerun spent the budget, exited outside pytest's pass/fail codes or collected no test."""
    suspects = [n for n in result["failing"] if n not in result["passed_alone"]]
    if not suspects or remaining <= 0 or _foreign_dirt_reaches(root, result["own_tree"]["overlaid"], suspects):
        return
    again = _run_once(suspects, base_sha=None, head_sha=None, base_export_out=None, budget_s=remaining, cwd=str(root),
                      run_id=run_id, declared_run=declared_run, in_place=True)
    if again.get("over_budget") or not again.get("tests_run") or again.get("pytest_exit_code") not in (0, 1):
        return
    still = set(again.get("failing") or ())
    infra = [n for n in suspects if n not in still]
    if not infra:
        return
    result[LEG_INFRA_FAULT_KEY] = infra
    result["failing"] = [n for n in result["failing"] if n not in infra]
    result["failing_detail"] = [d for d in result["failing_detail"] if d.get("node_id") not in infra]


def _fault_messageless(result: dict) -> None:
    """A mirror red that carries no failure message names nothing a fix leg can act on (a collection or import
    failure in the exported tree reports per node, blank): it moves from `failing` to `leg_infra_fault`."""
    blank = [d["node_id"] for d in result["failing_detail"]
             if d.get("node_id") in result["failing"] and not (d.get("message") or "").strip()]
    if not blank:
        return
    result[LEG_INFRA_FAULT_KEY] = list(dict.fromkeys([*result.get(LEG_INFRA_FAULT_KEY, ()), *blank]))
    result["failing"] = [n for n in result["failing"] if n not in blank]
    result["failing_detail"] = [d for d in result["failing_detail"] if d.get("node_id") not in blank]


def _stamp_leg_infra(result: dict) -> None:
    """A leg with `leg_infra_fault` is `test_infra`, never a pass: `status_after` fails, and `status` reads
    `error` once no real red is left."""
    if not result.get(LEG_INFRA_FAULT_KEY):
        return
    result["leg_type"] = "test_infra"
    result["status_after"] = "fail"
    if not result["failing"] or result.get("status") == "pass":
        result["status"] = "error"


_RETRY_ZERO_CAUSES = (ltt.ZERO_RUN_EMPTY, ltt.ZERO_RUN_COLLECTION, ltt.ZERO_RUN_PROCESS_ERROR, ZERO_RUN_SELECTOR_ERROR,
                      ltt.ZERO_RUN_CAP_HIT, ltt.ZERO_RUN_PACK_READ_STALL)
_EXCLUDED_TIER_MARK = "every collected test is in an excluded tier ("
LEG_RETRIED_KEY = "leg_retried"
EXPORT_FAILED_KEY = "export_failed"
MEASURED_TREE_UNAVAILABLE = "measured test tree unavailable"
EXPORT_RETRY_CAUSE = "export-failed"


def _export_retryable(result: dict) -> bool:
    """True when the leg ended zero-tests because its clean export failed (stamped `export_failed`), so a
    re-export inside the remaining budget could still answer. An export cut at the pre-pytest deadline left its worker
    thread running on the mirror root, so it is never re-exported."""
    return (bool(result.get(EXPORT_FAILED_KEY)) and not result.get("tests_run") and not result.get("over_budget")
            and "export" not in _BOUNDED_PHASES)


def _retry_in_place(result: dict, touched: Sequence[str], measured: bool) -> bool:
    """True when `result` is a leg whose pytest ran and collected zero tests (an empty selection, a collection
    failure or a process error with no failing id) and a rerun in the live tree could still answer. A touched
    leg (its mirror verdict has no `pytest_phases`) is rerun only on `import-error`; a touched empty selection stands."""
    if measured or result.get("over_budget") or result.get("tests_run") or result.get("failing"):
        return False
    cause = result.get(ltt.ZERO_RUN_CAUSE_KEY)
    if touched:
        return cause == ltt.ZERO_RUN_IMPORT_ERROR
    if cause not in _RETRY_ZERO_CAUSES:
        return False
    if cause == ltt.ZERO_RUN_CAP_HIT:
        return True
    if "pytest_phases" not in result:
        return False
    return not any(_EXCLUDED_TIER_MARK in (p.get("stdout") or "") for p in result["pytest_phases"])


#: The `failing_detail` node id a leg-level failure (zero run, error path) carries; never a pytest target or red.
SYNTHETIC_LEG_ID = "test_leg_run"
#: Verdict key naming the manifest-declared test files a zero-selection leg reselected.
RESELECTED_KEY = "reselected_from_manifest"


def _scrub_synthetic(result: dict) -> dict:
    """The leg-level failure id (`SYNTHETIC_LEG_ID`) names no pytest node: it stays in `failing_detail` as the
    message carrier and leaves every red list."""
    for key in ("failing", "new_red", "pre_existing"):
        held = result.get(key)
        if isinstance(held, list) and SYNTHETIC_LEG_ID in held:
            result[key] = [n for n in held if n != SYNTHETIC_LEG_ID]
    return result


def run(targets: list[str], *, base_sha: Optional[str], head_sha: Optional[str],
        base_export_out: Optional[str], budget_s: float, cwd: str, touched: Sequence[str] = (),
        run_id: Optional[str] = None, measured: bool = False, measured_tree: bool = False,
        declared_run: Optional[str] = None, removed: Sequence[str] = (), exact_run: Optional[str] = None) -> dict:
    """The leg verdict of `_run_selected`. With `exact_run`, the run's exact test list governs: a handed target
    it does not cover is `exact-list-drift` (no pytest spawned), importers and tripwires outside it are listed in
    `not_run` and not run, an empty selection reselects only from the list, and a leg that ran zero tests is an
    error. An unreadable pin is an error. Without `exact_run` the verdict is `_run_selected`'s, unchanged."""
    if not exact_run:
        return _run_selected(targets, base_sha=base_sha, head_sha=head_sha, base_export_out=base_export_out,
                             budget_s=budget_s, cwd=cwd, touched=touched, run_id=run_id, measured=measured,
                             measured_tree=measured_tree, declared_run=declared_run, removed=removed)
    pin, refusal = _exact_gate(Path(cwd), exact_run, targets)
    if refusal is not None or pin is None:
        return refusal if refusal is not None else _run_selected(
            targets, base_sha=base_sha, head_sha=head_sha, base_export_out=base_export_out, budget_s=budget_s,
            cwd=cwd, touched=touched, run_id=run_id, measured=measured, measured_tree=measured_tree,
            declared_run=declared_run, removed=removed)
    dropped: list = []
    pin_token, drop_token = _EXACT_PIN.set(pin), _EXACT_NOT_RUN.set(dropped)
    try:
        result = _run_selected(targets, base_sha=base_sha, head_sha=head_sha, base_export_out=base_export_out,
                               budget_s=budget_s, cwd=cwd, touched=touched, run_id=run_id, measured=measured,
                               measured_tree=measured_tree, declared_run=declared_run, removed=removed)
    finally:
        _EXACT_PIN.reset(pin_token)
        _EXACT_NOT_RUN.reset(drop_token)
    if dropped:
        result["not_run"] = [*(result.get("not_run") or []), *_exact_skip_entries(list(dict.fromkeys(dropped)))]
    if not result.get("tests_run") and not result.get("failing") and result.get("status") not in ("fail", "error"):
        result.update(status="error", status_after="error", zero_run_cause=ZERO_RUN_EXACT_EMPTY)
    return result


def _run_selected(targets: list[str], *, base_sha: Optional[str], head_sha: Optional[str],
                  base_export_out: Optional[str], budget_s: float, cwd: str, touched: Sequence[str] = (),
                  run_id: Optional[str] = None, measured: bool = False, measured_tree: bool = False,
                  declared_run: Optional[str] = None, removed: Sequence[str] = ()) -> dict:
    """The leg verdict: `_run_retrying` over `targets` minus the synthetic leg id. A selection that collected zero
    tests reselects once from the run manifest's declared test files; the reselected verdict stands and carries
    `reselected_from_manifest`. The synthetic id never reaches pytest or a red list."""
    started = time.monotonic()
    kwargs = dict(base_sha=base_sha, head_sha=head_sha, base_export_out=base_export_out, cwd=cwd, touched=touched,
                  run_id=run_id, measured=measured, measured_tree=measured_tree, declared_run=declared_run,
                  removed=removed)
    handed = [t for t in targets if t != SYNTHETIC_LEG_ID]
    declared = [t for t in _leg_declared_targets(Path(cwd), run_id) if t != SYNTHETIC_LEG_ID]
    if _EXACT_PIN.get() is not None:
        declared = list(_EXACT_PIN.get())
    reselect = [t for t in declared if t not in handed]
    if not handed and reselect:
        result = _run_retrying(reselect, budget_s=budget_s, **kwargs)
        result[RESELECTED_KEY] = reselect
        return _scrub_synthetic(result)
    result = _run_retrying(handed, budget_s=budget_s, **kwargs)
    gone = _requested_gone(result, Path(cwd))
    if gone:
        result[NOT_FOUND_KEY] = gone
    left = budget_s - (time.monotonic() - started)
    if (reselect and left > 0 and not measured and not measured_tree and not result.get("over_budget")
            and not result.get("tests_run") and not result.get("failing")):
        second = _run_retrying(declared, budget_s=left, **kwargs)
        second[RESELECTED_KEY] = reselect
        if gone:
            second[NOT_FOUND_KEY] = gone
        second["elapsed_s"] = round(time.monotonic() - started, 3)
        second["budget_s"] = budget_s
        return _scrub_synthetic(second)
    return _scrub_synthetic(result)


#: Requested node ids that match no test in the tree: removed, renamed, or in a file that is gone.
NOT_FOUND_KEY = "not_found_targets"
#: Requested node ids this leg could not compare with what was collected (pytest ran with parallel workers).
NOT_FOUND_UNCHECKED_KEY = "not_found_unchecked"


def _requested_gone(result: dict, root: Path) -> list[str]:
    """`NOT_FOUND_KEY` ids of `result` plus its `missing_targets` that are Python node ids of a file the live `root`
    lacks too: a tested tree without a file `root` holds says nothing about its tests."""
    return list(dict.fromkeys([*result.get(NOT_FOUND_KEY, ()), *(
        t for t in result.get("missing_targets", ())
        if "::" in t and _file_part(t).endswith(".py") and not (root / _file_part(t)).exists())]))


def _fold_not_found(result: dict, *, measured: bool, touched: Sequence[str]) -> bool:
    """Name every requested id that no longer exists in `failing`, so a removed or renamed red never reads as
    fixed. True when it added one. A `measured` leg only records them: its targets come from the plan, where a
    renamed test is no failure. An over-budget leg is not graded."""
    gone = [n for n in result.get(NOT_FOUND_KEY, ()) if n not in (result.get("failing") or ())]
    if not gone or measured or touched or result.get("over_budget"):
        return False
    result["failing"] = [*(result.get("failing") or ()), *gone]
    result["failing_detail"] = [*(result.get("failing_detail") or ()),
                                *({"node_id": n, "message": f"ERROR: not found: {n}"} for n in gone)]
    if result.get("status_after") != "indeterminate":
        result["status_after"] = "fail"
    if result.get("status") == "pass":
        result["status"] = "fail"
    return True


def _run_retrying(targets: list[str], *, base_sha: Optional[str], head_sha: Optional[str],
                  base_export_out: Optional[str], budget_s: float, cwd: str, touched: Sequence[str] = (),
                  run_id: Optional[str] = None, measured: bool = False, measured_tree: bool = False,
                  declared_run: Optional[str] = None, removed: Sequence[str] = ()) -> dict:
    """`_run_once`, plus one rerun in place (the live tree, no mirror) when the first pass collected zero tests
    on targets that exist; the rerun's verdict stands and carries `leg_retried`. A rerun that still collects
    nothing is the leg's red, never a halt cause here.

    JS/TS targets (`js_test_runner.is_js_target`) are split off first and run through the repo's declared
    runner in `cwd`; the Python remainder takes the path below unchanged. Pester targets
    (`pester_test_runner.is_pester_target`) are split off before that and run through Invoke-Pester in `cwd`."""
    pester_targets = [t for t in targets if not t.startswith("-") and ptr.is_pester_target(t)]
    if pester_targets:
        return _run_with_pester(pester_targets, [t for t in targets if t not in pester_targets], base_sha=base_sha,
                                head_sha=head_sha, base_export_out=base_export_out, budget_s=budget_s, cwd=cwd,
                                touched=touched, run_id=run_id, measured=measured, measured_tree=measured_tree,
                                declared_run=declared_run, removed=removed)
    js_targets = [t for t in targets if not t.startswith("-") and jtr.is_js_target(jtr.node_file(t))]
    if js_targets:
        js_files = list(dict.fromkeys(jtr.node_file(t) for t in js_targets))
        return _run_with_js(js_files, [t for t in targets if t not in js_targets], base_sha=base_sha,
                            head_sha=head_sha, base_export_out=base_export_out, budget_s=budget_s, cwd=cwd,
                            touched=touched, run_id=run_id, measured=measured, measured_tree=measured_tree,
                            declared_run=declared_run, removed=removed)
    started = time.monotonic()
    kwargs = dict(base_sha=base_sha, head_sha=head_sha, base_export_out=base_export_out, cwd=cwd,
                  touched=touched, run_id=run_id, measured=measured, measured_tree=measured_tree,
                  declared_run=declared_run, removed=removed)
    result = _run_once(targets, budget_s=budget_s, **kwargs)
    again = budget_s - (time.monotonic() - started)
    if again > 0 and _export_retryable(result):
        second = _run_once(targets, budget_s=again, **kwargs)
        second[LEG_RETRIED_KEY] = {"first_cause": EXPORT_RETRY_CAUSE, "export_retry": True,
                                   "first_error": str(result.get(EXPORT_FAILED_KEY))[:300]}
        second["elapsed_s"] = round(time.monotonic() - started, 3)
        second["budget_s"] = budget_s
        return second
    if again <= 0 or not _retry_in_place(result, touched, measured or measured_tree):
        return result
    second = _run_once(targets, budget_s=again, in_place=True, **kwargs)
    second[LEG_RETRIED_KEY] = {"first_cause": result.get(ltt.ZERO_RUN_CAUSE_KEY), "in_place": True}
    for key in ("import_error_text", IMPORT_ERROR_KEY):
        if key in result and key not in second:
            second[key] = result[key]
    if touched:
        skipped = set(second.get("missing_targets") or ())
        second.update(new_red=list(second["failing"]), importer_targets=[],
                      targets_run=[t for t in targets if t not in skipped])
    second["elapsed_s"] = round(time.monotonic() - started, 3)
    second["budget_s"] = budget_s
    return second


def _js_leg(result: dict, js_targets: list[str], cwd: str, budget_s: float, touched: Sequence[str]) -> None:
    """Run `js_targets` through the repo's declared runner in the live tree (the mirror has no node_modules)
    and fold its counts, failing ids and verdict into `result`. An undeclared runner stamps
    `jtr.ZERO_RUN_UNDECLARED` with `jtr.MISSING_DECLARATION` and `status_after` error."""
    record: dict = {"in_place": True}
    result["js_runner"] = record
    groups, fallback = _js_groups(js_targets, Path(cwd))
    declared = jtr.resolve_declared_runner(Path(cwd)) if fallback else None
    undeclared = declared["undeclared"] if declared and "undeclared" in declared else None
    if undeclared and not groups:
        _stamp_js_undeclared(result, record, undeclared)
        return
    if fallback and not undeclared:
        groups.append((Path(cwd), declared, fallback))
    if budget_s <= 0:
        record["skipped"] = "leg budget spent before the JS runner started"
        result["over_budget"] = True
        result["js_pass"] = False
        return
    started = time.monotonic()
    tests_before = result.get("tests_run", 0)
    js_pass, infra = True, None
    for index, (root, runner, rel_targets) in enumerate(groups):
        left = budget_s - (time.monotonic() - started)
        if left <= 0:
            record["skipped"] = "leg budget spent before the JS runner started"
            result["over_budget"] = True
            js_pass = False
            break
        prefix = root.resolve().relative_to(Path(cwd).resolve()).as_posix()
        group_pass, message = _run_js_group(result, record, index, root, runner, rel_targets, left, touched,
                                            prefix="" if prefix == "." else f"{prefix}/")
        js_pass = js_pass and group_pass
        infra = infra or message
    if infra and result.get("tests_run", 0) == tests_before:
        result[ltt.ZERO_RUN_CAUSE_KEY] = "test_infra_failure"
        result["summary"] = infra
    if undeclared:
        _stamp_js_undeclared(result, record, undeclared)
        return
    result["js_pass"] = js_pass


def _stamp_js_undeclared(result: dict, record: dict, undeclared: str) -> None:
    """Fold the typed `test-runner-undeclared` refusal into `result` and its `js_runner` record."""
    record["undeclared"] = undeclared
    result[ltt.ZERO_RUN_CAUSE_KEY] = jtr.ZERO_RUN_UNDECLARED
    result["summary"] = undeclared
    result["failing_detail"] = [*result["failing_detail"], {"node_id": "test_leg_run", "message": undeclared}]
    if result.get("status_after") != "fail":
        result["status_after"] = "error"
        result["status"] = "error"


def _js_groups(js_targets: list[str], cwd: Path) -> tuple[list[tuple[Path, dict, list[str]]], list[str]]:
    """Split `js_targets` by owning package: `([(package_root, runner, rel_targets)], fallback_targets)`.

    A target whose nearest package declares vitest joins that package's group (run from its root, targets
    relative to it); every other target is a fallback target for the repo-level declared runner. A package at
    `cwd` itself defers to `cwd`'s own declaration when it has one. Stat walks only; nothing spawns.
    """
    grouped: dict[tuple[Path, tuple[str, ...]], tuple[Path, dict, list[str]]] = {}
    fallback: list[str] = []
    repo_declared: Optional[dict] = None
    for target in js_targets:
        owner = jtr.resolve_target_runner(target, cwd)
        root, runner = owner["package_root"], owner["runner"]
        if runner is not None and root == Path(cwd).resolve():
            repo_declared = repo_declared or jtr.resolve_declared_runner(Path(cwd))
            if "undeclared" not in repo_declared:
                runner = None
        if runner is None:
            fallback.append(target)
            continue
        key = (root, tuple(runner["argv"]))
        grouped.setdefault(key, (root, runner, []))[2].append(owner["rel_target"])
    return list(grouped.values()), fallback


def _run_js_group(result: dict, record: dict, index: int, root: Path, declared: dict, rel_targets: list[str],
                  budget_s: float, touched: Sequence[str], prefix: str = "") -> tuple[bool, Optional[str]]:
    """Run one package group through `jtr.run` from `root`, fold counts into `result` with each failing id as
    `<prefix><file>::<title>`, the shape every reader splits a file from; `(passed, infra_message)`
    where `infra_message` is the `test_infra_failure` text when it exited non-zero with zero tests and a load error."""
    ran = jtr.run(declared["argv"], rel_targets, str(root), budget_s)
    kind = "vitest" if declared["kind"] == "other" and "vitest" in [jtr._tool_of(t) for t in ran["argv"]] else declared["kind"]
    declared = {**declared, "kind": kind}
    output = f"{ran['stdout']}\n{ran['stderr']}"
    parsed = jtr.parse_summary(kind, output)
    group_record = dict(kind=declared["kind"], declared_by=declared["declared_by"], argv=ran["argv"],
                        rc=ran["rc"], parsed=parsed["parsed"], cwd=str(root))
    if index == 0:
        record.update(group_record)
    record.setdefault("groups", []).append(group_record)
    passed, failed = parsed["passed"], parsed["failed"]
    failing = list(dict.fromkeys(jtr.repo_node_id(i, prefix) for i in parsed["failing"]))
    if not parsed["parsed"] and ran["rc"] == 0:
        passed = len(rel_targets)
        group_record["tests_run_is_target_count"] = True
        if index == 0:
            record["tests_run_is_target_count"] = True
    if ran["rc"] == 124:
        # invariant: a killed runner's partial output proves nothing per node.
        passed, failed, failing = 0, 0, []
    red = bool(failed or failing or ran["rc"] != 0)
    result["tests_run"] = result.get("tests_run", 0) + passed + failed
    result["tests_failed"] = result.get("tests_failed", 0) + failed
    result["failing"] = [*result["failing"], *failing]
    result["failing_detail"] = [*result["failing_detail"], *({"node_id": i, "message": f"{declared['kind']} failed"}
                                                             for i in failing)]
    if touched:
        result["new_red"] = [*result.get("new_red", []), *failing]
    if ran["rc"] == 124:
        result["over_budget"] = True
    infra = None
    if red and not failing:
        infra = jtr.load_failure_infra_message(declared["kind"], ran["argv"], ran["rc"], passed, failed, output)
        tail = (ran["stdout"] + ran["stderr"]).strip()[-2000:]
        result["failing_detail"].append({"node_id": "js_runner", "message": infra or f"exit {ran['rc']}: {tail}"})
    return not red, infra


def _run_with_js(js_targets: list[str], py_targets: list[str], *, budget_s: float, cwd: str,
                 touched: Sequence[str], **kwargs) -> dict:
    """The verdict for a leg holding JS/TS targets: the Python half (when it names a path) through `run`, the
    JS half through the declared runner with the remaining budget; counts sum, and the leg passes only when
    both halves do."""
    started = time.monotonic()
    has_py = any(not t.startswith("-") for t in py_targets)
    if has_py:
        result = run(py_targets, budget_s=budget_s, cwd=cwd, touched=touched, **kwargs)
    else:
        result = {"status_after": "pass", "status": "error", "failing": [], "failing_detail": [], "tests_run": 0,
                  "tests_failed": 0, "over_budget": False}
        if touched:
            result.update(new_red=[], importer_targets=[], targets_run=[])
    py_pass = result.get("status_after") == "pass"
    _js_leg(result, js_targets, cwd, budget_s - (time.monotonic() - started), touched)
    js_pass = result.pop("js_pass", False)
    if "undeclared" not in result["js_runner"]:
        if py_pass and js_pass:
            result["status_after"] = "pass"
            result["status"] = "pass" if result["tests_run"] else "error"
            result.pop(ltt.ZERO_RUN_CAUSE_KEY, None)
        elif not js_pass:
            result["status_after"] = "fail"
            result["status"] = "error" if result.get("over_budget") else "fail"
    if touched:
        result["targets_run"] = [*result.get("targets_run", []), *js_targets]
    result["elapsed_s"] = round(time.monotonic() - started, 3)
    result["budget_s"] = budget_s
    return result


def _pester_norm(path: str) -> str:
    """`path` as a posix, `./`-free string for comparing a spec file with a `touched` entry."""
    text = str(path).replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _pester_group_root(target: Path, cwd: Path) -> Path:
    """The owning directory root of a spec: the nearest ancestor below `cwd` holding `.git` or a `*.psd1`
    module manifest, else `cwd`. Stat walks only."""
    current = target.parent
    while current != cwd and cwd in current.parents:
        if (current / ".git").exists() or any(current.glob("*.psd1")):
            return current
        current = current.parent
    return cwd


def _pester_groups(targets: list[str], cwd: Path) -> tuple[list[tuple[Path, list[str]]], list[str]]:
    """Split `targets` by owning directory root: `([(root, targets_relative_to_root)], missing_targets)`. A target
    that does not exist under `cwd` is missing and joins no group."""
    grouped: dict[Path, list[str]] = {}
    missing: list[str] = []
    for target in targets:
        path = (cwd / target).resolve()
        if not path.is_file():
            missing.append(target)
            continue
        root = _pester_group_root(path, cwd) if cwd in path.parents else cwd
        rel = path.relative_to(root).as_posix() if root in path.parents else str(path)
        grouped.setdefault(root, []).append(rel)
    return list(grouped.items()), missing


def _pester_red_at_base(base_sha: str, cwd: Path, root: Path, rel_files: list[str],
                        budget_s: float) -> Optional[set[str]]:
    """The spec-relative failing ids of `rel_files` when run at `base_sha` (the owning `root` exported from git into
    a temp dir and run there); None when the base could not be measured (export failed, runner infra, zero tests)."""
    if budget_s <= 0:
        return None
    root_rel = root.relative_to(cwd).as_posix() or "."
    flags = no_console_creationflags()
    try:
        archive = subprocess.run(["git", "-C", str(cwd), "archive", "--format=tar", base_sha, "--", root_rel],
                                 capture_output=True, timeout=budget_s, **flags)
        prefix = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-prefix"], capture_output=True,
                                text=True, timeout=30, **flags).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if archive.returncode != 0 or not archive.stdout:
        return None
    with tempfile.TemporaryDirectory(prefix="pester-base-") as holder:
        try:
            with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
                tar.extractall(holder, filter="data")
        except (tarfile.TarError, OSError):
            return None
        holder_path = Path(holder)
        rel = "" if root_rel == "." else root_rel
        base_root = next((c for c in (holder_path / rel, holder_path / prefix / rel) if (c / rel_files[0]).is_file()),
                         None)
        if base_root is None:
            return None
        ran = ptr.run(base_root, rel_files, budget_s)
        parsed = ptr.parse_summary(f"{ran.get('stdout', '')}\n{ran.get('stderr', '')}")
        if ran.get("infra") or parsed.get("infra") or not parsed.get("tests_run") or ran.get("rc") in (124, 75):
            return None
        return set(parsed["failing"])


def _pester_leg(result: dict, pester_targets: list[str], cwd: str, budget_s: float, touched: Sequence[str],
                base_sha: Optional[str] = None) -> None:
    """Run `pester_targets` through Invoke-Pester in the live tree, one invocation per owning directory root, and
    fold counts, failing ids and verdict into `result` (`pester_pass`, the `pester_runner` record). A runner that
    ran zero tests and reported infra stamps `test_infra_failure`. With `base_sha`, a failing id whose spec file is
    not in `touched` is rerun at base: red there lands in `pre_existing`, everything else in `new_red`."""
    cwd_path = Path(cwd).resolve()
    record: dict = {"in_place": True}
    result["pester_runner"] = record
    groups, missing = _pester_groups(pester_targets, cwd_path)
    if missing:
        result["missing_targets"] = [*result.get("missing_targets", []), *missing]
        record["missing_targets"] = missing
    if not groups:
        result[ltt.ZERO_RUN_CAUSE_KEY] = ltt.ZERO_RUN_SELECTED_TEST_MISSING
        result["summary"] = f"no Pester target exists under {cwd_path}: {', '.join(missing)}"
        result["pester_pass"] = False
        return
    started = time.monotonic()
    tests_before = result.get("tests_run", 0)
    hard, infra = bool(missing), None
    by_group: list[tuple[Path, list[str], list[str]]] = []
    for index, (root, rel_targets) in enumerate(groups):
        left = budget_s - (time.monotonic() - started)
        if left <= 0:
            record["skipped"] = "leg budget spent before the Pester runner started"
            result["over_budget"] = True
            hard = True
            break
        ran = ptr.run(root, rel_targets, left)
        output = f"{ran.get('stdout', '')}\n{ran.get('stderr', '')}"
        parsed = ptr.parse_summary(output)
        message = ran.get("infra") or parsed.get("infra")
        group_record = {"argv": ran["argv"], "rc": ran["rc"], "cwd": str(root), "targets": rel_targets}
        if index == 0:
            record.update(group_record)
        record.setdefault("groups", []).append(group_record)
        root_rel = root.relative_to(cwd_path).as_posix()
        failing = [] if message or ran["rc"] == 124 else [
            i if root_rel == "." else f"{root_rel}/{i}" for i in parsed.get("failing", [])]
        total = 0 if message or ran["rc"] == 124 else parsed.get("tests_run", 0)
        failed = 0 if message or ran["rc"] == 124 else parsed.get("failed", 0)
        result["tests_run"] = result.get("tests_run", 0) + total
        result["tests_failed"] = result.get("tests_failed", 0) + failed
        result["failing"] = [*result["failing"], *failing]
        if ran["rc"] == 124:
            result["over_budget"] = True
        if message:
            infra = infra or message
            result["failing_detail"] = [*result["failing_detail"], {"node_id": "pester_runner", "message": message}]
            hard = True
            continue
        result["failing_detail"] = [*result["failing_detail"], *({"node_id": i, "message": "pester failed"}
                                                                 for i in failing)]
        if not failing and (failed or ran["rc"] != 0):
            hard = True
        if ran["rc"] != 0 and not failing:
            tail = (ran.get("stdout", "") + ran.get("stderr", "")).strip()[-2000:]
            result["failing_detail"] = [*result["failing_detail"], {"node_id": "pester_runner",
                                                                    "message": f"exit {ran['rc']}: {tail}"}]
        by_group.append((root, rel_targets, failing))
    all_failing = [i for _, _, ids in by_group for i in ids]
    pre_existing: list[str] = []
    if base_sha and all_failing:
        touched_files = {_pester_norm(t) for t in touched}
        for root, _rel_targets, ids in by_group:
            root_rel = root.relative_to(cwd_path).as_posix()
            candidates = [i for i in ids if _pester_norm(i.split("::", 1)[0]) not in touched_files]
            if not candidates:
                continue
            strip = "" if root_rel == "." else root_rel + "/"
            files = list(dict.fromkeys(i[len(strip):].split("::", 1)[0] for i in candidates))
            left = budget_s - (time.monotonic() - started)
            at_base = _pester_red_at_base(base_sha, cwd_path, root, files, left)
            if at_base is None:
                record.setdefault("unverified_at_base", []).extend(candidates)
                continue
            pre_existing.extend(i for i in candidates if i[len(strip):] in at_base)
        if pre_existing:
            result["pre_existing"] = [*result.get("pre_existing", []), *pre_existing]
            record["pre_existing"] = pre_existing
    new_red = [i for i in all_failing if i not in pre_existing]
    if touched or base_sha:
        result["new_red"] = [*result.get("new_red", []), *new_red]
    pester_pass = not hard and not new_red
    if infra and result.get("tests_run", 0) == tests_before:
        result[ltt.ZERO_RUN_CAUSE_KEY] = "test_infra_failure"
        result["summary"] = infra
    elif result.get("tests_run", 0) == tests_before and pester_pass and not missing:
        result[ltt.ZERO_RUN_CAUSE_KEY] = ltt.ZERO_RUN_ZERO_COLLECTED
        result["summary"] = "Pester ran zero tests"
        pester_pass = False
    result["pester_pass"] = pester_pass


def _run_with_pester(pester_targets: list[str], rest_targets: list[str], *, budget_s: float, cwd: str,
                     touched: Sequence[str], base_sha: Optional[str] = None, **kwargs) -> dict:
    """The verdict for a leg holding Pester targets: the remainder (Python and JS, when it names a path) through
    `run`, the Pester half through `_pester_leg` with the remaining budget; counts sum, and the leg passes only
    when both halves do."""
    started = time.monotonic()
    has_rest = any(not t.startswith("-") for t in rest_targets)
    if has_rest:
        result = run(rest_targets, budget_s=budget_s, cwd=cwd, touched=touched, base_sha=base_sha, **kwargs)
    else:
        result = {"status_after": "pass", "status": "error", "failing": [], "failing_detail": [], "tests_run": 0,
                  "tests_failed": 0, "over_budget": False}
        if touched:
            result.update(new_red=[], importer_targets=[], targets_run=[])
    result.setdefault("pre_existing", [])
    rest_pass = result.get("status_after") == "pass"
    _pester_leg(result, pester_targets, cwd, budget_s - (time.monotonic() - started), touched, base_sha)
    pester_pass = result.pop("pester_pass", False)
    if rest_pass and pester_pass:
        result["status_after"] = "pass"
        result["status"] = "pass" if result["tests_run"] else "error"
        result.pop(ltt.ZERO_RUN_CAUSE_KEY, None)
    elif not pester_pass:
        result["status_after"] = "fail"
        result["status"] = "error" if result.get("over_budget") else "fail"
    if touched:
        result["targets_run"] = [*result.get("targets_run", []), *pester_targets]
    result["elapsed_s"] = round(time.monotonic() - started, 3)
    result["budget_s"] = budget_s
    return result


_COLLECTED_LINE = re.compile(r"^collected (\d+) items?\b", re.MULTILINE)


def _collected_before_deadline(credit: Optional[dict]) -> bool:
    """True when pytest collected at least one test before the deadline, read from output already captured: the
    reporter's `collected` event (via `credit`) or a `collected N item` line in a finished child's `_RAW` stdout."""
    if credit and credit.get("collected"):
        return True
    return any(int(n) > 0 for _, out in _RAW for n in _COLLECTED_LINE.findall(out or ""))


#: The open pass's `committed_bytes` plan (`root`, `report`, `served`); empty outside `_run_once`.
_BYTES_PLAN: dict = {}
#: Verdict keys: the uncommitted files of others the green read (`{path, holder, state}`), and what the second pass said.
PEER_EDITS_KEY = "peer_edits"
PEER_EDITS_VERDICT_KEY = "peer_edits_verdict"
#: Verdict keys that name what the check took as the run's own or left out: files the run and another run both claim,
#: uncommitted test files no run claims, and how many data files past `_DATA_READS_CHECKED` were not compared.
PEER_EDITS_NOTES = ("peer_edits_shared", "peer_edits_unclaimed_tests", "peer_edits_data_unchecked")


def _observed_pass(targets: list[str], kwargs: dict, holder: Path, name: str,
                   served: Mapping[str, Optional[bytes]]) -> tuple[dict, set[str], bool]:
    """`(verdict, repo-relative files its pytest children read, whether one started a Python process)` of one
    `_run_leg` whose children read each `served` path at the given bytes (None: absent)."""
    root = Path(kwargs["cwd"])
    plan: dict = {"root": str(root), "report": str(holder / f"{name}.jsonl"), "served": {}}
    for index, (path, data) in enumerate(served.items()):
        held = holder / f"{name}-{index}{Path(path).suffix}"
        if data is not None:
            held.write_bytes(data)
        plan["served"][str(root / path)] = None if data is None else str(held)
    _BYTES_PLAN.update(plan)
    try:
        result = _run_leg(targets, **kwargs)
    finally:
        _BYTES_PLAN.clear()
    try:
        rows = [json.loads(line) for line in Path(plan["report"]).read_text(encoding="utf-8").splitlines()]
    except FileNotFoundError:
        rows = []
    return result, {p for row in rows for p in row["read"]}, any(row["python"] for row in rows)


def _peer_edits(root: Path, read: Collection[str], nodes: Sequence[str], touched: Sequence[str],
                run_id: str) -> tuple[dict[str, Optional[bytes]], dict[str, tuple], dict]:
    """`(served, claims, notes)`: `claims` is `{path: run ids}` of other runs, `notes` the `PEER_EDITS_NOTES` that apply
    and `served` is `{path: bytes the run's commit would leave there}` of the uncommitted files of others among `read` and the
    Python the files of `nodes` import: HEAD's bytes (None when HEAD has no such file), plus the run's own hunks in a
    file it shares with a halted peer. A file the run recorded as touched is its own, as is a file it withheld at its
    halt or a test file of `nodes`, when no other run claims it. Engine records (`state/`, `.coordinator-local/`)
    are no one's edit. A file a peer deleted is not seen."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, halted_withheld_index, review_edits, stranded_sibling
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.worktree_snapshot import changed_python_paths, worktree_snapshot

    changed = {p.replace("\\", "/") for p in (changed_python_paths(root) or ())}
    data = _newest(root, [p for p in read if not p.endswith(".py")
                          and not p.startswith(("state/", ".coordinator-local/", ".git/"))])
    notes: dict = {}
    if len(data) > _DATA_READS_CHECKED:
        notes["peer_edits_data_unchecked"] = len(data) - _DATA_READS_CHECKED
        data = data[:_DATA_READS_CHECKED]
    snapshot = worktree_snapshot(root, data, [], []) if data else None
    changed |= {p.replace("\\", "/") for p in (snapshot.changed if snapshot is not None else ())}
    if not changed:
        return {}, {}, notes
    files = list(dict.fromkeys(_file_part(n).replace("\\", "/") for n in nodes if not n.startswith("-")))
    reached = {*files, *read, *_dirty_closure(root, files)} & changed
    if not reached:
        return {}, {}, notes
    claims = co_tenant_owner._snapshotted(root, lambda: co_tenant_owner._claim_index(root, run_id))
    owned, overrides, _ = _declared_overlay_detail(root, run_id)
    own = {p.replace("\\", "/") for p in (*owned, *touched, *_own_whole_paths(root, run_id),
                                          *_reviewed_scope(root, run_id),
                                          *(stranded_sibling.read(record_dir(root, run_id)) or ()))}
    # trap: a halt also withholds files because a sibling claims them, so a claimed one is not the run's own; a
    # live run's review declarations are not in the claim index.
    halted = halted_withheld_index.run_entry(root, run_id)
    withheld = set(halted.paths) - own if halted is not None else set()
    if withheld:
        declared = review_edits.live_sibling_declared(root, run_id)
        claims = {**{p: (declared[p],) for p in withheld if p in declared}, **claims}
        own |= withheld - claims.keys()
    shared = sorted(p for p in reached & own if p in claims and p not in overrides)
    unclaimed = sorted(f for f in reached.intersection(files) - own if f not in claims)
    notes.update({k: v for k, v in (("peer_edits_shared", shared), ("peer_edits_unclaimed_tests", unclaimed)) if v})
    foreign = reached - own - overrides.keys() - set(unclaimed)
    served = {**(cov._head_sources(root, foreign) if foreign else {}),
              **{p: overrides[p] for p in reached & overrides.keys()}}
    return served, claims, notes


#: Data files a leg read that are compared with HEAD, newest first: 0.4 ms each, and an uncommitted edit is recent.
_DATA_READS_CHECKED = 500


def _newest(root: Path, paths: Sequence[str]) -> list[str]:
    """`paths`, the most recently written first; a path that is gone is left out."""
    at = {}
    for path in paths:
        with contextlib.suppress(OSError):
            at[path] = (root / path).stat().st_mtime_ns
    return sorted(at, key=at.__getitem__, reverse=True)


def _holders(root: Path, claims: Mapping[str, Sequence[str]], paths: Collection[str]) -> list[dict]:
    """`{path, holder, state}` per path; a path no run claims has a null `holder`."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    out = []
    for path in sorted(paths):
        states = co_tenant_owner.claimant_states(root, claims.get(path, ()))
        first = next((s for s in states if s["state"] == "live"), states[0] if states else {})
        out.append({"path": path, "holder": first.get("run_id"), "state": first.get("state")})
    return out


def _without_peer_edits(targets: list[str], kwargs: dict) -> dict:
    """The leg's verdict, unless it is a green that read a peer's uncommitted edit: then the same leg once more with
    those files at `_peer_edits`' bytes, whose verdict stands. A green stays unproven (`indeterminate`, never a pass)
    when a Python process the tests started could have read an edited module, when the second pass cannot finish, or
    when the check itself fails.
    A leg of no run is one plain pass, for no edit is known to be a peer's."""
    run_id = kwargs.get("declared_run") or kwargs.get("run_id")
    if not run_id:
        return _run_leg(targets, **kwargs)
    root = Path(kwargs["cwd"])
    touched = list(kwargs.get("touched") or ())
    with tempfile.TemporaryDirectory(prefix="test-leg-bytes-") as holder:
        result, read, _ = _observed_pass(targets, kwargs, Path(holder), "first", {})
        if result.get("status_after") != "pass" or not (result.get("tests_run") or result.get("tests_credited")):
            return result
        try:
            served, claims, notes = _peer_edits(root, read, [*(result.get("targets_run") or targets), *touched],
                                                touched, run_id)
            found = _holders(root, claims, served) if served else []
        except Exception as exc:  # noqa: BLE001 -- a green nobody could check is not a pass
            why = f"{type(exc).__name__}: {exc}"[:300]
            _forget_fire_credit(root)
            result.update(status="error", status_after=ltt.REVERIFY_INDETERMINATE, peer_edits_unread=why,
                          summary=f"green not proven, the check for uncommitted edits of others failed: {why}")
            result[PEER_EDITS_VERDICT_KEY] = "unproven"
            return result
        result.update(notes)
        if not served:
            return result
        _forget_fire_credit(root)
        named = ", ".join(f"{f['path']} (held by {f['holder'] or 'no recorded run'})" for f in found)
        spent = float(result.get("elapsed_s") or 0.0)
        left = kwargs["budget_s"] - spent
        second, python = None, False
        if left > 0:
            second, _, python = _observed_pass(targets, {**kwargs, "budget_s": left}, Path(holder), "second", served)
    unproven = ""
    if second is None or second.get("over_budget"):
        second, unproven = result, "the pass without them did not finish"
    elif second.get("status_after") == "pass" and second.get("tests_run"):
        if python and any(p.endswith(".py") for p in served):
            unproven = "a Python process the tests start still reads them"
    else:
        second["summary"] = f"passes only with uncommitted edits of others: {named}. {second.get('summary') or ''}".strip()
        for entry in second.get("failing_detail") or ():
            entry["message"] = f"passes only with uncommitted edits of others: {named}\n{entry.get('message') or ''}"
    if unproven:
        second.update(status="error", status_after=ltt.REVERIFY_INDETERMINATE,
                      summary=f"green not proven, {unproven}: {named}")
    second[PEER_EDITS_KEY] = found
    second[PEER_EDITS_VERDICT_KEY] = ("unproven" if unproven else "pass" if second.get("status_after") == "pass"
                                      and second.get("tests_run") else "needs-peer-edit")
    second.update(notes)
    if second is not result:
        second["elapsed_s"] = round(spent + float(second.get("elapsed_s") or 0.0), 3)
        second["budget_s"] = kwargs["budget_s"]
    return second


def _bytes_at(root: Path, rev: str) -> dict[str, Optional[tuple[str, bytes]]]:
    """`{path: (blob sha, bytes) at `rev`}` of every file whose worktree state differs from `rev`; None for one that
    `rev` does not hold. Engine records (`state/`, `.coordinator-local/`) are left out."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object

    names: set[str] = set()
    for args in (["diff", "--name-only", "--no-renames", "-z", rev, "--"], ["ls-files", "-o", "--exclude-standard", "-z"]):
        out = cov._run([cov._git_exe(), *args], root, cov.export_step_timeout_s())
        if out.returncode:
            raise cov.ExportError(f"git {args[0]} failed: {out.stderr.strip()[-300:]}")
        names.update(n for n in out.stdout.split("\0") if n and not n.startswith(("state/", ".coordinator-local/")))
    common = resolve_git_common_dir(root)
    held: dict[str, Optional[tuple[str, bytes]]] = dict.fromkeys(sorted(names))
    for path, _mode, oid in cov._ls_tree(root, rev, sorted(names)):
        obj = read_object(common, oid)
        if obj is None:
            raise cov.ExportError(f"{path} at {rev[:12]} is unreadable")
        held[path] = (oid, obj[1])
    return held


def failing_at_commit(root: Path, targets: Sequence[str], rev: str, budget_s: float,
                      own: Collection[str] = ()) -> Optional[frozenset[str]]:
    """The red ids of `targets` when every file that differs from the commit `rev` is read at `rev`'s bytes, in one
    pytest pass over the live worktree. A target whose file `rev` does not hold is not red there. None when the pass
    proves nothing: it did not finish or collect, a Python process the tests start could read the worktree, or `rev`
    leaves out an uncommitted edit to one of `own`."""
    deadline = time.monotonic() + budget_s
    plan_before, holder = dict(_BYTES_PLAN), None
    try:
        held = _bytes_at(root, rev)
        mine = {p.replace("\\", "/") for p in own} & held.keys()
        heads = git_state.head_blobs(root, sorted(mine)) if mine else {}
        if any((held[p][0] if held[p] else None) == (heads[p][1] if p in heads else None) for p in mine):
            return None
        targets = [t for t in targets if held.get(_file_part(t).replace("\\", "/"), True)]
        if not targets:
            return frozenset()
        holder, basetemp, tmp = scoped_pytest.per_run_dirs(root, scoped_pytest.new_run_slug())
        report = holder / "reads.jsonl"
        served: dict[str, Optional[str]] = {}
        for index, (path, entry) in enumerate(held.items()):
            served[str(root / path)] = str(holder / f"at-{index}{Path(path).suffix}") if entry else None
            if entry:
                Path(served[str(root / path)]).write_bytes(entry[1])
        _BYTES_PLAN.clear()
        _BYTES_PLAN.update(root=str(root), report=str(report), served=served)
        _LEG_DEADLINE[:] = [deadline]
        env = _gate_env(_mirror_env(pyresolve.with_engine_root(scoped_pytest.tmp_env(os.environ, tmp)), root), root, cwd=root)
        argv = _argv(root, root, basetemp, targets, named=True)
        ran = cov._run(argv, root, max(1.0, deadline - time.monotonic()), env=env)
        rows = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
        ids = _with_junit(cov.failing_ids(ran.stdout + ran.stderr), holder, root)
    except (cov.ExportError, OSError, ValueError, subprocess.SubprocessError):
        return None
    finally:
        _BYTES_PLAN.clear()
        _BYTES_PLAN.update(plan_before)
        if holder is not None:
            shutil.rmtree(holder, ignore_errors=True)
    if not rows or any(row["python"] for row in rows) or any("::" not in i for i in ids):
        return None
    return frozenset(ids) if ran.returncode == (1 if ids else 0) else None


def _run_once(targets: list[str], **kwargs) -> dict:
    """`_run_leg`, checked by `_without_peer_edits`, inside one `call_io_scope`, so the co-tenant claim index and each
    run's liveness are read once per leg. A rerun inside an open pass is part of that pass."""
    try:
        with call_io_scope.call_io_scope():
            return _run_leg(targets, **kwargs) if _BYTES_PLAN else _without_peer_edits(targets, kwargs)
    finally:
        _LEG_SLICES.clear()


def _run_leg(targets: list[str], *, base_sha: Optional[str], head_sha: Optional[str],
             base_export_out: Optional[str], budget_s: float, cwd: str, touched: Sequence[str] = (),
             run_id: Optional[str] = None, measured: bool = False, measured_tree: bool = False,
             declared_run: Optional[str] = None, in_place: bool = False,
             removed: Sequence[str] = ()) -> dict:
    """The `test`-shaped verdict for `targets`; `over_budget` true when the deadline expired. With a run id the
    selection is pruned: a derived target in `removed` or absent at the measured tree is dropped and recorded in
    `pruned_targets`; a plan-declared one is never dropped silently and makes the verdict indeterminate
    (`selected-test-missing`), as does a selection pruned to nothing. With `touched`
    (the landing's changed paths) the leg runs in the shared-clone mirror instead of `cwd` and adds `new_red`,
    `importer_targets`, `targets_run`; `head_sha` is then the post-land rev (default HEAD). `run_id` limits the run-owned overlay to that run's
    record; None overlays every run record. The untracked paths the manifest of `declared_run` (default `run_id`)
    declares are overlaid too, sources and tests alike. `in_place` skips the mirror and runs in `cwd`."""
    measured = measured or measured_tree
    decl = declared_run or run_id
    started = time.monotonic()
    _LEG_ROOT[:] = [Path(cwd)]
    _RAN_PY.clear()
    _PROCESS.clear()
    _RAW.clear()
    _HUNG.clear()
    _NODE_OUTCOMES.clear()
    _PLUGIN_GAP.clear()
    repo_gate_env.clear_cache()
    _LEG_DEADLINE[:] = [started + budget_s]
    prep_s = min(PREP_BUDGET_S, budget_s / 4)
    _LEG_SLICES[:] = [(started + prep_s, budget_s - prep_s, prep_s)]
    _PRE_PYTEST_DEADLINE[:] = [started + budget_s * PRE_PYTEST_SHARE]

    def left() -> float:
        return budget_s - (time.monotonic() - started)

    result: dict = {"status_after": "fail", "failing": [], "failing_detail": [], "pre_existing": [],
                    "reverted": [], "passed_alone": [], "passed_at_base": [], "diff_named": [],
                    "not_a_test": []}
    foreign_found = _foreign_untracked_found(Path(cwd), decl, targets, [*touched, *_declared_writes(Path(cwd), decl)])
    if foreign_found:
        targets = [t for t in targets if _file_part(t).replace("\\", "/") not in foreign_found]
        _stamp_foreign_untracked(result, foreign_found)
    mirror_leg = bool(touched) and not in_place
    phase_one: Optional[tuple[int, list[str], str]] = None
    unreached: list[str] = []
    selection_gone: list[dict] = []
    stack = contextlib.ExitStack()
    try:
        if mirror_leg:
            try:
                _foreign_aware_clone(result, list(targets), list(touched), base_sha, head_sha or "HEAD", Path(cwd), left, decl)
            except cov.ExportError as exc:
                result["summary"] = f"clone unavailable: {exc}"
                if not isinstance(exc, cov.ForeignSplitError):
                    result[EXPORT_FAILED_KEY] = result["summary"]
                result["failing_detail"] = [{"node_id": "test_leg_run", "message": result["summary"]}]
                result["new_red"] = []
                _tally(result, 2, ())
            result["over_budget"] = False
            _name_peer_untracked_dependency(result)
            _name_foreign_dependency(result, Path(cwd), lambda: _own_whole_paths(Path(cwd), decl))
            _own_import_error(result, Path(cwd))
            result["elapsed_s"] = round(time.monotonic() - started, 3)
            result["budget_s"] = budget_s
            return result
        run_cwd = _own_tree(
            stack, Path(cwd), head_sha, result, run_id,
            measured=measured, targets=targets, declared_run=decl, left=left, in_place=in_place)
        targets, ambiguous = _map_subproject_targets(targets, Path(run_cwd), Path(cwd))
        if ambiguous:
            result["ambiguous_targets"] = ambiguous
        targets, result["not_a_test"] = _split_not_a_test(targets, Path(run_cwd))
        if not targets:
            _tally(result, 5, ())
            result["over_budget"] = False
            result["elapsed_s"] = round(time.monotonic() - started, 3)
            result["budget_s"] = budget_s
            return result
        if decl:
            tree = Path(run_cwd)
            sel = prune_selection(targets, declared=_leg_declared_targets(Path(cwd), decl), removed=removed,
                                  exists=lambda rel: (tree / rel).exists())
            if sel.pruned:
                result["pruned_targets"] = list(sel.pruned)
            kept = set(sel.kept)
            dropped = [t for t in targets if t not in kept]
            if dropped:
                result["missing_targets"] = dropped
            targets = list(sel.kept)
            nothing_left = bool(dropped) and all(t.startswith("-") for t in targets)
            selection_gone = [*sel.pruned, *sel.missing_explicit] if nothing_left else list(sel.missing_explicit)
            if nothing_left:
                _tally(result, 5, (), missing_only=True)
                _stamp_selected_test_missing(
                    result, selection_gone, frozenset(_undeclared_selected_paths(Path(cwd), decl, selection_gone)))
                result["over_budget"] = False
                result["elapsed_s"] = round(time.monotonic() - started, 3)
                result["budget_s"] = budget_s
                return result
        present, absent = _partition(targets, Path(run_cwd))
        if absent:
            result["missing_targets"] = absent
        if not present:
            _stamp_all_missing(result, absent)
            result["over_budget"] = False
            result["elapsed_s"] = round(time.monotonic() - started, 3)
            result["budget_s"] = budget_s
            return result
        first, second = _split_phases(present, base_sha, head_sha, cwd)
        reserve = TRIPWIRE_BUDGET_S if second and budget_s > TRIPWIRE_BUDGET_S else 0.0

        def left_first() -> float:
            return left() - reserve

        all_reds: dict[str, str] = {}
        shown: dict[str, str] = {}
        red_non: list[str] = []
        exported: dict = {}
        batch: dict = {}
        ran_in: list[str] = []
        rc, lines, reds, stderr, stdout = _rooted_phase(first, run_cwd, left_first, all_reds, shown, red_non, batch, ran_in)
        result["pytest_phases"] = [{"exit_code": rc, "stderr": stderr[-4096:],
                                    "stdout": stdout[-_PYTEST_STDOUT_LIMIT:], "encoding": _PYTEST_ENCODING}]
        if not second and len(first) == 1 and "::" in first[0]:
            result["pytest_node_evidence"] = _node_measurement(first, rc, stdout, ran_in)
        phase_one = (rc, lines, stderr)
        unreached = _files(second)
        if reds and _can_reconcile_reds(rc, lines):
            _settle(result, reds, cwd, base_sha, head_sha, base_export_out, left_first, exported, run_cwd)
        if second:
            try:
                rc2, lines2, reds2, stderr2, stdout2 = _rooted_phase(second, run_cwd, left, all_reds, shown, red_non, batch, ran_in)
            except subprocess.TimeoutExpired:
                result[ltt.IMPORTER_OVERRUN_KEY] = True
                result[ltt.TRIPWIRES_NOT_RUN_KEY] = _files(second)
            else:
                result["pytest_phases"].append({"exit_code": rc2, "stderr": stderr2[-4096:],
                                                "stdout": stdout2[-_PYTEST_STDOUT_LIMIT:], "encoding": _PYTEST_ENCODING})
                rc, lines = _merge_phases(rc, lines, rc2, lines2)
                stderr = "\n".join(filter(None, (stderr, stderr2)))
                reds = [*reds, *reds2]
                try:
                    if reds2 and _can_reconcile_reds(rc2, lines2):
                        _settle(result, reds2, cwd, base_sha, head_sha, base_export_out, left, exported, run_cwd)
                except subprocess.TimeoutExpired:
                    result[ltt.IMPORTER_OVERRUN_KEY] = True
                    result[ltt.TRIPWIRES_NOT_RUN_KEY] = _files(reds2)
        result["not_a_test"].extend(n for n in dict.fromkeys(red_non) if n not in result["not_a_test"])
        if batch.get("missing"):
            result[NOT_FOUND_KEY] = list(dict.fromkeys(batch["missing"]))
        if batch.get("unchecked"):
            result[NOT_FOUND_UNCHECKED_KEY] = list(dict.fromkeys(batch["unchecked"]))
        result["failing"] = list(reds)
        result["failing_detail"] = [{"node_id": n, "message": shown.get(n) or all_reds[n].strip()} for n in reds]
        if rc == 0 or (red_non and not reds and rc == 1):
            result["status_after"] = "pass"
        elif not reds:
            leaks = _temp_leaks("\n".join(lines)) if rc == 1 else []
            if leaks:
                _stamp_leaks(result, leaks)
            else:
                joined = "\n".join(lines)
                message = _no_id_message(rc, joined, joined[-2000:] if rc not in (0, 1) and lines else "")
                result["failing_detail"] = [{"node_id": "pytest", "message": message}]
        if "own_tree" in result and not measured and result["failing"]:
            _recheck_in_place(result, Path(cwd), run_id, decl, left())
            _fault_messageless(result)
        # The recheck above runs its own leg, which clears the map.
        _NODE_OUTCOMES.clear()
        _NODE_OUTCOMES.update(batch.get("outcomes", {}))
        result["over_budget"] = False
        _tally(result, rc, lines, stderr)
        if _HUNG:
            result.pop(ltt.ZERO_RUN_CAUSE_KEY, None)
            _stamp_timeout(result, TIMEOUT_CAUSE_PER_TEST, _HUNG[0], float(PER_TEST_TIMEOUT_S), hung=_HUNG[0])
        if ran_in:
            # The rootdir pytest ran from, named in the live tree; the targets keep their subproject prefix.
            result["cwd"] = str(Path(cwd) / ran_in[0])
            result["targets_run"] = list(present)
        _stamp_leg_infra(result)
        if batch.get("slow"):
            _stamp_slow(result, batch["slow"])
        if result.get(IMPORT_ERROR_KEY):
            _own_import_error(result, Path(cwd))
    except subprocess.TimeoutExpired as exc:
        result["status_after"] = "fail"
        credit = getattr(exc, "credit", None)
        if credit and credit["done"] and phase_one is None:
            _tally(result, None, ())
            result.update(leg_batch.credit_fields(credit))
            # invariant: a deadline is inconclusive, never per-node red; ids that failed first stay named, not blocking.
            result[FAILED_BEFORE_DEADLINE_KEY] = result["failing_detail"]
            result.update(failing=[], failing_detail=[], tests_failed=0)
            result["status"] = "error"
            result.pop(ltt.ZERO_RUN_CAUSE_KEY, None)
            result["leg_type"] = "test_infra"
        elif phase_one is None:
            _tally(result, None, ())
            if credit:
                # Trap: a deadline with no finished test still names every file it never reached.
                result.update(unrun_targets=list(dict.fromkeys(credit["unrun"])), slow_targets=credit["slow"])
        else:
            _tally(result, *phase_one)
            if unreached:
                result[ltt.IMPORTER_OVERRUN_KEY] = True
                result[ltt.TRIPWIRES_NOT_RUN_KEY] = unreached
        result["over_budget"] = True
        if (phase_one is None and getattr(exc, "cmd", None) != "baseline_export"
                and not result.get("tests_run") and not _collected_before_deadline(credit)):
            unrun = result.get("unrun_targets") or list(targets)
            result[ltt.ZERO_RUN_CAUSE_KEY] = ltt.ZERO_RUN_ZERO_COLLECTED
            result["summary"] = (f"zero tests collected before the {budget_s:g}s deadline"
                                 + (f": {', '.join(unrun)}" if unrun else ""))
        else:
            result["summary"] = f"timeout: {budget_s:g}s"
            _stamp_timeout(result, ltt.TIMEOUT_CAUSE_DEADLINE, _progress_node(_exc_output(exc)), budget_s,
                           hung=_HUNG[0] if _HUNG else None)
            result["failing_detail"] = [
                d for d in result.get("failing_detail") or [] if d.get("node_id") != "test_leg_run"
            ]
        if ltt.TIMEOUT_KEY not in result:
            result["failing_detail"] = [{"node_id": "test_leg_run", "message": result["summary"]}]
    except InterpreterPinDefect as exc:
        _stamp_pin_defect(result, exc, touched)
    except repo_gate_env.RepoGateEnvRefused as exc:
        result["status_after"] = "fail"
        result["over_budget"] = False
        result["summary"] = f"repo_gate_env_refused: {exc.reason}"
        result["failing_detail"] = [*result["failing_detail"], {"node_id": "test_leg_run", "message": result["summary"]}]
        if mirror_leg:
            result.setdefault("new_red", [])
        _tally(result, 2, ())
        result[LEG_INFRA_FAULT_KEY] = result["summary"]
        _stamp_leg_infra(result)
    except RuntimeError as exc:
        if str(exc) != pyresolve.engine_root_unresolved_message():
            raise
        result["status_after"] = "fail"
        result["over_budget"] = False
        result["summary"] = str(exc)
        result["engine_root_detail"] = str(exc)
        # The run was refused before it started; name the command it was about to run.
        result.setdefault("pytest_argv", [[sys.executable, *_PYTEST, *targets]])
        result["failing_detail"] = [*result["failing_detail"], {"node_id": "test_leg_run", "message": result["summary"]}]
        _tally(result, 2, ())
        result[ltt.ZERO_RUN_CAUSE_KEY] = "test_infra_failure"
    except OSError as exc:
        result["status_after"] = "fail"
        result["over_budget"] = False
        result["summary"] = f"test leg spawn failed: {type(exc).__name__}: {exc}"
        if str(exc).startswith(MEASURED_TREE_UNAVAILABLE):
            result[EXPORT_FAILED_KEY] = result["summary"]
        result["failing_detail"] = [*result["failing_detail"], {"node_id": "test_leg_run", "message": result["summary"]}]
        if mirror_leg:
            result.setdefault("new_red", [])
        _tally(result, 2, ())
    finally:
        stack.close()
    if selection_gone and not (result.get("status_after") == "fail" and result.get("failing")):
        _stamp_selected_test_missing(
            result, selection_gone, frozenset(_undeclared_selected_paths(Path(cwd), decl, selection_gone)))
    _name_peer_untracked_dependency(result)
    if "own_tree" in result and not _imports_from_overlaid_target(result, targets):
        result.pop(_MISSING_KEY, None)
    else:
        _name_foreign_dependency(result, Path(cwd), lambda: _own_whole_paths(Path(cwd), decl))
    _own_import_error(result, Path(cwd))
    result["elapsed_s"] = round(time.monotonic() - started, 3)
    result["budget_s"] = budget_s
    _stamp_credited(result)
    _stamp_plugin_gap(result)
    _stamp_zero_run_process(result, targets)
    _normalise_green(result)
    return result


def _stamp_zero_run_process(result: dict, targets: Sequence[str]) -> None:
    """A leg whose pytest exited non-zero with no test run names that process (`PYTEST_PROCESS_KEY`), the first
    setup or collection error in its output (`first_setup_error`) and the test files it never ran
    (`unrun_targets`), and leads its `summary` with them. A leg that ran a test carries none of these."""
    if not _PROCESS or result.get("tests_run") or not result.get(ltt.ZERO_RUN_CAUSE_KEY):
        return
    proc = _PROCESS[-1]
    if proc["exit_code"] in (None, 0):
        return
    result[PYTEST_PROCESS_KEY] = proc
    text = "\n".join(f"{out}\n{err}" for err, out in _RAW)
    setup = cov.first_setup_error(text)
    if setup:
        result["first_setup_error"] = setup
    files = list(dict.fromkeys(t.split("::", 1)[0] for t in targets))
    result.setdefault("unrun_targets", files)
    result["summary"] = (f"ran zero tests ({result[ltt.ZERO_RUN_CAUSE_KEY]}): pytest exit={proc['exit_code']}"
                         + (f"; unrun test files: {', '.join(files)}" if files else ""))


def _normalise_green(result: dict) -> None:
    """A leg whose tally is green (tests ran, none failed, nothing unrun, slow, red or unreached) reads `status: pass`
    even when it ran past its budget; `over_budget`, `elapsed_s` and `budget_s` stay as recorded facts. Any unrun or
    slow target, importer overrun, unreached tripwire, failure recorded before a deadline or a deadline that cut a
    node mid-run (`timeout.node_in_progress`) keeps the verdict as set."""
    if result.get("status") != "error":
        return
    if (result.get(ltt.TIMEOUT_KEY) or {}).get("node_in_progress"):
        return
    if not result.get("tests_run") or result.get("tests_failed"):
        return
    if result.get("failing") or result.get("new_red") or result.get("unrun_targets") or result.get("slow_targets"):
        return
    if (result.get(ltt.IMPORTER_OVERRUN_KEY) or result.get(ltt.TRIPWIRES_NOT_RUN_KEY)
            or result.get(FAILED_BEFORE_DEADLINE_KEY) or result.get(ltt.ZERO_RUN_CAUSE_KEY)):
        return
    result["status"] = "pass"


#: Result keys: `fixture_watch` maps a node id recorded failing to `{file, sha256, recorded_at}`; `flagged_fixture_edits`
#: lists each later change to such a node's file. Both ride in `--out` and are read back from it by the next leg.
FIXTURE_WATCH_KEY = "fixture_watch"
FIXTURE_EDITS_KEY = "flagged_fixture_edits"


def _file_sha(root: Path, rel: str) -> Optional[str]:
    """sha256 of `rel` under `root`; None when absent or unreadable (a deleted test file reads as a change)."""
    try:
        return hashlib.sha256((root / rel).read_bytes()).hexdigest()
    except OSError:
        return None


def _flag_fixture_edits(result: dict, prior: Optional[dict], root: Path, run_id: Optional[str],
                        measured_at: str) -> None:
    """Record the files of this leg's failing node ids and flag a recorded-failing id whose file changed since.

    `prior` is the run's previous `--out` record: each `fixture_watch` entry whose file now hashes differently
    is appended to `flagged_fixture_edits` (naming test, file and this leg), sticky across later legs. A flag is
    advisory: status and verdict are untouched, and a hash is read per failing file only, no git spawn.
    """
    old = prior.get(FIXTURE_WATCH_KEY) if isinstance(prior, dict) else None
    old = old if isinstance(old, dict) else {}
    carried = prior.get(FIXTURE_EDITS_KEY) if isinstance(prior, dict) else None
    edits = [e for e in carried if isinstance(e, dict)] if isinstance(carried, list) else []
    failing = [n for n in result.get("failing", ()) if isinstance(n, str)]
    watch: dict[str, dict] = {}
    for node, entry in old.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
            continue
        now = _file_sha(root, entry["file"])
        if now != entry.get("sha256"):
            edits.append({"test": node, "file": entry["file"], "recorded_at": entry.get("recorded_at"),
                          "recorded_sha256": entry.get("sha256"), "now_sha256": now,
                          "now_failing": node in failing,
                          "leg": {"run_id": run_id, "measured_at": measured_at}})
        else:
            watch[node] = entry
    for node in failing:
        path = _file_part(node)
        if node not in watch and "::" in node and path.endswith(".py"):
            sha = _file_sha(root, path)
            if sha is not None:
                watch[node] = {"file": path, "sha256": sha, "recorded_at": measured_at}
    if watch:
        result[FIXTURE_WATCH_KEY] = watch
    if edits:
        result[FIXTURE_EDITS_KEY] = edits


def _prior_record(out: Path) -> Optional[dict]:
    """The `--out` file's previous JSON object (the run's last leg), None when absent or unreadable."""
    try:
        data = json.loads(out.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _repo_root(start: Path) -> Path:
    """The nearest ancestor of `start` (itself included) holding a `.git` entry, else `start`. Targets are
    repo-relative, so a leg started below the root (an agent shell left in `coordinator/bin`) must still
    partition and run pytest at the root; a directory walk spawns nothing."""
    for d in (start, *start.parents):
        if (d / ".git").exists():
            return d
    return start


def _leg_root(explicit: Optional[str]) -> tuple[Optional[Path], str]:
    """(root, error). An explicit `--repo-root` is the run's repo and is used as given: the bound engine command
    starts in whatever cwd the agent holds (the engine clone for a consumer-repo run), and the cwd walk would
    then partition the targets against the engine. An explicit root that is not a git checkout is refused, never
    replaced by the cwd walk. Without one the cwd walk applies."""
    if explicit is None:
        return _repo_root(Path(os.path.realpath(os.getcwd()))), ""
    root = Path(os.path.realpath(explicit))
    if not (root / ".git").exists():
        return None, f"--repo-root {explicit} is not a git checkout"
    return root, ""


def _derive_targets(base_sha: str, head_sha: Optional[str], cwd: str) -> list[str]:
    """The diff's touched tests then their owners (never tripwires), for a call that named no target; empty
    when the diff is unreadable or touches no test."""
    try:
        return list(reverify_scope.select_tests(Path(cwd), base_sha, head_sha or "HEAD")["tests"])
    except ValueError:
        return []


def _run_id(args) -> Optional[str]:
    """`--run-id`, else the `--out` directory's name when it holds a touched-blobs record (the run's own dir)."""
    if args.run_id:
        return args.run_id
    from coordinator_core.ops.dispatch_emit import stranded_sibling

    out_dir = Path(args.out).resolve().parent
    return out_dir.name if (out_dir / stranded_sibling.TOUCHED_FILE).is_file() else None


def _declared_run(args) -> Optional[str]:
    """The run whose manifest declares the writes the overlay carries: `--run-id`, else the `--out` directory's
    name when that directory or the run's record directory (a halted run's record is in `state/warp`) holds a
    manifest. Kept apart from `_run_id`, which also narrows the recorded-blob overlay."""
    if args.run_id:
        return args.run_id
    out_dir = Path(args.out).resolve().parent
    if (out_dir / "manifest.json").is_file():
        return out_dir.name
    root, _error = _leg_root(args.repo_root)
    if root is None:
        return None
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        held = (record_dir(root, out_dir.name) / "manifest.json").is_file()
    except ValueError:
        return None
    return out_dir.name if held else None


def argv_defect(out: str, flag: str, message: str) -> int:
    """Engine defect: the leg's own argv was refused, so no test ran. Writes (and prints) an error verdict at `out`
    whose `zero_run_cause` is `ZERO_RUN_ARGV_DEFECT` and `rejected_flag` names `flag`; returns `EXIT_USAGE`."""
    verdict = test_leg_freshness.stamp(
        {"status": "error", "status_after": "fail", "tests_run": 0, "tests_failed": 0,
         ltt.ZERO_RUN_CAUSE_KEY: ZERO_RUN_ARGV_DEFECT, "rejected_flag": flag, "summary": message,
         "failing_detail": [{"node_id": "test_leg_run", "message": message}], "over_budget": False},
        measured_at=datetime.now(timezone.utc).isoformat(), head_sha=None)
    dest = Path(out)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(verdict) + "\n", encoding="utf-8")
    print(json.dumps(verdict))
    print(f"test_leg_run: engine defect, {message}\n{USAGE}", file=sys.stderr)
    return EXIT_USAGE


def _not_applicable_leg(args) -> Optional[int]:
    """EXIT_OK after writing a not-applicable verdict when the run records `no_test_target` and the call named no
    target: the run has no test surface, so the leg is skipped rather than refused. None otherwise."""
    root, _error = _leg_root(args.repo_root)
    held = _no_test_target(root, _run_id(args)) if root is not None else None
    if held is None:
        return None
    verdict = test_leg_freshness.stamp(
        {"status": "pass", "status_after": "pass", "tests_run": 0, "tests_failed": 0, "failing": [],
         "failing_detail": [], "not_applicable": True, "over_budget": False,
         "summary": "test leg not applicable: " + str(held.get("reason") or "no_test_target")},
        measured_at=datetime.now(timezone.utc).isoformat(), head_sha=None)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(verdict) + "\n", encoding="utf-8")
    print(json.dumps(verdict))
    return EXIT_OK


def _read_or_produce_measured_rev(root: Path, run_id: str) -> tuple[Optional[bytes], Optional[str]]:
    """`(bytes, None)` of the run's `measured-rev.json`; an absent record is produced through the
    `dispatch.measured_rev` handler over the manifest's declared paths and re-read. `(None, reason)` when it cannot
    be produced (the caller then tests git HEAD). A malformed record is returned as read, for the caller to refuse."""
    from coordinator_core.ops.dispatch_emit import measured_rev
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

    path = measured_rev_record_path(root, run_id)
    try:
        return path.read_bytes(), None
    except FileNotFoundError:
        pass
    paths = cov._manifest_declared_paths(path.with_name("manifest.json"))
    if paths is None:
        return None, "manifest carries no review_declared_paths; the run's write set is undeclared"
    reply = measured_rev._handler({"run_id": run_id, "paths": paths}, root)
    if isinstance(reply, dict) and reply.get("refused"):
        return None, str(reply.get("error") or reply["refused"])
    try:
        return path.read_bytes(), None
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"


def main(argv: list[str]) -> int:
    """Run the leg inside one `call_io_scope`, so the co-tenant claim index and each holder's liveness are read once per leg and never outlive it."""
    from coordinator_core.git import call_io_scope

    with call_io_scope.call_io_scope():
        return _main(argv)


def _main(argv: list[str]) -> int:
    argv = list(argv)
    if "--" not in argv:
        print(f"test_leg_run: bad arguments\n{USAGE}", file=sys.stderr)
        return EXIT_USAGE
    cut = argv.index("--")
    targets = argv[cut + 1:]
    try:
        args, unknown = _parser().parse_known_args(argv[:cut])
    except ValueError:
        args, unknown = None, []
    if args is not None and unknown:
        flag = next((t for t in unknown if t.startswith("-")), unknown[0])
        return argv_defect(args.out, flag, f"test_leg_run rejected its own argv: unrecognized argument {flag}")
    if args is not None and not targets and not args.base_sha and not args.measured:
        not_applicable = _not_applicable_leg(args)
        if not_applicable is not None:
            return not_applicable
    if args is None or (not targets and not args.base_sha):
        print(f"test_leg_run: bad arguments\n{USAGE}", file=sys.stderr)
        return EXIT_USAGE
    if args.measured_tree and (args.touched or not re.fullmatch(r"[0-9a-f]{40}", args.head_sha or "")):
        print("--measured-tree requires a full --head-sha and a test leg without --touched", file=sys.stderr)
        return EXIT_USAGE
    budget_s = args.budget_s if args.budget_s is not None else TEST_LEG_MINUTES_BUDGET * 60.0
    root, root_error = _leg_root(args.repo_root)
    if root is None:
        refused = test_leg_freshness.stamp(
            {"status": "error", "status_after": "error", "tests_run": 0, "zero_run_cause": ZERO_RUN_NO_REPO,
             "error": root_error, "over_budget": False},
            measured_at=datetime.now(timezone.utc).isoformat(), head_sha=None)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(refused) + "\n", encoding="utf-8")
        print(json.dumps(refused))
        return EXIT_USAGE
    cwd = str(root)
    removed: list[str] = []
    git_head_refusal: Optional[str] = None
    if args.measured:
        measured_at, head_at_start = datetime.now(timezone.utc).isoformat(), None
    else:
        measured_at, head_at_start = test_leg_freshness.started_stamp(root, args.head_sha)
    if args.measured:
        from coordinator_core.ops._path_guard import safe_id
        from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

        try:
            if not args.run_id or not safe_id(args.run_id) or args.touched or args.head_sha:
                raise ValueError("expected --run-id with no conflicting revision or touched-path override")
            raw, refusal = _read_or_produce_measured_rev(root, args.run_id)
            if raw is None:
                head_at_start = args.head_sha = cov._commit_sha(root, "HEAD")
                removed, args.measured, git_head_refusal = [], False, refusal
                print(f"test_leg_run: measured-rev refused ({refusal}); testing git-head {head_at_start}",
                      file=sys.stderr)
            else:
                record = json.loads(raw)
                sha = record.get("sha") if isinstance(record, dict) else None
                if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha):
                    raise ValueError("missing measured commit SHA")
                head_at_start = args.head_sha = sha
                held = record.get("removed")
                removed = [r for r in held if isinstance(r, str)] if isinstance(held, list) else []
        except (OSError, ValueError, cov.ExportError) as exc:
            error = test_leg_freshness.stamp(
                {"status": "error", "tests_run": 0, "tests_failed": 0, "summary": str(exc)},
                measured_at=measured_at, head_sha=None)
            dest = Path(args.out)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(error) + "\n", encoding="utf-8")
            return EXIT_USAGE
    derived = not targets
    if derived:
        targets = _derive_targets(args.base_sha, args.head_sha, cwd)
    if not targets:
        refused = test_leg_freshness.stamp(
            {"status": "error", "status_after": "fail", "tests_run": 0, "zero_run_cause": ltt.ZERO_RUN_EMPTY,
             "failing_detail": [{"node_id": "test_leg_run", "message": "no test target given and none derivable "
                                 f"from the diff {args.base_sha}..{args.head_sha or 'HEAD'}"}],
             "over_budget": False},
            measured_at=measured_at, head_sha=head_at_start)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(refused) + "\n", encoding="utf-8")
        print(json.dumps(refused))
        return EXIT_USAGE
    exact_run = _declared_run(args)
    exact_pin, exact_refusal = _exact_gate(root, exact_run, targets if not derived else ())
    exact_skipped: list[str] = []
    if exact_refusal is None and exact_pin is not None and derived:
        from coordinator_core.ops.dispatch_emit import exact_tests as _exact

        listed = [t for t in targets if _exact.covers(exact_pin, t)]
        exact_skipped = [t for t in targets if t not in listed]
        targets = listed
        if not targets:
            exact_refusal = _exact_error(ZERO_RUN_EXACT_EMPTY, "no derived target is in the run's exact test list",
                                         not_run=_exact_skip_entries(exact_skipped))
    if exact_refusal is not None:
        refused = test_leg_freshness.stamp(exact_refusal, measured_at=measured_at, head_sha=head_at_start)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(refused) + "\n", encoding="utf-8")
        print(json.dumps(refused))
        return EXIT_USAGE
    prior = _prior_record(Path(args.out))
    from coordinator_core.ops.dispatch_emit import test_result_reuse

    reuse_run = _declared_run(args) if not (args.touched or args.measured_tree) else None
    _BOUNDED_PHASES.clear()
    _PRE_PYTEST_DEADLINE[:] = [time.monotonic() + budget_s * PRE_PYTEST_SHARE]
    reuse_extra = [f"removed:{r}" for r in removed]
    try:
        reuse_key = _bounded_stage(
            "reuse_key", test_result_reuse.key_for,
            root, reuse_run, targets, head_sha=head_at_start, extra=reuse_extra)
    except cov.ExportError:  # an unfinished key reads as an unreadable input: no reuse
        reuse_key = None
    node_only = test_result_reuse.node_only(targets)
    held = test_result_reuse.lookup(root, reuse_run, reuse_key, base_sha=args.base_sha, node_only=node_only)
    if held is not None:
        result = {**held, "reused": True}
        _fold_not_found(result, measured=args.measured, touched=args.touched)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result) + "\n", encoding="utf-8")
        print(json.dumps(result))
        return EXIT_OK
    actual_head_before = git_state.head_sha(root, fresh=True) if node_only else None
    _NODE_OUTCOMES.clear()
    fire_token = _FIRE.set(_take_fire(root, _declared_run(args)))
    try:
        result = run(targets, base_sha=args.base_sha, head_sha=args.head_sha,
                     base_export_out=args.base_export_out, budget_s=budget_s, cwd=cwd, touched=args.touched,
                     run_id=_run_id(args), measured=args.measured or args.measured_tree,
                     declared_run=_declared_run(args), removed=removed,
                     exact_run=exact_run if exact_pin is not None else None)
    finally:
        _FIRE.reset(fire_token)
    if exact_skipped:
        result["not_run"] = [*(result.get("not_run") or []), *_exact_skip_entries(exact_skipped)]
    folded = _fold_not_found(result, measured=args.measured or args.measured_tree, touched=args.touched)
    if derived:
        result["derived_targets"] = targets
    if git_head_refusal is not None:
        result["measured_rev_source"] = "git-head"
        result["measured_rev_refused"] = git_head_refusal
    if _BOUNDED_PHASES:
        result["pre_pytest_bounded"] = list(dict.fromkeys(_BOUNDED_PHASES))
    mirror_head = (result.get("own_tree") or {}).get("at") if isinstance(result.get("own_tree"), dict) else None
    try:
        if args.head_sha and not args.touched and not args.measured_tree:
            seal_receipt(result, measured_rev=cov._commit_sha(root, args.head_sha),
                         actual_head=cov._commit_sha(root, mirror_head or "HEAD"))
        else:
            seal_receipt(result, measured_rev=None, actual_head=None)
    except cov.ExportError as exc:
        result["revision_check_skipped"] = f"{type(exc).__name__}: {exc}"
    except ValueError as exc:
        result.update(status_after="fail", incomplete_evidence=str(exc))
    _flag_fixture_edits(result, prior, root, _run_id(args) or _declared_run(args), measured_at)
    mirror = result.get("own_tree")
    mirror_at = mirror.get("at") if isinstance(mirror, dict) else None
    result.update(test_leg_freshness.stamp({}, measured_at=measured_at, head_sha=mirror_at or head_at_start))
    if node_only:
        if (not actual_head_before or actual_head_before != result["head_sha"]
                or git_state.head_sha(root, fresh=True) != actual_head_before):
            result["pytest_node_evidence"] = None
        else:
            result.setdefault("pytest_node_evidence", None)
    if result.get("tests_run") and result.get("status_after") == "pass" and not result.get("over_budget"):
        if not derived:
            result = stamp_green_leg(result, root, targets)
        result.setdefault(TESTS_RAN_AT_KEY, datetime.now(timezone.utc).isoformat())
    own_tree_current = args.measured or mirror_at is None or mirror_at == head_at_start
    graded = "incomplete_evidence" not in result
    # A folded verdict answers only a leg that asked for those ids: never replayed to a measured one.
    if (graded and not folded and not result.get("over_budget") and not result.get(EXPORT_FAILED_KEY)
            and own_tree_current):
        test_result_reuse.record(root, reuse_run, reuse_key, result, base_sha=args.base_sha, targets=targets,
                                 nodes=dict(_NODE_OUTCOMES), extra=reuse_extra)
    body = json.dumps(result)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(body + "\n", encoding="utf-8")
    if "pytest_phases" in result:
        relay = {**result, "pytest_phases": [
            {key: value for key, value in phase.items() if key not in ("stdout", "encoding")}
            for phase in result["pytest_phases"]
        ]}
        body = json.dumps(relay)
    print(body)
    return EXIT_TIMEOUT if result["over_budget"] else EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
