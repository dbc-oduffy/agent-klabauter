"""``dispatch.execute_selected_rows``: run the staged selected rows of a run as source edits, then review and land them.

Params: ``{run_id, receipt_sha256, manifest_sha256, step?, rows?}``. ``step`` is ``source`` (default) or ``land``,
which write a script for ``workflow.fire`` and fire nothing, or ``verify``, ``test``, ``drain`` or ``seal``, which the
written scripts call. ``rows`` is the drain's outcome list. Every refusal is ``{ok: False, refusal}``.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.ceremony.detached_spawn import spawn_detached
from coordinator_core.ops.dispatch_emit import (
    exact_tests,
    kept_work,
    run_cancel,
    run_hold,
    run_token,
    selected_rows_execute_compose as compose,
    source_only_contract as contract,
    stage_ancestry,
    staged_stall,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_stage_receipt import MANIFEST_NAME, RECEIPT_NAME
from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs, _receipt_session_id
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.run_token_retire import mint_retiring_terminal_holder
from coordinator_core.ops.dispatch_emit.selected_rows_contract import FENCE_KEY
from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo
from coordinator_core.ops.workflow_fire.receipt import verify_fire_receipt, write_fire_receipt

OP = "dispatch.execute_selected_rows"
STEPS = ("source", "verify", "test", "drain", "land", "seal")
TEST_OUT_NAME = "source-only-tests.json"
TEST_JOB_NAME = "source-only-test-job.json"
_TEST_GRACE_SECS = 120.0


class _Refused(Exception):
    pass


def _refuse(message: str, run_id: Optional[str] = None) -> dict:
    out: dict[str, Any] = {"ok": False, "refusal": message}
    if run_id is not None:
        out["run_id"] = run_id
    return out


def _posix(path: str) -> str:
    return PurePosixPath(path.strip().replace("\\", "/")).as_posix()


def _bytes_or_none(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _current_shas(record: Path) -> str:
    parts = []
    for key, name in (("receipt_sha256", RECEIPT_NAME), ("manifest_sha256", MANIFEST_NAME)):
        data = _bytes_or_none(record / name)
        parts.append(f"{key}={'<no ' + name + '>' if data is None else hashlib.sha256(data).hexdigest()}")
    return ", ".join(parts)


def _stop_refusal(root: Path, run_id: str) -> None:
    record = record_dir(root, run_id)
    cancelled = run_cancel.cancelled_refusal(record)
    if cancelled:
        raise _Refused(cancelled)
    if run_hold.blocks_launch(root, run_id):
        raise _Refused(f"run {run_id} is held (held.json present or unreadable)")


def _live_refusal(root: Path, run_id: str) -> None:
    if run_cancel._has_live_fire(root, run_id):
        raise _Refused(f"a fire of run {run_id} is still live")


def _bind(root: Path, params: Mapping, *, source_checks: bool) -> contract.Binding:
    binding = contract.verify_binding(
        root, params["run_id"], params["receipt_sha256"], params["manifest_sha256"],
        check_spine=source_checks, check_entry=source_checks,
    )
    if binding.refusal:
        raise _Refused(binding.refusal)
    return binding


def _record(root: Path, params: Mapping) -> Optional[dict]:
    """The run's record, None when absent; refuses an unreadable one."""
    read = contract.read_record(root, params["run_id"])
    if read.state == contract.RECORD_UNREADABLE:
        raise _Refused(read.reason)
    return read.record


def _is_land(record: Mapping) -> bool:
    return "source_script_sha256" in record


