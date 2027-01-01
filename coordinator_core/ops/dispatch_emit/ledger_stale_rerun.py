"""Rerun the scoped tests of a ledger row whose writes post-date the run's test leg, and record a green result.

The record is the shape `test_leg_run.main` writes, stamped by `test_leg_freshness`, in its own file
(`ledger_test_freshness.STALE_RERUN_RECORD_NAME`) beside `measured-rev.json`; the wider `test-leg.json` is
never written. A red, errored, over-budget, unmeasured or zero-test run writes nothing.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Mapping, Optional, Sequence

RERUN_BUDGET_S = 100.0

#: Seconds a warm land waits on the detached rerun before answering "still running"; well inside the 30s op.
WARM_WAIT_S = 12.0

#: A detached rerun that left no result this long after it started is dead; a later land starts a fresh one.
PENDING_TTL_S = RERUN_BUDGET_S + 60.0

RESULT_NAME = "stale-rerun.json"
PENDING_NAME = "stale-rerun.pending.json"

#: Field on a `ledger-unmet` land reply naming a detached rerun still running: `{run_id, writes, retry_after_s}`.
PENDING_REPLY_KEY = "stale_rerun_pending"

#: Off-engine waits a commit stage spends on a pending rerun before the run halts.
STALE_RERUN_MAX_WAITS = 2

#: Seconds between result polls in `wait_for_result`.
WAIT_POLL_S = 1.0


_JS_TEST_RE = re.compile(r"(\.(test|spec)\.(js|jsx|ts|tsx|mjs|cjs)$)|(/__tests__/.+\.(js|jsx|ts|tsx|mjs|cjs)$)", re.IGNORECASE)

#: Detail of the refusal for a row that writes no testable file and declares no test target.
NO_TESTABLE_WRITE = (
    "no testable write: the row writes no python, Pester (.Tests.ps1) or JS test file and declares no test target"
)


def _is_testable_write(path: str) -> bool:
    """True for a python file, a Pester spec (`.Tests.ps1`) or a JS/TS test file."""
    from coordinator_core.ops.pester_test_runner import is_pester_target

    return path.endswith(".py") or is_pester_target(path) or bool(_JS_TEST_RE.search(path))


def _declared_targets(root: Path, run_id: str) -> list[str]:
    """The run's declared `test_targets` (manifest-declared and `workflow.revise`-supplied); empty when none are readable."""
    found: list[str] = []
    try:
        from coordinator_core.ops import test_leg_run

        found.extend(test_leg_run._leg_declared_targets(Path(root), run_id))
    except Exception:  # noqa: BLE001 -- an unreadable manifest declares nothing
        pass
    try:
        from coordinator_core.ops.dispatch_emit import run_test_targets
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        found.extend(run_test_targets.read([record_dir(Path(root), run_id)]))
    except Exception:  # noqa: BLE001 -- no supplied-targets record declares nothing
        pass
    return found


def _testable_writes(writes: Sequence[str], declared: Sequence[str] = ()) -> list[str]:
    """The files a rerun can test: `.py`, `.Tests.ps1` and JS test writes, plus the run's `declared` test targets.

    A declared target keeps its `::node` suffix; paths are normalised to forward slashes and deduped."""
    out = {s for s in (str(w).replace("\\", "/") for w in writes) if _is_testable_write(s)}
    out.update(s for s in (str(t).replace("\\", "/") for t in declared) if s and not s.startswith("-"))
    return sorted(out)


def _run_targets(root: Path, run_id: str, writes: Sequence[str]) -> tuple[list[str], list[dict]]:
    """`(targets, not_run)`: `_testable_writes` narrowed by the run's exact test list. A production `.py` write stays
    (the leg derives its tests and narrows them itself); every test target the list leaves out is a `not_run`
    entry. A run with no pin, or an unreadable one (no target; `_empty_refusal` says why), is unchanged or empty."""
    from coordinator_core.ops.dispatch_emit import exact_tests

    found = _testable_writes(writes, _declared_targets(root, run_id))
    try:
        pin = exact_tests.read_pin(Path(root), run_id)
    except exact_tests.ExactTestsPinError:
        return [], []
    if pin is None:
        return found, []
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import _is_test_path
    from coordinator_core.ops.dispatch_emit.retest_targeted import narrow_to_run_pin

    product = [p for p in found if p.endswith(".py") and "::" not in p and not _is_test_path(p)]
    listed, skipped = narrow_to_run_pin(Path(root), run_id, [p for p in found if p not in product])
    return sorted({*product, *listed}), skipped


