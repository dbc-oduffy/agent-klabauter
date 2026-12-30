"""Targeted-test verdict reading for the landing gate: ``Finding``, the carried or recorded verdict,
the targeted set, re-verify red findings, the retest remedy line and the in-run retest step. Lowest
module of the landing-integrity split; it imports no sibling at module level."""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Collection, Mapping, Optional, Sequence

TARGETED_TESTS_FAILED = "targeted-tests-failed"
#: Reported reason of a retest record that is not terminal yet; same value as ``land_remainder_contract.REFUSED_RETEST_PENDING``.
RETEST_PENDING = "retest-pending"
REVIEW_REVERIFY_FAILED = "review-reverify-failed"
REVERIFY_INDETERMINATE = "indeterminate"
REVIEW_REVERIFY_INDETERMINATE = "review-reverify-indeterminate"
REVERIFY_KEY = "reverify"
TARGETED_TESTS_PARAM = "targeted_tests"
NOT_RUN_CHECK = "not-run"
ZERO_FAIL_UNATTRIBUTED = "test-verdict-names-no-failure"
#: Test-verdict key holding the structured end-of-leg cause: ``{cause, tests_completed, node_in_progress, budget_s}``.
TIMEOUT_KEY = "timeout"
TIMEOUT_CAUSE_DEADLINE = "deadline"
TIMEOUT_CAUSE_KILLED = "killed"
#: Reason of the finding for a verdict whose leg ended at its deadline or by a kill: unfinished, not failed.
LEG_TIMED_OUT = "test-leg-timed-out"
INVARIANT_UNMEASURED = "invariant-unmeasured"
ZERO_FAIL_CHECK = "zero-fail-unattributed"
#: ``failed_targeted_tests`` check: owed ids no base check measured; the caller runs them, never refuses on them.
UNRUN_OWED = "unrun-owed"
#: ``failed_targeted_tests`` check: failing ids with no baseline evidence either way. Unknown, not caused:
#: the landing treats it like ``"pre-existing-only"`` (never refuses on it); the ids ride ``GateFindings.unknown_ids``.
UNKNOWN_ONLY = "unknown-only"

#: Retest-record key naming why a verify run executed zero tests, and its values.
ZERO_RUN_CAUSE_KEY = "zero_run_cause"
#: Test-verdict keys: importer tripwires that did not run, and the overrun flag both test legs stamp.
TRIPWIRES_NOT_RUN_KEY = "tripwires_not_run"
IMPORTER_OVERRUN_KEY = "importer_overrun"
ZERO_RUN_BUDGET = "budget-exhausted"
ZERO_RUN_COLLECTION = "collection-failure"
ZERO_RUN_PROCESS_ERROR = "pytest-process-error"
ZERO_RUN_EMPTY = "empty-selection"
#: The run's whole footprint lies in one registered sibling repo, so the home selection is empty by construction.
ZERO_RUN_FOREIGN_FOOTPRINT = "foreign-footprint"
ZERO_RUN_IMPORT_ERROR = "import-error"
ZERO_RUN_KILLED = "killed"
#: Equal to `halt_remedy_class.PACK_READ_STALL_HALT_KIND`, which imports too much to be read here.
ZERO_RUN_PACK_READ_STALL = "pack-read-stall"
ZERO_RUN_FOREIGN_DEPENDENCY = "uncommitted-foreign-dependency"
#: Engine-side: every handed target was absent from disk (evicted or parked by the run itself), so no pytest ran.
ZERO_RUN_MISSING_TARGET = "missing-target"
#: Pytest reported a handed target not found and ran zero tests: an engine path fault.
ZERO_RUN_ENGINE_PATH_FAULT = "engine-path-fault"
#: A selected test file is absent at the measured tree (removed, or never there): the verdict is indeterminate.
ZERO_RUN_SELECTED_TEST_MISSING = "selected-test-missing"
#: The interpreter the leg runs cannot import a plugin the repo's own pytest ``addopts`` needs; no pytest spawned.
ZERO_RUN_MISSING_PLUGIN = "missing-plugin"
#: The repo-pinned interpreter cannot import a third-party module the repo's tests need, so no test ran.
ZERO_RUN_INTERPRETER_MISMATCH = "interpreter-mismatch"
#: The leg's deadline expired with no test collected, so nothing ran (not a slow test, not a timeout).
ZERO_RUN_ZERO_COLLECTED = "zero-collected"
#: Every clean-mirror slot stayed held through the leg budget: an infra wait to resume, kept out of ZERO_COLLECTED_CAUSES.
ZERO_RUN_MIRROR_BUSY = "mirror_busy"
#: A test leg still running at its cap with zero tests completed (peer load, not a test result): a bounded re-run, never a halt.
ZERO_RUN_CAP_HIT = "not_run_still_running_at_cap"
_ZERO_RUN_CAUSES = {
    ZERO_RUN_CAP_HIT: "the leg was still running at its cap with no test completed, so no test ran (peer load; a bounded re-run, not a test failure)",
    ZERO_RUN_MIRROR_BUSY: "every clean-mirror slot stayed held through the leg budget, so no test ran (an infra wait to resume, not a test failure)",
    ZERO_RUN_ZERO_COLLECTED: "the deadline expired before pytest collected any test, so no test ran",
    ZERO_RUN_INTERPRETER_MISMATCH: "the pinned test interpreter cannot import the repo's declared dependencies, so no test ran (test_infra: fix the interpreter pin, not a test failure)",
    ZERO_RUN_MISSING_PLUGIN: "the test interpreter lacks a pytest plugin the repo's addopts requires, so no pytest ran (test_infra: provision the plugin, not a test failure)",
    ZERO_RUN_MISSING_TARGET: "every target path was absent from disk, so no test ran (an engine-side fault, not a test failure)",
    ZERO_RUN_ENGINE_PATH_FAULT: "pytest reported a target not found and ran zero tests: an engine path fault, not test infra or a code failure",
    ZERO_RUN_SELECTED_TEST_MISSING: "a selected test file is absent at the measured tree, so the verdict is indeterminate (not a test failure)",
    ZERO_RUN_KILLED: "the test process was killed before any test completed",
    ZERO_RUN_PACK_READ_STALL: "a git pack read passed its deadline before any test completed (slow disk; re-run, not a test failure)",
    ZERO_RUN_BUDGET: "the verify budget was spent before any test ran",
    ZERO_RUN_COLLECTION: "pytest collection failed, so no test ran",
    ZERO_RUN_PROCESS_ERROR: "pytest exited unsuccessfully without a collection error",
    ZERO_RUN_EMPTY: "the selection collected no tests",
    ZERO_RUN_FOREIGN_FOOTPRINT: "the whole footprint lies in one sibling repo, so no home test applies (the owner repo's tests are measured there)",
    ZERO_RUN_FOREIGN_DEPENDENCY: "a committed hunk imports a name defined only in a peer's uncommitted change, so no test ran",
    ZERO_RUN_IMPORT_ERROR: "an engine module failed to import, so no test ran (a dirty tree path, not a test failure)",
}

RETEST_LAUNCHER = "emit-dispatch-workflow --retest-targeted"
NO_NODE_RECORDED = "no node recorded"
RETEST_ATTEMPTS_PARAM = "retest_attempts"
RETEST_WITNESS_PARAM = "retest_witness"


@dataclass(frozen=True)
class Finding:
    """One refused landing path: the repo-relative path, the reason name, and a one-line detail.
    ``forced_exit_cause`` is the structured cause of a forced-rc synthetic failure (``forced_exit_cause_read``),
    empty on every other finding."""

    path: str
    reason: str
    detail: str
    forced_exit_cause: str = ""


def tests_failed_finding(path: str, detail: str) -> Finding:
    """The ``targeted-tests-failed`` finding. The remedy is ``retest_step`` (the run retests in-run); this
    finding is the refusal only once that remedy is spent, so it is built as the halt of ``remedy_or_halt``."""
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import remedy_or_halt

    return remedy_or_halt(TARGETED_TESTS_FAILED, _in_leg_attempt, lambda _f: Finding(path, TARGETED_TESTS_FAILED, detail))


def peer_hunk_owners(measured: Optional[Mapping]) -> dict[str, str]:
    """`{declared path: owning run id}` for the paths the measured-rev record found carrying a peer run's
    uncommitted hunks (`peer_hunks`), split out or not. Empty for no record or no peer hunks. Consumer: `landing_integrity._landing_test_gate`."""
    peers = measured.get("peer_hunks") if isinstance(measured, Mapping) else None
    if not isinstance(peers, Mapping):
        return {}
    return {str(p): str(v.get("owner")) for p, v in peers.items() if isinstance(v, Mapping) and v.get("owner")}