def _bound_record(root: Path, params: Mapping, *, land: Optional[bool]) -> dict:
    """The record a script step runs under: same shas, script bytes unchanged, and of the asked script kind."""
    record = _record(root, params)
    if record is None:
        raise _Refused(f"run {params['run_id']} has no {contract.RECORD_NAME}: nothing was composed")
    for key in ("receipt_sha256", "manifest_sha256"):
        if record[key] != params[key]:
            raise _Refused(f"{key} differs from the one {contract.RECORD_NAME} was composed under")
    data = _bytes_or_none(Path(record["script_path"]))
    if data is None or hashlib.sha256(data).hexdigest() != record["script_sha256"]:
        raise _Refused(f"{record['script_path']} differs from the recorded script sha256")
    if land is not None and _is_land(record) is not land:
        raise _Refused(f"this step belongs to the {'land' if land else 'source'} script, which is not the recorded one")
    return record


def _fired(root: Path, run_id: str, script_path: str) -> bool:
    return any(
        isinstance(rec.get("script_path"), str) and Path(rec["script_path"]).resolve() == Path(script_path).resolve()
        for _, rec in staged_stall.fire_records_for_run(root, run_id)
    )


def _mint(root: Path, run_id: str, script_path: str, params: dict, *, carry_prior: bool) -> str:
    session = _receipt_session_id(params)
    try:
        with run_token._patient():
            prior = run_token._read_rec(root, run_id) or {}
        return mint_retiring_terminal_holder(
            root, run_id, script_path, caller_session=session or None, params=params,
            session_id=session or None, sizing_rel=prior.get("sizing_rel"), carry_prior=carry_prior,
        )
    except run_token.RunInFlight as exc:
        raise _Refused(f"run {run_id} is already in flight: {exc}") from exc
    except run_token.TokenUnreadable as exc:
        raise _Refused(str(exc)) from exc


def _reply(root: Path, record: Mapping, token: str, exact: tuple) -> dict:
    fire_args = {"repoRoot": root.as_posix(), "runToken": token}
    script = Path(record["script_path"]).as_posix()
    return {
        "ok": True,
        "run_id": record["run_id"],
        "script_path": script,
        "rows": record["rows"],
        "exact_tests": list(exact),
        FENCE_KEY: record["fence"],
        "owed_to_em": record["owed"],
        "tests_status": contract.TESTS_OWED,
        "fire_args": fire_args,
        "next_action": {
            "op": "workflow.fire",
            "params": {"script_path": script, "expected": record["script_sha256"], "args": fire_args},
        },
    }


def _publish(
    root: Path, params: dict, script_path: Path, text: str, record: dict, exact: tuple,
) -> dict:
    """Write script, emit receipt and token, then the record last; any failure restores what was there."""
    run_id = record["run_id"]
    data = text.encode("utf-8")
    receipt_path = script_path.with_name(script_path.name + ".emitted.json")
    record_path = record_dir(root, run_id) / contract.RECORD_NAME
    prior = {p: _bytes_or_none(p) for p in (script_path, receipt_path, record_path)}
    record.update(script_path=script_path.as_posix(), script_sha256=hashlib.sha256(data).hexdigest())
    minted = False
    try:
        script_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(script_path, data)
        write_fire_receipt(script_path, record["plan_path"], script_bytes=data)
        verdict = verify_fire_receipt(script_path)
        if verdict["verdict"] != "MATCH":
            raise _Refused(f"the emit receipt does not match the script: {verdict.get('detail', verdict['verdict'])}")
        token = _mint(root, run_id, record["script_path"], params, carry_prior=False)
        minted = True
        contract.write_record(root, run_id, record)
    except BaseException:
        for path, before in prior.items():
            if before is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write_bytes(path, before)
        if minted:
            run_token.consume(root, run_id)
        raise
    return _reply(root, record, token, exact)


def _repeat(root: Path, params: dict, record: Optional[dict], exact: tuple, *, land: bool) -> Optional[dict]:
    """The reply again for a script already composed under these shas and not yet fired, else None."""
    if record is None or _is_land(record) is not land:
        return None
    if any(record[k] != params[k] for k in ("receipt_sha256", "manifest_sha256")):
        return None
    data = _bytes_or_none(Path(record["script_path"]))
    if data is None or hashlib.sha256(data).hexdigest() != record["script_sha256"]:
        return None
    if _fired(root, record["run_id"], record["script_path"]):
        return None
    token = _mint(root, record["run_id"], record["script_path"], params, carry_prior=True)
    return _reply(root, record, token, exact)