def _empty_refusal(root: Path, run_id: str, skipped: Sequence[dict]) -> dict:
    """The not-green answer for a run with nothing to rerun: its unreadable exact pin, every target outside its
    exact test list (carrying `not_run`), else `NO_TESTABLE_WRITE`."""
    from coordinator_core.ops.dispatch_emit import exact_tests

    try:
        exact_tests.read_pin(Path(root), run_id)
    except exact_tests.ExactTestsPinError as exc:
        return _refusal(f"the run's exact test pin could not be read: {exc}"[:300])
    if skipped:
        return {**_refusal(f"{exact_tests.SKIP_REASON}: " + ", ".join(e["test"] for e in skipped)), "not_run": list(skipped)}
    return _refusal(NO_TESTABLE_WRITE)


def _python_writes(writes: Sequence[str]) -> list[str]:
    """`_testable_writes` over the written paths alone (no declared targets); the name `land_run` still calls."""
    return _testable_writes(writes)


#: Characters of the test process's output a refusal carries as `stderr_tail`.
STDERR_TAIL_CHARS = 1200


def _refusal(detail: str, failing: Sequence[str] = ()) -> dict:
    """A not-green answer; a refusal that ran no test process carries `exit_code: None` and `detail` as its tail."""
    return {"green": False, "failing": list(failing), "detail": detail, "exit_code": None, "stderr_tail": detail}


def _failure_detail(result: Mapping) -> dict:
    """`{exit_code, stderr_tail, failing}` of a not-green leg `result`, read from what `test_leg_run` recorded.

    `exit_code` is `pytest_exit_code`, else the last phase's. `stderr_tail` is the last `STDERR_TAIL_CHARS` of the
    joined phase stderr; a process that wrote none to stderr falls back to its stdout, then to the leg's own
    failure messages and summary. `failing` is the failing ids, else the `failing_detail` node ids, else `["pytest"]`.
    """
    phases = [p for p in result.get("pytest_phases") or [] if isinstance(p, Mapping)]
    code = result.get("pytest_exit_code")
    if not isinstance(code, int) or isinstance(code, bool):
        code = next((p["exit_code"] for p in reversed(phases)
                     if isinstance(p.get("exit_code"), int) and not isinstance(p.get("exit_code"), bool)), None)
    details = [d for d in result.get("failing_detail") or [] if isinstance(d, Mapping)]
    sources = (
        "\n".join(str(p.get("stderr") or "") for p in phases),
        "\n".join(str(p.get("stdout") or "") for p in phases),
        "\n".join(str(d.get("message") or "") for d in details),
        str(result.get("summary") or ""),
    )
    tail = next((s.strip()[-STDERR_TAIL_CHARS:] for s in sources if s.strip()), "")
    failing = [str(i) for i in result.get("failing") or []] or [str(d["node_id"]) for d in details if d.get("node_id")]
    return {"exit_code": code, "stderr_tail": tail, "failing": failing or ["pytest"]}


def _unmeasured_cause(result: Mapping) -> Optional[str]:
    """Why `result` is not a green measured leg, None when it is one."""
    if result.get("over_budget"):
        return "the rerun went over budget"
    if result.get("status_after") not in ("pass", "pass-with-skips"):
        cause = result.get("zero_run_cause") or result.get("summary") or "the scoped tests did not pass"
        return f"the rerun is not green: {cause}"
    ran = result.get("tests_run")
    if not isinstance(ran, int) or isinstance(ran, bool) or ran <= 0:
        return "the rerun collected zero tests"
    if result.get("failing"):
        return "the rerun names failing tests"
    return None