def tag_findings_with_peer_owners(findings: Sequence[Finding], owners: Mapping[str, str]) -> list[Finding]:
    """`findings` with each ``targeted-tests-failed`` finding tagged by the peer runs whose uncommitted hunks
    sit in the run's declared paths (`peer_hunk_owners`), so a red measured over a file a peer also edited
    names that run and does not read as caused by this one. Other findings pass through unchanged."""
    if not owners:
        return list(findings)
    who = "; ".join(f"{p} (run {o})" for p, o in sorted(owners.items()))
    note = f"declared paths carry another run's uncommitted hunks: {who}; the red may be the peer's, not caused by this run"
    return [
        replace(f, detail=f"{f.detail}; {note}" if f.detail else note) if f.reason == TARGETED_TESTS_FAILED else f
        for f in findings
    ]


#: Gate check when every red was waived on a green peer-free overlay verdict.
PEER_WAIVED_CHECK = "peer-hunks-waived"


def waive_peer_reds(
    findings: Sequence[Finding], owners: Mapping[str, str], seeds: Collection[str],
) -> tuple[list[Finding], list[Finding]]:
    """``(refusing, advisory)``: a ``TARGETED_TESTS_FAILED`` finding whose every test file is among the
    overlay's ``seeds`` (the files it ran and passed) moves to ``advisory`` carrying the peer note; any
    other finding, one naming no test file, or a file the overlay did not run stays refusing. Pure."""
    return _waive_ran_reds(findings, owners, seeds, None)


def split_peer_state(measured: Optional[Mapping]) -> tuple[bool, frozenset[str]]:
    """``(any_split, unsplit)``: whether the record's `peer_hunks` holds a ``split: true`` path, and the
    paths whose peer hunks are still in the candidate (``split`` anything but true). ``any_split`` with an
    empty ``unsplit`` is the every-peer-split case (the overlay holds HEAD plus the run's own hunks only)."""
    peers = measured.get("peer_hunks") if isinstance(measured, Mapping) else None
    if not isinstance(peers, Mapping):
        return False, frozenset()
    flags = {str(p): isinstance(v, Mapping) and v.get("split") is True for p, v in peers.items()}
    return any(flags.values()), frozenset(p for p, s in flags.items() if not s)


def waive_peer_reds_by_reach(
    findings: Sequence[Finding], owners: Mapping[str, str], seeds: Collection[str],
    unsplit: Collection[str], reach_of: Callable[[str], Collection[str]],
) -> tuple[list[Finding], list[Finding]]:
    """``(refusing, advisory)`` as `waive_peer_reds`, with one more bar: a red moves to ``advisory`` only when
    the reach of its test files (``reach_of(test file)``, a path set) holds no path of ``unsplit``, so a
    red that can read an unsplit peer path stays refusing. ``reach_of`` raising propagates. Pure."""
    bar = {norm_node_id(p) for p in unsplit}
    memo: dict[str, Collection[str]] = {}

    def clear_of_unsplit(files: Collection[str]) -> bool:
        for fl in files:
            if fl not in memo:
                memo[fl] = reach_of(fl)
            if bar.intersection(norm_node_id(p) for p in memo[fl]):
                return False
        return True

    return _waive_ran_reds(findings, owners, seeds, clear_of_unsplit)


def _waive_ran_reds(
    findings: Sequence[Finding], owners: Mapping[str, str], seeds: Collection[str],
    also: Optional[Callable[[Collection[str]], bool]],
) -> tuple[list[Finding], list[Finding]]:
    ran = {norm_node_id(s) for s in seeds}
    who = "; ".join(f"{p} (run {o})" for p, o in sorted(owners.items()))
    note = (
        f"declared paths carry another run's uncommitted hunks: {who}; the peer-free overlay verdict is green "
        "on HEAD plus this run's own hunks, so the red is the peer's, not caused by this run"
    )
    refusing: list[Finding] = []
    advisory: list[Finding] = []
    for f in findings:
        files = {_node_file(i) for i in _finding_node_ids(f)} or ({_node_file(f.path)} if f.path else set())
        if type(f) is Finding and f.reason == TARGETED_TESTS_FAILED and files and files <= ran and (also is None or also(files)):
            advisory.append(replace(f, detail=f"{f.detail}; {note}" if f.detail else note))
        else:
            refusing.append(f)
    return refusing, advisory


TEST_LEG_FILE = "test-leg.json"