def _source(root: Path, params: dict) -> dict:
    run_id = params["run_id"]
    _stop_refusal(root, run_id)
    _live_refusal(root, run_id)
    binding = _bind(root, params, source_checks=True)
    repeat = _repeat(root, params, _record(root, params), binding.exact_tests, land=False)
    if repeat is not None:
        return repeat
    refusal = contract.save_entry_blobs(root, binding.manifest)
    if refusal:
        raise _Refused(refusal)
    record = record_dir(root, run_id)
    owed = contract.owed_work(root, binding.plan_path, binding.manifest)
    spine_rows = load_rows_memo((root / binding.plan_path).read_text(encoding="utf-8")).rows
    shas = {k: params[k] for k in ("receipt_sha256", "manifest_sha256")}
    text = compose.compose_source(
        binding.manifest, spine_rows, owed, run_id=run_id, plan_path=binding.plan_path, binding=shas,
        exact_tests=binding.exact_tests,
    )
    for name in (contract.RESULT_NAME, TEST_OUT_NAME, TEST_JOB_NAME):
        (record / name).unlink(missing_ok=True)
    body = {
        "run_id": run_id, "plan_path": binding.plan_path, **shas,
        "rows": [str(r["id"]) for r in binding.manifest["rows"]],
        "fence": list(binding.manifest[FENCE_KEY]), "owed": owed,
    }
    return _publish(root, params, root / RUN_DIR_ROOT / f"{run_id}.source-only.workflow.mjs", text, body, binding.exact_tests)


def _verify(root: Path, params: dict) -> dict:
    _stop_refusal(root, params["run_id"])
    record = _bound_record(root, params, land=None)
    _bind(root, params, source_checks=not _is_land(record))
    return {"ok": True, "run_id": params["run_id"]}