def _excuse_red_at_base(result: Mapping) -> dict:
    """`result` with its failing nodes that were measured red at base dropped, passing when none remain.

    A node counts only when measured red at base and not run-caused or unverified at base; a revision
    mismatch, over-budget or zero-run result is returned unchanged."""
    out = dict(result)
    failing = [str(n) for n in result.get("failing") or ()]
    if not failing or result.get("incomplete_evidence") or result.get("over_budget"):
        return out
    red_at_base = {str(n) for n in result.get("pre_existing") or ()}
    red_at_base -= {str(n) for n in result.get("run_caused") or ()}
    red_at_base -= {str(n) for n in result.get("unverified_at_base") or ()}
    own = [n for n in failing if n not in red_at_base]
    ran = result.get("tests_run")
    if own or not isinstance(ran, int) or isinstance(ran, bool) or ran <= 0:
        return out
    out.update(status_after="pass", failing=[], failing_detail=[], excused_red_at_base=failing)
    return out


def _drop_non_gating(result: Mapping, root: Path) -> tuple[dict, list[str]]:
    """`(result, designed_red)`: `result` with its failing non-gating nodes (any `NON_GATING_MARKERS` tier) dropped.

    The result passes when only non-gating nodes failed and tests ran; an over-budget or zero-run result is
    otherwise unchanged. A node whose module cannot be read is not non-gating and stays failing.
    """
    from coordinator_core.ops.review_test_blocker import non_gating_ids

    out = dict(result)
    failing = [str(n) for n in result.get("failing") or ()]
    designed = non_gating_ids(failing, str(root)) if failing else []
    if not designed:
        return out, []
    gone = set(designed)
    remaining = [n for n in failing if n not in gone]
    out["failing"] = remaining
    out["failing_detail"] = [
        d for d in result.get("failing_detail") or ()
        if not (isinstance(d, Mapping) and str(d.get("node_id")) in gone)
    ]
    ran = result.get("tests_run")
    if not remaining and not result.get("over_budget") and isinstance(ran, int) and not isinstance(ran, bool) and ran > 0:
        out["status_after"] = "pass"
    return out, designed


def _foreign_dependency(result: Mapping) -> Optional[dict]:
    """`{"peer_path": ...}` when `result` is a zero-run caused only by a peer's dirty file, else None."""
    from coordinator_core.ops.dispatch_emit.landing_targeted_tests import ZERO_RUN_FOREIGN_DEPENDENCY

    if result.get("zero_run_cause") != ZERO_RUN_FOREIGN_DEPENDENCY or result.get("over_budget"):
        return None
    split = result.get("foreign_split")
    peer = split.get("peer_path") if isinstance(split, Mapping) else None
    if not isinstance(peer, str) or not peer or result.get("failing"):
        return None
    return {"peer_path": peer}


def _test_writes(py: Sequence[str]) -> list[str]:
    """The test files among python writes `py`."""
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import _is_test_path

    return [w for w in py if w.endswith(".py") and "::" not in w and _is_test_path(w)]


def _collected_nothing(result: Mapping) -> bool:
    """True when `result` is a clean leg that ran no test and failed none (the touched leg deselects tiers)."""
    ran = result.get("tests_run")
    return (
        not result.get("over_budget") and not result.get("failing")
        and (not isinstance(ran, int) or isinstance(ran, bool) or ran <= 0)
        and not _foreign_dependency(result) and not _is_process_error(result)
    )


def _is_process_error(result: Mapping) -> bool:
    """True when `result` is a host pytest-process-error zero-run: no failing test, within budget."""
    from coordinator_core.ops.dispatch_emit.landing_targeted_tests import ZERO_RUN_PROCESS_ERROR

    return (
        result.get("zero_run_cause") == ZERO_RUN_PROCESS_ERROR
        and not result.get("failing")
        and not result.get("over_budget")
    )