def leg_predates_measured_rev(leg: Mapping, measured_path: Path) -> bool:
    """True when `leg` (a ``test-leg.json`` record) was taken before the run's ``measured-rev.json`` was
    written, so it measured a tree older than the one the landing grades. The leg's time is its own
    ``measured_at`` stamp (a naive stamp reads as UTC, as the writer emits), else the mtime of the
    ``test-leg.json`` beside ``measured_path``; False when either time is unreadable."""
    from datetime import datetime, timezone

    try:
        measured_at = measured_path.stat().st_mtime
        stamp = leg.get("measured_at")
        if isinstance(stamp, str) and stamp:
            parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            leg_at = (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
        else:
            leg_at = measured_path.with_name(TEST_LEG_FILE).stat().st_mtime
    except (OSError, ValueError):
        return False
    return leg_at < measured_at


MANAGED_TEMP_LEAK_PREFIX = "managed-temp leak: "
MANAGED_TEMP_LEAK_REASON = "managed-temp-leak"
_LEFT_BY = " left by "
_LEAK_RESIDUE_CAUSE = " left in session Temp"


def _leak_entry(message: str) -> str:
    """The leftover entry a leak message names (both ``test_leg_run`` forms)."""
    body = message[len(MANAGED_TEMP_LEAK_PREFIX):]
    if _LEFT_BY in body:
        return body.rpartition(_LEFT_BY)[0]
    return body.removesuffix(_LEAK_RESIDUE_CAUSE)


def managed_temp_leaks(leg: object) -> list[dict]:
    """The advisory entries (``advisory_entries`` shape, one per leaking test with all its leftover entries)
    of a ``test-leg.json`` whose only fault is session-Temp leaks; [] for any other record. Leak-only: the
    leg read fail with tests run, zero failed tests, no timeout, over-budget or incomplete-evidence mark, and
    every failing id carries only ``managed-temp leak:`` messages (no failing id without one, no message for
    an id outside ``failing``). Reads the record's fields only."""
    if not isinstance(leg, Mapping) or leg.get("status_after", leg.get("status")) != "fail":
        return []
    ran, failed = leg.get("tests_run"), leg.get("tests_failed")
    if not (isinstance(ran, int) and not isinstance(ran, bool) and ran > 0):
        return []
    if not (isinstance(failed, int) and not isinstance(failed, bool) and failed == 0):
        return []
    if leg.get(TIMEOUT_KEY) or leg.get("over_budget") or leg.get("incomplete_evidence"):
        return []
    failing, detail = leg.get("failing"), leg.get("failing_detail")
    if not (isinstance(failing, list) and failing and isinstance(detail, list) and detail):
        return []
    by_node: dict[str, list[str]] = {}
    for item in detail:
        node = item.get("node_id") if isinstance(item, Mapping) else None
        message = item.get("message") if isinstance(item, Mapping) else None
        if not (isinstance(node, str) and node and isinstance(message, str) and message.startswith(MANAGED_TEMP_LEAK_PREFIX)):
            return []
        by_node.setdefault(node, []).append(_leak_entry(message))
    if {str(i) for i in failing} != set(by_node) or len(failing) != len(set(map(str, failing))):
        return []
    return [
        {"path": node, "reason": MANAGED_TEMP_LEAK_REASON,
         "detail": "left in the session Temp: " + "; ".join(dict.fromkeys(entries))}
        for node, entries in by_node.items()
    ]


def unmeasured_finding(path: str, detail: str) -> Finding:
    """The ``invariant-unmeasured`` finding: no test ran or failed, so nothing was measured; ``detail`` keeps the retest remedy."""
    return Finding(path, INVARIANT_UNMEASURED, detail)


def zero_run_cause_note(record: Optional[Mapping], remedy: str) -> str:
    """The not-run receipt line for a retest ``record`` that names a known ``zero_run_cause``
    (cause, the record's ``reason``, ``remedy``); ``""`` when it names none, so the caller grades it as before."""
    cause = record.get(ZERO_RUN_CAUSE_KEY) if isinstance(record, Mapping) else None
    if not isinstance(cause, str) or cause not in _ZERO_RUN_CAUSES:
        return ""
    reason = record.get("reason") or record.get("note")
    err = record.get("import_error")
    if cause == ZERO_RUN_FOREIGN_DEPENDENCY and isinstance(err, Mapping) and err.get("symbol"):
        reason = f"'{err['symbol']}' defined only in uncommitted {err.get('source_path')}"
    return (f"verify ran 0 tests ({cause}: {_ZERO_RUN_CAUSES[cause]}"
            + (f"; {reason}" if reason else "") + f"); not a test failure; re-run: {remedy}")


def _in_leg_attempt(_n: int) -> Finding:
    raise RuntimeError("the in-run retest leg runs the remedy")


def reverify_failed_finding(path: str, detail: str) -> Finding:
    """The ``review-reverify-failed`` finding; the remedy is ``retest_step``, so this is the halt of ``remedy_or_halt``."""
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import remedy_or_halt

    return remedy_or_halt(
        REVIEW_REVERIFY_FAILED, _in_leg_attempt, lambda _f: Finding(path, REVIEW_REVERIFY_FAILED, detail),
    )


def reverify_indeterminate_finding(detail: str) -> Finding:
    """The ``review-reverify-indeterminate`` finding; the remedy is ``retest_step``, so this is the halt of ``remedy_or_halt``."""
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import remedy_or_halt

    return remedy_or_halt(
        REVIEW_REVERIFY_INDETERMINATE, _in_leg_attempt,
        lambda _f: Finding("", REVIEW_REVERIFY_INDETERMINATE, detail),
    )


#: Zero-run causes that are a collected-nothing failure of the run itself; a zero-collected review reverify is a
#: FAIL, never a pass, never indeterminate. ``empty-selection`` counts only with a recorded argv (pytest ran).
ZERO_COLLECTED_CAUSES = (ZERO_RUN_COLLECTION, ZERO_RUN_IMPORT_ERROR, "test_infra_failure", ZERO_RUN_MISSING_PLUGIN,
                         ZERO_RUN_INTERPRETER_MISMATCH, ZERO_RUN_ZERO_COLLECTED)


def is_zero_collected(verdict: Optional[Mapping]) -> bool:
    """True when ``verdict`` ran zero tests (``tests_run`` the integer 0) for a collection-class cause, or any
    zero-run with a pytest argv and an import-error line recorded."""
    if not isinstance(verdict, Mapping):
        return False
    ran = verdict.get("tests_run")
    if not isinstance(ran, int) or isinstance(ran, bool) or ran != 0:
        return False
    return verdict.get(ZERO_RUN_CAUSE_KEY) in ZERO_COLLECTED_CAUSES or bool(verdict.get("import_error_text"))


def zero_collected_cause(verdict: Mapping) -> str:
    """The typed cause line: argv, interpreter, cwd and, when the output carried one, the import error
    (``No module named X``)."""
    argv = verdict.get("pytest_argv") or verdict.get("argv")
    argv_text = " | ".join(" ".join(map(str, a)) if isinstance(a, (list, tuple)) else str(a) for a in argv)         if isinstance(argv, (list, tuple)) and argv else "unrecorded"
    err = verdict.get("import_error_text")
    return (
        f"zero-collected: reverify collected 0 tests ({verdict.get(ZERO_RUN_CAUSE_KEY) or 'unrecorded cause'}); "
        f"argv: {argv_text}; interpreter: {verdict.get('interpreter') or 'unrecorded'}; "
        f"cwd: {verdict.get('cwd') or 'unrecorded'}" + (f"; import error: {err}" if err else "")
        + (f"; {verdict['missing_plugin_detail']}" if verdict.get("missing_plugin_detail") else "")
        + (f"; {verdict['interpreter_mismatch_detail']}" if verdict.get("interpreter_mismatch_detail") else "")
        + (f"; {verdict['engine_root_detail']}" if verdict.get("engine_root_detail") else "")
    )


def zero_fail_finding(detail: str, forced_cause: str = "") -> Finding:
    """The ``test-verdict-names-no-failure`` finding; the remedy is ``retest_step``, so this is the halt of ``remedy_or_halt``.
    ``forced_cause`` lands in the finding's ``forced_exit_cause`` field."""
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import remedy_or_halt

    return remedy_or_halt(
        ZERO_FAIL_UNATTRIBUTED, _in_leg_attempt,
        lambda _f: Finding("", ZERO_FAIL_UNATTRIBUTED, detail, forced_cause),
    )


def timed_out_finding(detail: str) -> Finding:
    """The ``test-leg-timed-out`` finding; the remedy is ``retest_step``, so this is the halt of ``remedy_or_halt``."""
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import remedy_or_halt

    return remedy_or_halt(
        LEG_TIMED_OUT, _in_leg_attempt,
        lambda _f: Finding("", LEG_TIMED_OUT, detail),
    )


def _timeout_detail(block: Mapping, remedy: str) -> str:
    cause = str(block.get("cause") or "unrecorded")
    done = block.get("tests_completed")
    done_text = str(done) if isinstance(done, int) and not isinstance(done, bool) else "an unrecorded number of"
    budget = block.get("budget_s")
    budget_text = f" before {budget:g}s" if isinstance(budget, (int, float)) and not isinstance(budget, bool) else ""
    node = str(block.get("node_in_progress") or "").strip() or "unrecorded"
    return f"{cause}: {done_text} tests completed{budget_text}; in progress: {node}; re-run: {remedy}"


def targeted_test_verdict(params: Mapping) -> Optional[Mapping]:
    """The test verdict a commit's params carry: ``params["targeted_tests"]``, else
    ``params["inline_review"]["tests"]`` or ``params["run_outcome"]["inline_review"]["tests"]``
    mapped to ``{status, tests_failed: failed, tests_run: run, baseline: None}``; None when none is carried."""
    direct = params.get(TARGETED_TESTS_PARAM)
    if isinstance(direct, Mapping) and isinstance(direct.get("status"), str):
        return direct
    run_outcome = params.get("run_outcome")
    for holder in (params, run_outcome if isinstance(run_outcome, Mapping) else {}):
        review = holder.get("inline_review")
        tests = review.get("tests") if isinstance(review, Mapping) else None
        if isinstance(tests, Mapping) and isinstance(tests.get("status"), str):
            return {
                "status": tests["status"], "tests_failed": tests.get("failed"),
                "tests_run": tests.get("run"), "baseline": None,
                **{k: tests[k] for k in ("status_before", "measured_at") if k in tests},
            }
    return None


def _node_file(node_id: str) -> str:
    head = re.split(r"::| > ", str(node_id), maxsplit=1)[0].strip().replace("\\", "/")
    return head[2:] if head.startswith("./") else head


def recorded_targeted_set(params: Mapping, verdict: object) -> list[str]:
    """Test paths the run recorded as its targeted set: ``tests`` or ``test_paths`` on the verdict,
    else ``params["targeted_test_paths"]``. Empty when none is recorded."""
    holders = [verdict if isinstance(verdict, Mapping) else {}, params]
    keys = (("tests", "test_paths"), ("targeted_test_paths",))
    for holder, names in zip(holders, keys):
        for name in names:
            raw = holder.get(name)
            if isinstance(raw, list):
                found = [_node_file(str(n)) for n in raw if isinstance(n, str)]
                if any(found):
                    return found
    return []


def baseline_caused_files(verdict: object) -> list[str]:
    """Test files of the verdict's ``baseline.caused`` node ids."""
    baseline = verdict.get("baseline") if isinstance(verdict, Mapping) else None
    if not isinstance(baseline, Mapping):
        return []
    return [_node_file(str(node)) for node in baseline.get("caused") or []]


def targeted_set(params: Mapping, verdict: object, explicit: Sequence[str] = ()) -> list[str]:
    """The run's targeted test paths, deduplicated: ``explicit``, else the baseline's caused files,
    else the recorded set. The one definition the retest launcher and the landing gate share."""
    tests = [*explicit, *baseline_caused_files(verdict)]
    if not any(tests):
        tests = recorded_targeted_set(params, verdict)
    return list(dict.fromkeys(t for t in tests if t))


_FILE_LIKE = re.compile(r"^[\w@./+-]+\.\w+$")
_GATE_BLOCKER = re.compile(r"gate-blocker:\s*outside-footprint:\s*(\S.*)$")


def named_failures(task_output_path: object) -> list[str]:
    """Failing test ids a task-output digest names: ``gate-blocker: outside-footprint: <id>`` in
    ``result.deviations[]`` and ``tests.per_row.failed[]`` anchors. Empty for an unreadable file
    or a digest naming none; ids whose file part is not a path are dropped."""
    if not isinstance(task_output_path, str) or not task_output_path.strip():
        return []
    try:
        data = json.loads(Path(task_output_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(data, dict) and "deviations" not in data and isinstance(data.get("result"), dict):
        data = data["result"]
    if not isinstance(data, dict):
        return []
    tests = data.get("tests")
    per_row = tests.get("per_row") if isinstance(tests, Mapping) else None
    failed = per_row.get("failed") if isinstance(per_row, Mapping) else None
    entries = [*(data.get("deviations") or []), *(failed if isinstance(failed, list) else [])]
    out: list[str] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        for field in ("anchor", "reason"):
            found = _GATE_BLOCKER.search(str(entry.get(field) or ""))
            if found and _FILE_LIKE.match(_node_file(found.group(1))):
                out.append(found.group(1).strip())
    return list(dict.fromkeys(out))


def retest_remedy(params: Optional[Mapping], files: Sequence[str] = ()) -> str:
    """The retest command for a refusal detail, runnable as printed on any OS: the settings-home
    ``emit-dispatch-workflow --retest-targeted`` launcher (no PYTHONPATH), with the exact
    ``--from-task-output`` line when ``params.task_output_path`` names the run's task-output file,
    and one ``--tests`` per file in ``files``."""
    raw = params.get("task_output_path") if isinstance(params, Mapping) else None
    if isinstance(raw, str) and raw.strip():
        path = raw.strip().replace("\\", "/")
        line = f'{RETEST_LAUNCHER} --from-task-output {json.dumps(path) if " " in path else path}'
    else:
        line = f"{RETEST_LAUNCHER} --from-task-output with the run's task-output file"
    return line + "".join(f" --tests {f}" for f in files)


_INVARIANT_NODE = re.compile(r"repo-wide invariant (\S+)")


def remedy_nodes(findings: Sequence[Finding], params: Optional[Mapping] = None) -> list[str]:
    """The failing test nodes the in-run retest runs, only those: the nodes the ``TEST_EVIDENCE_REASONS``
    findings name (a repo-wide invariant node, a ``file::test`` id in the detail), else the finding's
    test file, plus the task-output digest's ``named_failures``. Never a tier."""
    out: list[str] = []
    for f in findings:
        if f.reason not in TEST_EVIDENCE_REASONS:
            continue
        if f.reason == RETEST_ABANDONED:
            head = f.detail.split("; re-run:")[0]
            out += [t.strip() for t in head.split(";")[1:] if _FILE_LIKE.match(_node_file(t.strip()))]
            continue
        inv = _INVARIANT_NODE.search(f.detail)
        if inv:
            out.append(inv.group(1).rstrip(";,"))
            continue
        parts = [t.strip().removeprefix("failing: ") for t in f.detail.split(";") if "::" in t]
        ids = [i for i in parts if _FILE_LIKE.match(_node_file(i))]
        out += ids or ([f.path] if f.path else [])
    if isinstance(params, Mapping) and not out:
        out += named_failures(params.get("task_output_path"))
    return list(dict.fromkeys(out))


def retests_done(params: Optional[Mapping]) -> int:
    """In-run retests already launched for this landing (``params.retest_attempts``), 0 when absent or malformed."""
    raw = params.get(RETEST_ATTEMPTS_PARAM) if isinstance(params, Mapping) else None
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0


def retests_spent(params: Optional[Mapping]) -> bool:
    """True once an in-run retest ran: a still-owed invariant then failed its retest."""
    return retests_done(params) >= 1


def retest_signature(nodes: Sequence[str]) -> str:
    """The witness of one retest launch: the sorted node set it ran."""
    return "\n".join(sorted({str(n) for n in nodes}))


def _is_await(finding: Finding) -> bool:
    """True for the gate's running-retest answer (``landing_integrity.RetestAwait``), never a remedy attempt."""
    from coordinator_core.ops.dispatch_emit.landing_integrity import RetestAwait

    return isinstance(finding, RetestAwait)


def finding_reason(finding: Finding) -> str:
    """The reason a finding is reported under: ``RETEST_PENDING`` for the running-retest answer (which
    carries ``TARGETED_TESTS_FAILED`` for its consumers), else the finding's own reason."""
    return RETEST_PENDING if _is_await(finding) else finding.reason


def derived_nodes(params: Optional[Mapping]) -> tuple[list[str], list[str]]:
    """``(nodes, searched_writes)`` for a red that names no node: the run's declared targeted set
    (``targeted_set``) unioned with the test files reaching its writes (``params.paths``, under
    ``params.repo_root``; ``landing_reach.seeds_for_landing``, an index read, no spawn). Only the run's
    own writes are searched, never the corpus."""
    if not isinstance(params, Mapping):
        return [], []
    declared = targeted_set(params, targeted_test_verdict(params))
    raw = params.get("paths")
    writes = [str(p).replace("\\", "/") for p in raw if isinstance(p, str) and p] if isinstance(raw, (list, tuple)) else []
    root = params.get("repo_root")
    seeds: list[str] = []
    if writes and isinstance(root, str) and root:
        from coordinator_core.ops.dispatch_emit.landing_reach import seeds_for_landing

        seeds = seeds_for_landing(root, writes)
    return list(dict.fromkeys([*declared, *seeds])), writes


def no_targeted_tests_halt(params: Optional[Mapping], searched: Sequence[str], done: int) -> dict:
    """The remedy step of a red with no node to retest and no derivable target: kind ``no_targeted_tests``,
    ``exhausted`` from attempt one (the run halts, it does not launch a retest of nothing) and no retry
    attempt consumed. ``searched_writes`` names the writes the derivation looked through."""
    from coordinator_core.ops.dispatch_emit.landing_refusal_kinds import NO_TARGETED_TESTS

    return {
        "kind": NO_TARGETED_TESTS, "remedy": "halt-no-targeted-tests", "nodes": [],
        "command": retest_remedy(params, []), "searched_writes": list(searched),
        "attempt": max(done, 1), "witness": "",
        "exhausted": True,
        "detail": (
            "the run names no failing test node, no declared targeted set, and no test reaching its writes ("
            + (", ".join(searched) if searched else "no writes recorded") + "); declare the targeted tests and re-run"
        ),
    }


def retest_step(findings: Sequence[Finding], params: Optional[Mapping]) -> Optional[dict]:
    """The mechanical remedy step for a test-evidence refusal (``TEST_EVIDENCE_REASONS``: failed targeted
    tests, red or indeterminate re-verify, a verdict naming no failure), or None when no such
    finding exists. ``{kind, remedy, nodes, command, attempt, witness, exhausted}``, ``kind`` the
    first such finding's reason: the run
    launches the detached retest (``command``) on ``nodes``, polls it, and re-invokes the landing
    with ``retest_attempts`` raised by one and ``retest_witness`` set to ``witness``; ``exhausted`` once a
    retest ran and ``nodes`` equal the set ``params.retest_witness`` records (a retest that would repeat
    the last one measured no clearance), when the refusal is the EM's. The landing spawns the detached retest
    launcher for unrun owed nodes and never pytest in-process."""
    evidence = [f for f in findings if f.reason in TEST_EVIDENCE_REASONS]
    first = next((f for f in evidence if not _is_await(f)), None)
    if first is None:
        return None
    done = retests_done(params)
    nodes = remedy_nodes(findings, params)
    if not nodes and first.reason in (TARGETED_TESTS_FAILED, ZERO_FAIL_UNATTRIBUTED):
        nodes, searched = derived_nodes(params)
        if not nodes:
            return no_targeted_tests_halt(params, searched, done)
    witness = retest_signature(nodes)
    prior = params.get(RETEST_WITNESS_PARAM) if isinstance(params, Mapping) else None
    return {
        "kind": first.reason, "remedy": "landing-runs-targeted-retest",
        "nodes": nodes, "command": retest_remedy(params, list(dict.fromkeys(_node_file(n) for n in nodes))),
        "attempt": done + 1, "witness": witness,
        "exhausted": done >= 1 and isinstance(prior, str) and prior == witness,
    }


#: Reason of the finding for a ``running`` retest record past its deadline; ``landing_retest`` re-exports it.
RETEST_ABANDONED = "retest-abandoned"

TEST_EVIDENCE_REASONS = (
    TARGETED_TESTS_FAILED, REVIEW_REVERIFY_FAILED, REVIEW_REVERIFY_INDETERMINATE, ZERO_FAIL_UNATTRIBUTED,
    LEG_TIMED_OUT, INVARIANT_UNMEASURED, RETEST_ABANDONED,
)


def split_test_advisory(findings: Sequence[Finding]) -> tuple[list[Finding], list[Finding]]:
    """``(refusing, advisory)``: a test-evidence finding leaves the refusal list and is recorded as an
    advisory, unless ``landing_refusal_kinds.is_refusal`` names its reason. A run's own work and a
    peer's dirt are never test evidence against the run."""
    from coordinator_core.ops.dispatch_emit.landing_refusal_kinds import is_refusal

    kept = [f for f in findings if f.reason not in TEST_EVIDENCE_REASONS or is_refusal(f.reason)]
    return kept, [f for f in findings if f not in kept]


def advisory_entries(advisory: Sequence[Finding]) -> list[dict]:
    """The reply shape of advisory test findings, each detail carrying the retest remedy it already names."""
    return [{"path": f.path, "reason": finding_reason(f), "detail": f.detail} for f in advisory]


def _finding_node_ids(finding: Finding) -> list[str]:
    """The ``file::test`` ids a finding's detail names (before any ``re-run:`` remedy); [] when it names none."""
    head = finding.detail.split("; re-run:")[0]
    parts = [t.strip().removeprefix("failing: ") for t in head.split(";") if "::" in t]
    return [i for i in parts if _FILE_LIKE.match(_node_file(i))]


def caused_only(findings: Sequence[Finding], base_red: Collection[str]) -> tuple[list[Finding], list[Finding]]:
    """``(refusing, reported)``: a ``TARGETED_TESTS_FAILED`` finding whose named node ids all sit in
    ``base_red`` (red at the run base, so not caused by the run's hunks) moves to ``reported`` (render with
    ``advisory_entries``). A finding naming no node id, any id outside ``base_red``, or of another reason stays
    refusing. Ids compare posix-normalised. Pure."""
    red = {norm_node_id(n) for n in base_red if n}
    refusing: list[Finding] = []
    reported: list[Finding] = []
    for f in findings:
        ids = _finding_node_ids(f) if f.reason == TARGETED_TESTS_FAILED else []
        (reported if ids and all(norm_node_id(i) in red for i in ids) else refusing).append(f)
    return refusing, reported


def _indeterminate_finding(error: object, remedy: str) -> Finding:
    cause = error if isinstance(error, str) and error.strip() else "no error recorded"
    return reverify_indeterminate_finding(
        f"re-verify did not run ({cause}); engine defect, not a test result; re-run: {remedy}",
    )


def _node_note(nodes: Sequence[str]) -> str:
    """``"; failing: a; b"`` (first three) for the nodes a refusal names, else the literal
    ``NO_NODE_RECORDED``: an unattributed refusal always says which tests, or that none were recorded."""
    named = [str(n) for n in dict.fromkeys(nodes) if n]
    return f"; failing: {'; '.join(named[:3])}" if named else f"; {NO_NODE_RECORDED}"


_FORCED_EXIT_LINE = re.compile(r"\[forced-exit\] rc=\d+: ([^\n|]*)")


def _ran_tests(tests_run: object) -> bool:
    return isinstance(tests_run, int) and not isinstance(tests_run, bool) and tests_run > 0


def forced_exit_cause(verdict: Mapping) -> str:
    """The forced-exit cause a verdict's text names (``[forced-exit] rc=N: <cause>``, as the session guard
    prints it), else the clean-overlay synthetic-verdict marker, else ``"unrecorded"``."""
    for key in ("summary", "reason", "detail", "error"):
        text = str(verdict.get(key) or "")
        found = _FORCED_EXIT_LINE.search(text)
        if found:
            return found.group(1).strip()
        if text.startswith("clean-overlay verdict"):
            return text.split(" | ")[0].strip()
    return "unrecorded"


def is_forced_rc_floor(verdict: Mapping, nodes: Sequence[str] = ()) -> bool:
    """True when a no-baseline ``fail`` verdict's only failure is the synthetic floor of a forced rc: tests ran,
    the count is None, 0 or 1, and no failing node id is carried or passed in ``nodes``."""
    if verdict.get("baseline") or verdict.get("status") != "fail" or not _ran_tests(verdict.get("tests_run")):
        return False
    carried = verdict.get("failed_tests")
    if any(str(n).strip() for n in [*nodes, *(carried if isinstance(carried, list) else [])]):
        return False
    count = verdict.get("tests_failed")
    return count is None or (isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= 1)


def forced_exit_cause_read(verdict: Mapping) -> str:
    """``forced_exit_cause`` text, or, when the verdict names none, ``unrecorded`` plus the keys read."""
    cause = forced_exit_cause(verdict)
    if cause != "unrecorded":
        return cause
    return "unrecorded (no [forced-exit] line in the verdict's summary, reason, detail or error)"


def failed_targeted_tests(
    verdict: Optional[Mapping], remedy: Optional[str] = None, measured: bool = True,
    nodes: Sequence[str] = (), cleared: Collection[str] = (),
) -> tuple[list[Finding], str]:
    """``(findings, check)`` for a carried test verdict; ``check`` is ``"no-verdict"``, ``"pass"``,
    ``"not-run"``, ``"pre-existing-only"``, ``"unknown-only"`` or ``"failed"``.

    A fail/error verdict whose ``tests_run`` is the integer 0 executed nothing: ``([], NOT_RUN_CHECK)``,
    checked before the baseline, never a TARGETED_TESTS_FAILED finding.

    A fail/error verdict whose ``status_before`` is ``"indeterminate"`` (the re-verify never ran) is
    one Finding(REVIEW_REVERIFY_INDETERMINATE) with check ``"failed"``, checked ahead of the above
    and never ``"pre-existing-only"``.

    A fail/error verdict with ``baseline.caused`` yields one Finding(TARGETED_TESTS_FAILED) per
    distinct caused test file (repo-relative POSIX), the detail naming up to three node ids. A
    fail/error verdict whose baseline has nothing caused is ``"pre-existing-only"`` only when every
    failing id (``pre_existing``, ``foreign``, ``unverified``) is in ``evidenced_clear_ids``; otherwise
    the unevidenced ids are unknown, not caused: ``([], "unknown-only")`` on a ``measured`` verdict, and
    a baseline naming no failing id at all is one unattributed finding. ``cleared`` (``base_red_cleared``)
    ids count as evidenced, but only on a ``measured`` verdict and never against ``baseline.caused``.
    A ``fail`` verdict with ``tests_failed`` the integer 0 and no baseline names no failure and no
    evidence: one Finding(ZERO_FAIL_UNATTRIBUTED) with check ``ZERO_FAIL_CHECK``, never TARGETED_TESTS_FAILED.
    Trap: any other fail/error verdict with no baseline yields one Finding with ``path=""`` (unattributed,
    fail-closed), so a pre-existing failure with no baseline export refuses by design; the remedy
    is ``remedy`` (default ``retest_remedy(None)``), or a ``failed_tests`` node-id list that
    ``landing_test_gate`` attributes against the run base.
    Every ``path=""`` finding's detail names ``nodes`` plus the verdict's ``failed_tests``, else
    ``NO_NODE_RECORDED``.
    ``measured`` is False for a verdict the caller carried in params: its ``baseline.evidence`` is
    self-written, not read from a retest record the engine wrote, so no id clears on it. On such a verdict
    an unevidenced id is a finding only when ``baseline.head_red`` measured it green (evidence of cause); with no ``head_red``
    measurement it returns ``([], UNRUN_OWED)`` (the caller runs it), and an id in ``head_red`` is base red."""
    if not isinstance(verdict, Mapping):
        return [], "no-verdict"
    timeout = verdict.get(TIMEOUT_KEY)
    if isinstance(timeout, Mapping):
        return [timed_out_finding(_timeout_detail(timeout, remedy or retest_remedy(None)))], "failed"
    carried = verdict.get("failed_tests")
    note = _node_note([*nodes, *(carried if isinstance(carried, list) else [])])
    status = verdict.get("status")
    if status in ("pass", "pass-with-skips"):
        return [], "pass"
    if status not in ("fail", "error"):
        return [], "no-verdict"
    if verdict.get("status_before") == REVERIFY_INDETERMINATE:
        return [_indeterminate_finding(verdict.get("reverify_error"), remedy or retest_remedy(None))], "failed"
    tests_run = verdict.get("tests_run")
    if is_zero_collected(verdict):
        return [tests_failed_finding("", f"{zero_collected_cause(verdict)}{note}; re-run: {remedy or retest_remedy(None)}")], "failed"
    if isinstance(tests_run, int) and not isinstance(tests_run, bool) and tests_run == 0:
        return [], NOT_RUN_CHECK
    baseline = verdict.get("baseline")
    if not isinstance(baseline, Mapping):
        count = verdict.get("tests_failed")
        if status == "fail" and isinstance(count, int) and not isinstance(count, bool) and count == 0:
            return [zero_fail_finding(
                f"the verdict reads fail with 0 failing tests and no failing node id to attribute "
                f"(no baseline evidence){note}; re-run: {remedy or retest_remedy(None)}",
            )], ZERO_FAIL_CHECK
        if status == "fail" and not note.startswith("; failing:") and _ran_tests(tests_run) and (
            count is None or (isinstance(count, int) and not isinstance(count, bool) and count <= 1)
        ):
            return [zero_fail_finding(
                f"forced exit with zero failing tests: {tests_run} tests ran, the failure count "
                f"({count}) is the synthetic floor of a forced rc, and no failing node id was recorded "
                f"(cause: {forced_exit_cause_read(verdict)}){note}; re-run: {remedy or retest_remedy(None)}",
                forced_exit_cause_read(verdict),
            )], ZERO_FAIL_CHECK
        shown = f"{count} " if isinstance(count, int) else ""
        if status == "error" and count == 0:
            cause = next((str(verdict[k]) for k in ("reason", "summary", "error") if verdict.get(k)), None)
            ran = verdict.get("tests_run")
            return [tests_failed_finding("",
                f"the test run errored with 0 failing tests"
                f"{f' of {ran} run' if isinstance(ran, int) and not isinstance(ran, bool) else ''} and named no "
                f"erroring node (collection or runner error); "
                f"{f'recorded cause: {cause}' if cause else ''}{note}; re-run: {remedy or retest_remedy(None)}",
            )], "failed"
        return [tests_failed_finding("",
            f"{shown}tests {status}, no baseline to attribute them{note}; re-run: {remedy or retest_remedy(None)}",
        )], "failed"
    caused = [str(n) for n in (baseline.get("caused") or [])]
    if not caused:
        failing = _baseline_failing(baseline)
        unevidenced = unevidenced_ids(baseline, cleared, measured)
        if failing and not unevidenced:
            return [], "pre-existing-only"
        if not failing:
            return [tests_failed_finding("",
                f"tests {status} with no failing node id and no baseline evidence of a red pre-change{note}; "
                f"re-run: {remedy or retest_remedy(None)}",
            )], "failed"
        if measured:
            return [], UNKNOWN_ONLY
        head_red = _measured_ids({"baseline": baseline}, HEAD_RED_KEY)
        if head_red is None:
            return [], UNRUN_OWED
        unevidenced = [n for n in unevidenced if n not in head_red]
        if not unevidenced:
            return [], "pre-existing-only"
        return [
            tests_failed_finding(path,
                    "; ".join(nodes[:3])
                    + "; measured green at HEAD, red with the run's change")
            for path, nodes in _group_by_file(unevidenced).items()
        ], "failed"
    by_file: dict[str, list[str]] = {}
    for node in caused:
        by_file.setdefault(_node_file(node), []).append(node)
    return [
        tests_failed_finding(path, "; ".join(nodes[:3]))
        for path, nodes in by_file.items()
    ], "failed"


def _group_by_file(nodes: Sequence[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for node in nodes:
        out.setdefault(_node_file(node), []).append(node)
    return out


def _module_files(module: str) -> list[str]:
    base = module.replace(".", "/")
    return [f"{base}.py", f"{base}/__init__.py"]


def _repo_test_path(worktree_root: Path, test_file: str, landed: set[str]) -> Optional[str]:
    """Repo-relative path of a re-verify node's test file. A node id is relative to the directory the
    suite ran in, which may be a subdirectory of the repo: when ``test_file`` is not at the root, it is
    sought under each ancestor directory of a landed path (the root match wins; otherwise the first
    landed path in sorted order)."""
    root = Path(worktree_root)
    if (root / test_file).is_file():
        return test_file
    for path in sorted(landed):
        parts = path.split("/")[:-1]
        for depth in range(len(parts), 0, -1):
            candidate = "/".join(parts[:depth] + [test_file])
            if (root / candidate).is_file():
                return candidate
    return None


def _imports_landed(worktree_root: Path, repo_file: str, landed: set[str]) -> bool:
    """True when the repo-relative ``repo_file`` imports a module whose file is in ``landed``; False
    when unreadable. A module resolves from the repo root and from every ancestor directory of the
    test file, since a suite puts its own directory tree on ``sys.path`` rather than the repo root."""
    from coordinator_core.pyimports import collect_imports, module_name_for_file, resolve_relative_module

    try:
        tree = ast.parse((Path(worktree_root) / repo_file).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
        return False
    ancestors = ["/".join(repo_file.split("/")[:i]) for i in range(len(repo_file.split("/")) - 1, 0, -1)]
    records, _ = collect_imports(tree)
    is_pkg = repo_file.rsplit("/", 1)[-1] == "__init__.py"
    for rec in records:
        if rec.level == 0:
            base = rec.module or None
        else:
            base = resolve_relative_module(rec.module, rec.level, module_name_for_file(repo_file), is_pkg)
        if not base:
            continue
        wanted = _module_files(base)
        for name in rec.names:
            if name != "*":
                wanted.extend(_module_files(f"{base}.{name}"))
        if rec.level == 0:
            wanted += [f"{a}/{w}" for a in ancestors for w in wanted[:]]
        if any(p in landed for p in wanted):
            return True
    return False


def reverify_record(params: Mapping) -> Optional[Mapping]:
    """The run's ``inline_review`` re-verify record, or None when absent or not a mapping."""
    review = params.get("inline_review") if isinstance(params, Mapping) else None
    record = review.get(REVERIFY_KEY) if isinstance(review, Mapping) else None
    return record if isinstance(record, Mapping) else None


FAILING_AT_BASE = "failing_at_base"
BASE_RED_KEYS = ("pre_existing", "foreign", FAILING_AT_BASE)


def _record_base_red(record: Optional[Mapping]) -> set[str]:
    """Node ids a record names red at the run base (``BASE_RED_KEYS``)."""
    if not isinstance(record, Mapping):
        return set()
    return {str(n) for key in BASE_RED_KEYS for n in (record.get(key) or []) if n}


def sidecar_base_red(worktree_root: Path, params: Mapping) -> set[str]:
    """Node ids the run's recorded ``review.reverify`` sidecar (``reverify.json``, reached through
    ``params.inline_review.reverify.record``) names red at the run base (``BASE_RED_KEYS``). Empty when
    no record is named, it resolves outside ``worktree_root``, or it is unreadable. One file read."""
    block = reverify_record(params)
    rel = block.get("record") if isinstance(block, Mapping) else None
    if not isinstance(rel, str) or not rel.strip():
        return set()
    try:
        root = Path(worktree_root).resolve()
        path = (root / rel).resolve()
        path.relative_to(root)
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return _record_base_red(data)


def base_red_ids(params: Mapping) -> set[str]:
    """Node ids the run's own records name red at the run base: the re-verify record's
    ``BASE_RED_KEYS`` and a ``failing_at_base`` list on ``params`` (top level or ``params.params``).
    The one attribution the re-verify and the recorded-fail paths share."""
    nested = params.get("params") if isinstance(params, Mapping) else None
    out = _record_base_red(reverify_record(params))
    for holder in (params, nested):
        raw = holder.get(FAILING_AT_BASE) if isinstance(holder, Mapping) else None
        out |= {str(n) for n in raw if n} if isinstance(raw, (list, tuple)) else set()
    return out


def leg_base_red(record: Optional[Mapping]) -> set[str]:
    """Posix-normalised node ids a ``test-leg.json`` record measured red at the run base: its ``pre_existing`` ids
    that are still in ``failing``, minus any in ``unverified_at_base``, ``passed_at_base`` or ``run_caused``.
    Empty for no record, a record that is not a ``fail`` or an unreadable list. Pure."""
    if not isinstance(record, Mapping) or record.get("status_after", record.get("status")) != "fail":
        return set()

    def ids(key: str) -> Optional[set[str]]:
        raw = record.get(key)
        if raw in (None, ""):
            return set()
        if not isinstance(raw, (list, tuple)):
            return None
        return {norm_node_id(n.get("id", n.get("nodeid")) if isinstance(n, Mapping) else n) for n in raw if n}

    red, failing = ids("pre_existing"), ids("failing")
    if not red or not failing:
        return set()
    out = red & failing
    for key in ("unverified_at_base", "passed_at_base", "run_caused"):
        other = ids(key)
        if other is None:
            return set()
        out -= other
    return out


_HEAD_READ = re.compile(r"""['"]HEAD(?:[~^:@][^'"]*)?['"]|\bHEAD[~^:@]""")


def base_red_cleared(worktree_root: Path, params: Mapping, verdict: Optional[Mapping]) -> set[str]:
    """The ``base_red_ids`` the run does not own: a node whose file the retest ran (``verdict["tests"]``)
    or whose test source names ``HEAD`` as a quoted git ref in code (it compares committed state, so it can only go green after
    the commit). A base-red node neither targeted nor reading HEAD is not cleared here. The ids of the worktree's
    ``.baseline-reds.json`` join ``base_red_ids``, read from disk and never from ``params``, and face the same filter."""
    from coordinator_core.ops.dispatch_emit import baseline_reds

    red = set(base_red_ids(params)) | {
        norm_node_id(n) for n in baseline_reds.load_manifest(worktree_root)["test_ids"] if n
    }
    if not red:
        return set()
    ran = {str(t).split("::")[0] for t in ((verdict or {}).get("tests") or [])}
    out: set[str] = set()
    for node in red:
        test_file = _node_file(node)
        if test_file and (test_file in ran or any(r.endswith("/" + test_file) or test_file.endswith("/" + r) for r in ran)):
            out.add(node)
            continue
        repo_file = _repo_test_path(worktree_root, test_file, set()) if test_file else None
        if repo_file:
            try:
                src = (Path(worktree_root) / repo_file).read_text(encoding="utf-8")
                code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
                if _HEAD_READ.search(code):
                    out.add(node)
            except (OSError, UnicodeDecodeError):
                pass
    return out


def _baseline_failing(baseline: Mapping) -> list[str]:
    """Every failing id a baseline names outside ``caused`` (``pre_existing``, ``foreign``, ``unverified``,
    ``unmeasured``)."""
    return [
        str(i.get("id") if isinstance(i, Mapping) else i)
        for key in ("pre_existing", "foreign", "unverified", "unmeasured") for i in (baseline.get(key) or [])
    ]


UNDECLARED_DIRT = "undeclared-dirt"
PEER_HELD_PATH = "peer-held-path"
_UNCAUSED_REASONS = frozenset({UNDECLARED_DIRT, PEER_HELD_PATH})


def _dirt_ids(baseline: Mapping) -> set[str]:
    """``foreign`` ids the retest child recorded as not the run's: red only on the live tree (``foreign_reason``
    ``undeclared-dirt``), or red on a path outside the run's writes that a live peer run holds (``peer-held-path``)."""
    reasons = baseline.get("foreign_reason")
    if not isinstance(reasons, Mapping):
        return set()
    foreign = {str(i.get("id") if isinstance(i, Mapping) else i) for i in (baseline.get("foreign") or [])}
    return {str(n) for n, why in reasons.items() if why in _UNCAUSED_REASONS and str(n) in foreign}


def unevidenced_ids(baseline: Mapping, cleared: Collection[str] = (), measured: bool = True) -> list[str]:
    """The failing ids of a ``baseline`` with no baseline evidence and not in ``cleared``: the ids
    ``failed_targeted_tests`` reports unknown (base check owed). ``baseline.evidence`` ids and
    ``undeclared-dirt`` foreign ids are evidenced only when ``measured`` (an engine retest record wrote
    them); an unmeasured baseline evidences nothing."""
    from coordinator_core.completion_receipts.verdict import evidenced_clear_ids

    if not measured:
        return list(dict.fromkeys(_baseline_failing(baseline)))
    evidenced = evidenced_clear_ids(baseline, measured=True) | _dirt_ids(baseline) | {str(n) for n in cleared}
    return [n for n in dict.fromkeys(_baseline_failing(baseline)) if n not in evidenced]


#: Keys inside a retest record's ``baseline`` mapping (beside ``base_sha``): the caused ids measured red
#: at a pure-HEAD export, and the owed ids measured green at HEAD plus the run's landing paths. The
#: detached retest child writes them; the landing only reads them.
HEAD_RED_KEY = "head_red"
OWED_CLEARED_KEY = "owed_cleared"
HEAD_SHA_KEY = "head_sha"
#: Re-verify failing ids measured red at HEAD plus the run's landing paths (``owed_cleared`` holds only greens).
REVERIFY_EXPORT_RED_KEY = "reverify_export_red"


def _measured_ids(fresh: Optional[Mapping], key: str) -> Optional[set[str]]:
    """The id set ``fresh.baseline[key]`` records, or None when ``fresh`` carries no such list (unmeasured)."""
    baseline = fresh.get("baseline") if isinstance(fresh, Mapping) else None
    raw = baseline.get(key) if isinstance(baseline, Mapping) else None
    return {str(n) for n in raw if n} if isinstance(raw, (list, tuple, set, frozenset)) else None


def named_foreign(baseline: Mapping, ids: Sequence[str]) -> set[str]:
    """The ``ids`` a measured retest record's ``baseline.foreign`` names (its own attribution: not the run's
    red), with or without evidence. ``unverified`` and ``pre_existing`` ids never count here. Pure."""
    foreign = {str(i.get("id") if isinstance(i, Mapping) else i) for i in (baseline.get("foreign") or [])}
    return {str(n) for n in ids} & foreign


def owed_check_cleared(fresh: Optional[Mapping], ids: Sequence[str]) -> set[str]:
    """The owed base check, read from the fresh retest record: ``ids`` in ``fresh.baseline.owed_cleared``
    (measured green at HEAD plus only the run's landing paths, so their live-tree red came from a file the
    run never wrote). Empty for no record, no key or no ``ids``: an unmeasured id stays unevidenced. Pure read."""
    cleared = _measured_ids(fresh, OWED_CLEARED_KEY)
    wanted = {str(n) for n in ids if n}
    return wanted & cleared if cleared else set()


def base_check_red(fresh: Optional[Mapping], ids: Sequence[str]) -> tuple[set[str], str]:
    """The base check on caused ids, read from the fresh retest record: ``(red_at_base, note)``.
    ``red_at_base`` the ``ids`` in ``fresh.baseline.head_red`` (red at a pure-HEAD export, not the run's
    doing, attributed pre_existing); ``note`` the one-line receipt naming ``baseline.head_sha``. With no
    ``head_red`` measurement no id is red at base (stays caused) and the note names the owed retest.
    Pure read: no export, no pytest."""
    wanted = list(dict.fromkeys(str(n) for n in ids if n))
    if not wanted:
        return set(), ""
    measured = _measured_ids(fresh, HEAD_RED_KEY)
    if measured is None:
        return set(), "base check not run at HEAD (no head_red measurement in the retest record; retest owed)"
    baseline = fresh["baseline"]
    head = str(baseline.get(HEAD_SHA_KEY) or fresh.get(HEAD_SHA_KEY) or "unknown")
    red = set(wanted) & measured
    return red, (
        f"base check: ran {len(wanted)} caused id(s) at HEAD {head[:10]}: "
        f"{len(red)} red there (pre_existing), {len(wanted) - len(red)} green (caused)"
    )


def norm_node_id(n: object) -> str:
    """A test node id with posix separators and no leading ``./``."""
    s = str(n).replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


def reverify_live_failing(record: Optional[Mapping]) -> list[str]:
    """The record's ``failing`` node ids, posix-normalised and deduplicated, minus the ids it names red
    at the run base (``BASE_RED_KEYS``). Empty for no record. Pure read; the one derivation of the live
    failing set."""
    if not isinstance(record, Mapping):
        return []
    base_red = {norm_node_id(n) for n in _record_base_red(record)}
    failing = (norm_node_id(n) for n in (record.get("failing") or []) if n)
    return [n for n in dict.fromkeys(failing) if n not in base_red]


def reverify_export_split(fresh: Optional[Mapping], ids: Sequence[str]) -> tuple[set[str], set[str], set[str]]:
    """Split re-verify failing ``ids`` into ``(owned, foreign, unmeasured)`` from the fresh isolated-export
    retest record. Foreign: in ``baseline.head_red`` (red at HEAD) or ``baseline.owed_cleared`` (green at
    HEAD plus the run's blobs, so live-tree only). Owned: in ``baseline.reverify_export_red`` and not
    ``head_red``. Anything else, including every id of a record with no ``reverify_export_red`` key, is
    unmeasured. Ids compare posix-normalised; each result holds the caller's ``ids`` spelling. Pure read."""
    norm = norm_node_id

    def keyed(key: str) -> set[str]:
        return {norm(n) for n in (_measured_ids(fresh, key) or ())}

    head_red, cleared, export_red = keyed(HEAD_RED_KEY), keyed(OWED_CLEARED_KEY), keyed(REVERIFY_EXPORT_RED_KEY)
    owned: set[str] = set()
    foreign: set[str] = set()
    unmeasured: set[str] = set()
    for raw in dict.fromkeys(str(n) for n in ids if n):
        nid = norm(raw)
        if nid in head_red or nid in cleared:
            foreign.add(raw)
        elif nid in export_red:
            owned.add(raw)
        else:
            unmeasured.add(raw)
    return owned, foreign, unmeasured


def reverify_verdict(record: Mapping) -> object:
    """``status_after``, else ``status_before`` when after is null."""
    after = record.get("status_after")
    return after if after is not None else record.get("status_before")


VERDICT_DISAGREEMENT = "test-verdicts-disagree"


def _aggregate_failing(verdict: Mapping) -> list[str]:
    raw = verdict.get("failing") or verdict.get("failed_tests") or []
    return [norm_node_id(n) for n in raw if n] if isinstance(raw, (list, tuple)) else []


def verdict_disagreement(params: Mapping, *, fresh: Optional[Mapping] = None) -> Optional[Finding]:
    """One Finding(VERDICT_DISAGREEMENT) naming the aggregate test leg's verdict and the re-verify record's when the two
    cannot be reconciled; None when either is absent or they agree.

    Disagree: the record's ``status_after`` is null and its ``status_before`` is a pass/fail the aggregate does not
    hold, or one names a failing node the other does not. Compared after dropping the ids the run names red at its
    base (``base_red_ids``), the record's ``foreign_unverified`` ids, the ids the isolated-export retest ``fresh`` names
    foreign (``reverify_export_split``) and the aggregate ids of a file the record's ``edited`` paths supersede. Pure read; the
    caller refuses on the Finding, never prefers either verdict."""
    aggregate, record = targeted_test_verdict(params), reverify_record(params)
    if aggregate is None or record is None:
        return None
    failed = aggregate.get("tests_failed")
    ids_failing = _aggregate_failing(aggregate)
    agg_fails = aggregate.get("status") in ("fail", "error") or (isinstance(failed, int) and not isinstance(failed, bool) and failed > 0)
    base_red = {norm_node_id(n) for n in base_red_ids(params)}
    agg_fails = agg_fails and not (ids_failing and all(n in base_red for n in ids_failing))
    edited = {str(p).replace("\\", "/") for p in (record.get("edited") or []) if p}
    agg_ids = {n for n in ids_failing if n not in base_red and _node_file(n) not in edited}
    unowned = {norm_node_id(n) for n in (record.get("foreign_unverified") or []) if n}
    rv_ids = {n for n in reverify_live_failing(record) if n not in base_red and n not in unowned}
    if fresh is not None:
        rv_ids -= {norm_node_id(n) for n in reverify_export_split(fresh, sorted(rv_ids))[1]}
    verdict = reverify_verdict(record)
    status_gap = (
        record.get("status_after") is None and verdict in ("pass", "fail") and (verdict == "fail") != bool(agg_fails)
    )
    only_agg, only_rv = sorted(agg_ids - rv_ids), sorted(rv_ids - agg_ids)
    if agg_fails and not ids_failing and verdict == "fail":
        only_rv = []  # an aggregate that fails without naming ids cannot contradict the ids the record names
    if not (status_gap or only_agg or only_rv):
        return None
    differing = only_agg + only_rv
    detail = (
        f"aggregate test leg: status={aggregate.get('status')}, run={aggregate.get('tests_run')}, failed={failed}, "
        f"failing={sorted(agg_ids) or 'none named'}; reverify record: status_before={record.get('status_before')}, "
        f"status_after={record.get('status_after')}, run={record.get('tests_run')}, failing={sorted(rv_ids) or 'none named'}"
        f"; differing ids: {differing or 'none (status only)'}; the verdicts disagree and the land refuses; "
        f"re-run: {retest_remedy(params, [])}"
    )
    return Finding("", VERDICT_DISAGREEMENT, detail)


def reverify_passed_clean(params: Mapping) -> bool:
    """True when the re-verify record reads ``pass`` (``reverify_verdict``), names no failing node and
    carries no ``reverify_error``: a measured pass that outranks an unattributed carried ``fail``."""
    record = reverify_record(params)
    if record is None or reverify_verdict(record) != "pass" or record.get("reverify_error"):
        return False
    return not record.get("failing")


def reverify_failing_nodes(params: Mapping) -> list[str]:
    """The ``failing`` node ids of a re-verify record that reads ``fail``, for naming in a refusal;
    [] for an absent or non-fail record."""
    record = reverify_record(params)
    if record is None or reverify_verdict(record) != "fail":
        return []
    raw = record.get("failing")
    return [str(n).strip() for n in raw if n] if isinstance(raw, list) else []


def reverify_unverified_reds(params: Mapping) -> list[str]:
    """The review re-verify record's ``foreign_unverified`` ids when it reads ``fail``: posix-normalised,
    deduped, sorted, minus any id also in ``pre_existing`` (proven red at the run base). Never refuses:
    the caller lists them. Absent or non-fail record yields []."""
    record = reverify_record(params)
    if record is None or reverify_verdict(record) != "fail":
        return []

    norm = norm_node_id
    proven = {norm(n) for n in (record.get("pre_existing") or []) if n}
    return sorted({norm(n) for n in (record.get("foreign_unverified") or []) if n} - proven)


def reverify_red_findings(
    worktree_root: Path, params: Mapping, landing_paths: Sequence[str], *, fresh: Optional[Mapping] = None
) -> list[Finding]:
    """One Finding(REVIEW_REVERIFY_INDETERMINATE) when the re-verify record reads ``indeterminate`` or
    carries a non-empty ``reverify_error``: it never ran, an engine defect rather than a test result.
    Otherwise a Finding(REVIEW_REVERIFY_FAILED) per test file the run's review re-verify left red that the
    landing touches: ``params["inline_review"]["reverify"]`` reading ``fail`` (``status_after``, else
    ``status_before``), whose ``failing`` node ids and ``reverted[].tests`` name a file that is itself
    landing or imports a landing module. An absent or non-dict re-verify, a non-fail verdict, or a
    failure implicating no landed path yields []. ``failing`` ids also listed in ``pre_existing`` (red at the
    run base) or under the record's ``foreign`` key (reds the run does not own) are dropped; ``reverted[].tests``
    are kept. A fail whose every ``failing`` id is pre_existing or foreign and
    that has no reverted tests yields []; a fail naming no test at all still refuses. With ``fresh`` (the
    isolated-export retest record) ``failing`` ids ``reverify_export_split`` names foreign are dropped too.
    In-process; one read per implicated test file."""
    record = reverify_record(params)
    if record is None:
        return []
    error = record.get("reverify_error")
    if is_zero_collected(record) or (
        reverify_verdict(record) == REVERIFY_INDETERMINATE and not (isinstance(error, str) and error.strip())
        and record.get("tests_run") == 0
    ):
        return [reverify_failed_finding("", f"{zero_collected_cause(record)}; re-run: {retest_remedy(params, [])}")]
    if reverify_verdict(record) == REVERIFY_INDETERMINATE or (isinstance(error, str) and error.strip()):
        return [_indeterminate_finding(error, retest_remedy(params, []))]
    if reverify_verdict(record) != "fail":
        return []
    landed = {str(p).replace("\\", "/") for p in landing_paths}
    failing = [str(n) for n in (record.get("failing") or []) if n]
    live = reverify_live_failing(record)
    export_foreign = reverify_export_split(fresh, live)[1] if fresh is not None else set()
    nodes: list[str] = [n for n in live if n not in export_foreign]
    for entry in record.get("reverted") or []:
        if isinstance(entry, Mapping):
            nodes += [str(n) for n in (entry.get("tests") or []) if n]
    if failing and not nodes:
        return []
    by_file: dict[str, list[str]] = {}
    for node in nodes:
        by_file.setdefault(_node_file(node), []).append(node)
    out: list[Finding] = []
    if not any(by_file):
        # Trap: a red verdict naming no test file cannot be shown off-landing, so it must not land.
        return [reverify_failed_finding(
            "", f"re-verify ended red naming no failing test; re-run: {retest_remedy(params, [])}",
        )]
    for test_file, ids in by_file.items():
        repo_file = (_repo_test_path(worktree_root, test_file, landed) or test_file) if test_file else None
        if not repo_file or not (repo_file in landed or _imports_landed(worktree_root, repo_file, landed)):
            continue
        shown = "; ".join(list(dict.fromkeys(ids))[:3])
        out.append(reverify_failed_finding(
            test_file, f"{shown}; re-run: {retest_remedy(params, [test_file])}",
        ))
    return out