def _test_result(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and "status" in data else None


def _measured(tests: tuple, data: Mapping) -> dict:
    failed = data.get("tests_failed")
    return {
        "tests": list(tests),
        "status": data.get("status"),
        "run": data.get("tests_run", 0),
        "failed": failed if isinstance(failed, int) else len(data.get("failing") or ()),
    }


def _test_job(record: Path, script_sha256: str) -> Optional[dict]:
    try:
        job = json.loads((record / TEST_JOB_NAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise _Refused(f"{TEST_JOB_NAME} is unreadable: {exc}") from exc
    return job if isinstance(job, dict) and job.get("script_sha256") == script_sha256 else None


def _test_leg_budget_secs() -> float:
    from coordinator_core.ops.test_leg_run import TEST_LEG_MINUTES_BUDGET

    return TEST_LEG_MINUTES_BUDGET * 60.0


def _test(root: Path, params: dict) -> dict:
    run_id = params["run_id"]
    _stop_refusal(root, run_id)
    bound = _bound_record(root, params, land=False)
    tests = _bind(root, params, source_checks=False).exact_tests
    if not tests:
        raise _Refused("the stage pins no exact test list: this run executes no test")
    record = record_dir(root, run_id)
    out = record / TEST_OUT_NAME
    reply = {"ok": True, "run_id": run_id, "tests": list(tests), "done": False}
    job = _test_job(record, bound["script_sha256"])
    if job is None:
        out.unlink(missing_ok=True)
        job = {"script_sha256": bound["script_sha256"], "started_at": time.time()}
        atomic_write_bytes(record / TEST_JOB_NAME, json.dumps(job).encode("utf-8"))
        from coordinator_core.ops import test_leg_run

        argv = ["--run-id", run_id, "--repo-root", str(root), "--out", str(out), "--", *tests]
        if not spawn_detached(str(root), os.path.abspath(test_leg_run.__file__), argv):
            (record / TEST_JOB_NAME).unlink(missing_ok=True)
            raise _Refused("the test leg could not be started")
        return reply
    data = _test_result(out)
    if data is not None:
        return {**reply, "done": True, **{k: v for k, v in _measured(tests, data).items() if k != "tests"}}
    if time.time() - float(job.get("started_at") or 0) > _test_leg_budget_secs() + _TEST_GRACE_SECS:
        return {**reply, "ok": False, "done": True, "refusal": "the test leg left no result within its budget"}
    return reply


def _drain_problem(root: Path, manifest: Mapping, outcomes: Any) -> tuple[Optional[str], list[str]]:
    """`(why the rows did not finish or None, changed fenced paths)`."""
    if not isinstance(outcomes, list) or not all(isinstance(o, dict) and o.get("id") for o in outcomes):
        return "rows must be the list of row outcomes", []
    rows = {str(r["id"]): {_posix(w) for w in r.get("writes") or () if isinstance(w, str)} for r in manifest["rows"]}
    by_id = {str(o["id"]): o for o in outcomes}
    strangers = sorted(set(by_id) - set(rows))
    if strangers:
        return f"outcome(s) name row(s) outside the stage: {', '.join(strangers)}", []
    baseline = {_posix(k): v for k, v in (manifest.get(contract.ENTRY_KEY) or {}).items()}
    changed: list[str] = []
    for rid, writes in rows.items():
        outcome = by_id.get(rid)
        if outcome is None or outcome.get("status") != "done":
            return f"row {rid} is not reported done", []
        others = set().union(*(w for other, w in rows.items() if other != rid), set()) - writes
        foreign = sorted({_posix(p) for p in outcome.get("paths") or () if isinstance(p, str)} & others)
        if foreign:
            return f"row {rid} reports another row's path(s): {', '.join(foreign)}", []
        moved = [
            p for p in sorted(writes)
            if kept_work.fingerprint(root, p) != baseline.get(p) or (baseline.get(p) is None and (root / p).exists())
        ]
        if not moved:
            return f"row {rid} changed none of its files", []
        changed += [p for p in moved if p not in changed]
    return None, changed


def _drain(root: Path, params: dict) -> dict:
    run_id = params["run_id"]
    _stop_refusal(root, run_id)
    record = _bound_record(root, params, land=False)
    binding = _bind(root, params, source_checks=False)

    def _not_drained(reason: str) -> dict:
        return {**_refuse(reason, run_id), "drained": False, "reason": reason, "owed_to_em": record["owed"]}

    reason, changed = _drain_problem(root, binding.manifest, params.get("rows"))
    if reason:
        return _not_drained(reason)
    measured = None
    if binding.exact_tests:
        rdir = record_dir(root, run_id)
        data = _test_result(rdir / TEST_OUT_NAME)
        if data is None or _test_job(rdir, record["script_sha256"]) is None:
            return _not_drained("the pinned test job has not finished")
        measured = _measured(binding.exact_tests, data)
    refusal = contract.write_result(
        root, run_id, binding.manifest, rows=params["rows"], exact_tests_result=measured,
    )
    if refusal:
        return _not_drained(refusal)
    return {
        "ok": True, "drained": True, "run_id": run_id, "rows": record["rows"], "changed_paths": changed,
        "exact_tests": measured, "owed_to_em": record["owed"], "tests_status": contract.TESTS_OWED,
    }


def _seal(root: Path, params: dict) -> dict:
    run_id = params["run_id"]
    _stop_refusal(root, run_id)
    _bound_record(root, params, land=True)
    _bind(root, params, source_checks=False)
    refusal = contract.seal_reviewed(root, run_id)
    if refusal:
        raise _Refused(refusal)
    result = contract.read_result(root, run_id)
    measured = result["exact_tests"]
    if measured is not None and any(v["reviewed_blob"] != v["post_blob"] for v in result["paths"].values()):
        measured = {**measured, "before_review_edits": True}
    return {"ok": True, "run_id": run_id, "reviewed_paths": sorted(result["paths"]), "measured": measured}


def _land(root: Path, params: dict) -> dict:
    run_id = params["run_id"]
    _stop_refusal(root, run_id)
    _live_refusal(root, run_id)
    binding = _bind(root, params, source_checks=False)
    record = _record(root, params)
    result = contract.read_result(root, run_id)
    if record is None or result is None:
        raise _Refused(f"no {contract.RESULT_NAME}: the source run has not drained")
    if any(record[k] != params[k] for k in ("receipt_sha256", "manifest_sha256")):
        raise _Refused(f"the shas differ from the ones {contract.RECORD_NAME} was composed under")
    measured = result.get("exact_tests")
    if binding.exact_tests and (not measured or measured.get("status") != "pass"):
        raise _Refused(f"the exact tests did not pass: {measured}")
    moved = [
        path for path, held in result["paths"].items()
        if (None if (data := _bytes_or_none(root / path)) is None else kept_work.blob_sha(data)) != held["post_blob"]
    ]
    if moved:
        raise _Refused(f"file(s) differ from their drained bytes: {', '.join(moved)}")
    repeat = _repeat(root, params, record, binding.exact_tests, land=True)
    if repeat is not None:
        return repeat
    if not result.get("run_base_sha"):
        raise _Refused(f"{contract.RESULT_NAME} records no run_base_sha: the review has no base to read from")
    fragment, schemas = _load_review_inputs("plan")
    script_rel = compose.land_script_rel(run_id)
    text = compose.compose_land(
        binding.manifest, record["owed"], result, repo_root=root, run_id=run_id, plan_path=binding.plan_path,
        run_base_sha=result["run_base_sha"], session_id=_receipt_session_id(params),
        binding={k: params[k] for k in ("receipt_sha256", "manifest_sha256")},
        review_roster_fragment=fragment, review_stage_schemas=schemas, script_path=script_rel,
    )
    body = dict(record)
    if not _is_land(record):
        body.update(source_script_path=record["script_path"], source_script_sha256=record["script_sha256"])
    return _publish(root, params, root / script_rel, text, body, binding.exact_tests)


_HANDLERS = {"source": _source, "verify": _verify, "test": _test, "drain": _drain, "land": _land, "seal": _seal}


def execute_selected_rows(root: Path, params: dict) -> dict:
    """The ``dispatch.execute_selected_rows`` reply for `params` over the main worktree `root`."""
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not safe_id(run_id):
        return _refuse("run_id must be a single safe path segment")
    step = params.get("step") or "source"
    if step not in STEPS:
        return _refuse(f"step must be one of {', '.join(STEPS)}", run_id)
    root = Path(root).resolve()
    record = record_dir(root, run_id)
    if not all(isinstance(params.get(k), str) and params[k] for k in ("receipt_sha256", "manifest_sha256")):
        return _refuse(
            f"receipt_sha256 and manifest_sha256 are both required; the current values are {_current_shas(record)}",
            run_id,
        )
    try:
        with stage_ancestry.hold(record):
            return _HANDLERS[step](root, params)
    except _Refused as exc:
        return _refuse(str(exc), run_id)
    except (contract.SourceOnlyUnreadable, exact_tests.ExactTestsPinError) as exc:
        return _refuse(str(exc), run_id)


@register_op(OP)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.execute_selected_rows": execute the staged selected rows of a run, source edits only."""
    if repo_root is None:
        return _refuse(f"{OP} requires repo_root")
    try:
        return execute_selected_rows(main_worktree_root(Path(repo_root)), params if isinstance(params, dict) else {})
    except Exception as exc:  # noqa: BLE001 -- a compose or write failure is a refusal, never a half-made run
        return _refuse(f"{type(exc).__name__}: {exc}")