def rerun_stale_tests(root: Path, run_dir: Path, run_id: str, writes: Sequence[str]) -> dict:
    """Run the tests scoped to `writes` and, when green, stamp a `stale-rerun-leg.json` for `run_id`.

    Returns `{"green": bool, "failing": [node ids], "detail": str}`. Contract: the testable set is `_testable_writes`
    (`.py`, `.Tests.ps1` and JS test writes plus the run's declared test targets). Python writes run as touched
    (the touched tests and the direct importers of each touched module, run in the working tree); every other
    testable file is handed to the leg as a target for its Pester or JS runner. An empty touched leg falls back to
    named python test files within the remaining budget. A row with an empty testable set has nothing to run and
    is not green; a leg that ran no test over the set is not green. The leg record
    lands at `measured_rev_record_path(root, run_id).parent`; `run_dir` names the run's working directory
    and is read only for the report. Never raises: any failure to measure is a not-green result.
    """
    from coordinator_core.ops import test_leg_run
    from coordinator_core.ops.dispatch_emit import test_leg_freshness
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import STALE_RERUN_RECORD_NAME, TESTS_RAN_AT_KEY

    root = Path(root)
    py, not_run = _run_targets(root, run_id, writes)
    if not py:
        return _empty_refusal(root, run_id, not_run)
    touched = [w for w in py if w.endswith(".py") and "::" not in w]
    direct = [w for w in py if w not in touched]
    try:
        out = measured_rev_record_path(root, run_id).parent / STALE_RERUN_RECORD_NAME
        measured_at, head_at_start = test_leg_freshness.started_stamp(root, None)
        began = time.monotonic()

        def _leg(budget_s: float) -> Mapping:
            return test_leg_run.run(
                list(direct), base_sha="HEAD", head_sha=None, base_export_out=None, budget_s=budget_s,
                cwd=str(root), touched=touched, run_id=run_id, declared_run=run_id, exact_run=run_id,
            )

        result = _leg(RERUN_BUDGET_S)
        if _is_process_error(result):
            result = _leg(max(RERUN_BUDGET_S - (time.monotonic() - began), 1.0))
        tests = _test_writes(py)
        if tests and _collected_nothing(result):
            remaining = RERUN_BUDGET_S - (time.monotonic() - began)
            if remaining > 0:
                # The public runner retries a zero-test verdict over the named test files.
                result = test_leg_run._run_once(
                    tests, base_sha=None, head_sha=None, base_export_out=None, budget_s=remaining,
                    cwd=str(root), run_id=run_id, declared_run=run_id,
                )
                if result.get("own_tree_skipped"):
                    return _refusal(f"the named rerun could not use the run-owned mirror: {result['own_tree_skipped']}")
    except Exception as exc:  # noqa: BLE001 -- an unmeasurable rerun is a refusal, never a crash
        return _refusal(f"the rerun could not run: {type(exc).__name__}: {exc}"[:300])
    result = _excuse_red_at_base(result)
    result, designed_red = _drop_non_gating(result, root)
    failing = [str(i) for i in result.get("failing") or []]
    from coordinator_core.ops.dispatch_emit import exact_tests

    skipped = [*not_run, *(e for e in result.get("not_run") or []
                           if isinstance(e, dict) and e.get("reason") == exact_tests.SKIP_REASON and e not in not_run)]
    counts = {"tests_run": result.get("tests_run"), "tests_failed": len(failing),
              **({"designed_red": designed_red} if designed_red else {}), **({"not_run": skipped} if skipped else {})}
    foreign = _foreign_dependency(result)
    cause = None if foreign else _unmeasured_cause(result)
    if cause is not None:
        found = _failure_detail(result)
        found = {k: v for k, v in found.items() if v or k == "exit_code"}
        refusal = {**_refusal(f"{cause} (run {run_id}, dir {run_dir})", failing), **counts, **found}
        if _is_process_error(result):
            refusal.update({"process_error": True, "zero_run_cause": result.get("zero_run_cause")})
        return refusal
    mirror = result.get("own_tree")
    mirror_at = mirror.get("at") if isinstance(mirror, dict) else None
    record = test_leg_freshness.stamp(dict(result), measured_at=measured_at, head_sha=mirror_at or head_at_start)
    record[TESTS_RAN_AT_KEY] = datetime.now(timezone.utc).isoformat()
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(record) + "\n", encoding="utf-8")
    except OSError as exc:
        return {**_refusal(f"the rerun was green but its leg record could not be written: {exc}"[:300]), **counts}
    if foreign:
        return {"green": True, "failing": [], "foreign_dependency": foreign, **counts,
                "detail": f"no test ran: depends on a peer's uncommitted {foreign['peer_path']} (zero_run_cause {result.get('zero_run_cause')})"}
    return {"green": True, "failing": [], **counts, "detail": f"{record['tests_run']} test(s) green over {', '.join(py)}"}


def _state_dir(root: Path, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

    return measured_rev_record_path(Path(root), run_id).parent


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, data: Mapping) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _usable_result(root: Path, run_id: str, py: Sequence[str]) -> Optional[dict]:
    """The detached rerun's finished result when it covers `py` and no write was edited after it started."""
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import last_edit_at, _parse_aware

    data = _read_json(_state_dir(root, run_id) / RESULT_NAME)
    if not data or data.get("abandoned") or sorted(data.get("writes") or []) != list(py):
        return None
    started = _parse_aware(data.get("started_at"))
    edited = last_edit_at(root, py)
    if started is None or (edited is not None and edited > started):
        return None
    found = {"green": bool(data.get("green")), "failing": list(data.get("failing") or []), "detail": str(data.get("detail") or "")}
    if data.get("designed_red"):
        found["designed_red"] = list(data["designed_red"])
    if not found["green"]:
        found.update({"exit_code": data.get("exit_code"), "stderr_tail": str(data.get("stderr_tail") or found["detail"])})
    if data.get("process_error"):
        found.update({"process_error": True, "zero_run_cause": data.get("zero_run_cause")})
    return found


#: Seconds a recorded owner start may differ from the pid's current create time before the pid reads as reused.
_OWNER_START_TOLERANCE_S = 2.0


def _owner_stamp(pid: int) -> dict:
    """The marker's owner fields for process `pid`: its pid and the instant that process started."""
    from coordinator_core.ask_spool.record import pid_create_time

    created = pid_create_time(pid)
    started = datetime.fromtimestamp(created, timezone.utc).isoformat() if created is not None else None
    return {"owner_pid": pid, "owner_started_at": started}


def _stamp_owner(state: Path, pid: int) -> None:
    """Record `pid` as the owner of the pending marker, when one is present. Never raises."""
    try:
        data = _read_json(state / PENDING_NAME)
        if data is not None:
            _write_json(state / PENDING_NAME, {**data, **_owner_stamp(pid)})
    except OSError:
        pass


def _abandonment(marker: Mapping) -> Optional[str]:
    """Why `marker` names no live rerun (dead owner, reused pid, passed deadline), None while one may be live.

    A pid whose liveness cannot be read is never judged dead on that alone: the deadline still bounds it.
    A marker written before owner and deadline were recorded is bounded by `started_at` plus `PENDING_TTL_S`.
    """
    from coordinator_core.ask_spool.record import pid_create_time, pid_state
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import _parse_aware

    now = datetime.now(timezone.utc)
    pid = marker.get("owner_pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        if pid_state(pid) is False:
            return f"its owner process {pid} is no longer running"
        recorded = _parse_aware(marker.get("owner_started_at"))
        current = pid_create_time(pid) if recorded is not None else None
        if recorded is not None and current is not None and current - recorded.timestamp() > _OWNER_START_TOLERANCE_S:
            return f"its owner pid {pid} now belongs to a different process (started after the rerun began)"
    deadline = _parse_aware(marker.get("deadline"))
    if deadline is None:
        started = _parse_aware(marker.get("started_at"))
        deadline = started + timedelta(seconds=PENDING_TTL_S) if started is not None else None
    if deadline is None:
        return "its marker records no deadline"
    if now > deadline:
        return f"its deadline {deadline.isoformat()} has passed"
    return None


def _record_abandoned(state: Path, marker: Mapping, py: Sequence[str], cause: str) -> str:
    """Remove the abandoned `marker` and leave a failed `stale-rerun.json` naming `cause`; the detail returned."""
    detail = f"the background rerun was abandoned: {cause}; a fresh rerun was started, re-send to re-judge"
    now = datetime.now(timezone.utc).isoformat()
    _write_json(
        state / RESULT_NAME,
        {**_refusal(detail), "abandoned": True, "writes": list(marker.get("writes") or py),
         "started_at": marker.get("started_at") or now, "finished_at": now,
         "owner_pid": marker.get("owner_pid"), "owner_started_at": marker.get("owner_started_at")},
    )
    (state / PENDING_NAME).unlink(missing_ok=True)
    return detail


def _spawn_detached(root: Path, run_dir: Path, run_id: str, py: Sequence[str]) -> bool:
    """One detached child running `main`; False when it could not be launched. Never raises."""
    import subprocess

    from coordinator_core.bash_guards._heavy_command_class import admit_before_spawn, register_spawn
    from coordinator_core.ops.ceremony import detached_spawn as ds

    try:
        exe = ds._resolve_python_exe()
        if not exe:
            return False
        admission = admit_before_spawn("ledger-stale-rerun-pytest", 0.9)
        if not admission.admitted:
            return False
        posix = hasattr(os, "fork")
        kwargs: dict = {"creationflags": 0 if posix else ds._windows_detached_flags(), "start_new_session": posix}
        argv = [exe, "-P", "-m", __name__, "--root", str(root), "--run-dir", str(run_dir), "--run-id", run_id, "--writes", *py]
        child = subprocess.Popen(
            argv, cwd=str(root), env=ds._child_env(str(root), None),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
            creationflags=kwargs.pop("creationflags", 0), **kwargs,
        )
    except Exception:  # noqa: BLE001 -- an unlaunchable rerun is a not-green answer, never a crash
        return False
    try:
        register_spawn(admission.key, admission.peak_gib, child.pid)
    except Exception:  # noqa: BLE001 -- the child is already running; a failed reservation never reports it unlaunched
        pass
    _stamp_owner(_state_dir(root, run_id), child.pid)
    return True


def rerun_deferred(
    root: Path, run_dir: Path, run_id: str, writes: Sequence[str], wait_s: float = WARM_WAIT_S,
) -> dict:
    """`rerun_stale_tests` run by a detached child so no pytest occupies the calling op.

    Reuses a finished result no write post-dates, else starts one child (none when a live one covers the same
    writes) and waits at most `wait_s` for its result. Returns `rerun_stale_tests`'s shape plus
    `pending: True` when the child is still running: a later call reads its result without a new run.
    A marker whose owner is dead or whose deadline has passed is removed and recorded as a failed rerun naming
    the cause; a fresh child is started and that failure (never `pending`) is returned.
    """
    root = Path(root)
    py, not_run = _run_targets(root, run_id, writes)
    if not py:
        return _empty_refusal(root, run_id, not_run)
    try:
        found = _usable_result(root, run_id, py)
        if found is not None:
            return found
        state = _state_dir(root, run_id)
        marker = _read_json(state / PENDING_NAME)
        cause = _abandonment(marker) if marker else None
        abandoned = _record_abandoned(state, marker, py, cause) if marker and cause else None
        live = bool(marker) and cause is None and sorted(marker.get("writes") or []) == py
        if not live:
            if abandoned is None:
                (state / RESULT_NAME).unlink(missing_ok=True)
            started = datetime.now(timezone.utc)
            _write_json(state / PENDING_NAME, {
                "writes": py, "started_at": started.isoformat(),
                "deadline": (started + timedelta(seconds=PENDING_TTL_S)).isoformat(),
                "owner_pid": None, "owner_started_at": None,
            })
            if not _spawn_detached(root, Path(run_dir), run_id, py):
                (state / PENDING_NAME).unlink(missing_ok=True)
                return _refusal(f"{abandoned}; the fresh rerun could not be started in the background" if abandoned
                                else "the rerun could not be started in the background")
            if abandoned is not None:
                return _refusal(abandoned)
        deadline = time.monotonic() + max(wait_s, 0.0)
        while True:
            found = _usable_result(root, run_id, py)
            if found is not None:
                return found
            if time.monotonic() >= deadline:
                return {**_refusal("the engine rerun is still running in the background"), "pending": True}
            time.sleep(0.25)
    except OSError as exc:
        return _refusal(f"the background rerun state could not be read or written: {exc}"[:300])


def wait_for_result(root: Path, run_id: str, writes: Sequence[str], timeout_s: float = PENDING_TTL_S) -> dict:
    """Block until the detached rerun of `run_id` over `writes` leaves a usable result, then return it.

    Never starts a rerun and never edits the marker. A result no write post-dates is returned as
    `{green, failing, detail}` (green or red). When the pending marker is gone with no usable result, its owner
    is dead or past its deadline, or `timeout_s` passes, returns a not-green `_refusal` carrying
    `unfinished: True` and the cause in `detail`.
    """
    root = Path(root)
    py, not_run = _run_targets(root, run_id, writes)
    if not py:
        return {**_empty_refusal(root, run_id, not_run), "unfinished": True}
    deadline = time.monotonic() + max(float(timeout_s), 0.0)
    while True:
        marker = _read_json(_state_dir(root, run_id) / PENDING_NAME)
        found = _usable_result(root, run_id, py)
        if found is not None:
            return found
        if not marker:
            recorded = _read_json(_state_dir(root, run_id) / RESULT_NAME) or {}
            why = str(recorded.get("detail") or "") if recorded.get("abandoned") else ""
            return {**_refusal(why or "no rerun is pending and none left a usable result for these writes"), "unfinished": True}
        cause = _abandonment(marker)
        if cause is not None:
            return {**_refusal(f"the background rerun was abandoned: {cause}"), "unfinished": True}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {**_refusal(f"the background rerun did not finish within {timeout_s:g}s"), "unfinished": True}
        time.sleep(min(WAIT_POLL_S, remaining))


def _wait_main(args) -> int:
    result = wait_for_result(Path(args.root), args.run_id, args.writes, args.timeout_s)
    print(json.dumps(result))
    if result.get("unfinished"):
        return 2
    return 0 if result.get("green") else 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Detached child entry: run the scoped tests and leave `stale-rerun.json` beside the leg record.

    With `--wait`, instead poll for that child's result: prints one JSON line, exits 0 green, 1 red, 2 when the
    rerun was abandoned, vanished or did not finish within `--timeout-s`.
    """
    import argparse

    ap = argparse.ArgumentParser(prog="ledger_stale_rerun")
    ap.add_argument("--root", required=True)
    ap.add_argument("--run-dir")
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--writes", nargs="+", required=True)
    ap.add_argument("--wait", action="store_true")
    ap.add_argument("--timeout-s", type=float, default=PENDING_TTL_S)
    args = ap.parse_args(argv)
    if args.wait:
        return _wait_main(args)
    if not args.run_dir:
        ap.error("--run-dir is required without --wait")
    root = Path(args.root)
    state = _state_dir(root, args.run_id)
    _stamp_owner(state, os.getpid())
    pending = _read_json(state / PENDING_NAME) or {}
    started_at = pending.get("started_at") or datetime.now(timezone.utc).isoformat()
    error: Optional[BaseException] = None
    try:
        result = rerun_stale_tests(root, Path(args.run_dir), args.run_id, args.writes)
    except BaseException as exc:  # noqa: BLE001 -- every exit leaves an outcome before the marker goes
        error = exc
        result = _refusal(f"the rerun crashed: {type(exc).__name__}: {exc}"[:300])
        result["error"] = result["detail"]
    try:
        finished_at = datetime.now(timezone.utc).isoformat()
        outcome = {**result, "writes": _run_targets(root, args.run_id, args.writes)[0],
                   "started_at": started_at, "finished_at": finished_at}
        ran = result.get("tests_run")
        if error is None and isinstance(ran, int) and not isinstance(ran, bool) and ran >= 1:
            outcome["tests_ran_at"] = finished_at
        _write_json(state / RESULT_NAME, outcome)
    finally:
        (state / PENDING_NAME).unlink(missing_ok=True)
    if error is not None and not isinstance(error, Exception):
        raise error
    return 0


if __name__ == "__main__":
    sys.exit(main())
