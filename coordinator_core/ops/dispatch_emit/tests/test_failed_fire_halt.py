"""A fire that exits failed halts the runs it drove; a resumed record is never left `resumed`."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.workflow_fire import headless

RUN = "warp-2026-11-20-passive-freshness-status-969ba3-20261120T005822-b26336"
ERROR = "AgentFailed: codex returned no schema-valid result: 'arm' is a required property"


@pytest.fixture(autouse=True)
def _no_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(halted_run, "_schedule_resume_build", lambda *_a, **_k: None)
    monkeypatch.setattr(halted_run, "find_split_trees", lambda *_a, **_k: [])


def _resumed(root: Path) -> Path:
    rd = record_dir(root, RUN)
    halted_run.write_halt_marker(rd, halted="ledger-check", sizing_rel=None, reason="original halt")
    assert halted_run.mark_resumed(rd)
    return rd


def test_failed_resume_replaces_resumed_marker_with_a_halt_naming_the_failure(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = _resumed(tmp_path)
    result = {"parent_id": "resume-" + RUN, "runs": [{"run_id": RUN, "status": "failed", "error": ERROR}]}
    ids = failed_fire_halt.failed_run_ids(result, str(tmp_path / "resume-x.launcher.workflow.mjs"))
    assert failed_fire_halt.halt_failed_fire(tmp_path, ids, ERROR) == [RUN]
    marker = json.loads((rd / "halted.json").read_text(encoding="utf-8"))
    assert marker["status"] == "halted" and marker["halted"] == "run_failed"
    assert "'arm' is a required property" in marker["reason"]


def test_failed_run_without_a_marker_gets_a_halt_from_its_script_name(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    script = tmp_path / "scratch" / "warp" / f"{RUN}.workflow.mjs"
    ids = failed_fire_halt.failed_run_ids(None, str(script))
    failed_fire_halt.halt_failed_fire(tmp_path, ids, "Expecting ',' delimiter: line 1 column 485")
    assert halted_run.read_strict(rd)["halted"] == "run_failed"


def test_existing_halt_is_left_alone_and_unknown_run_is_not_invented(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = record_dir(tmp_path, RUN)
    halted_run.write_halt_marker(rd, halted="ledger-check", sizing_rel=None)
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN, "warp-never-minted"], "boom") == []
    assert not record_dir(tmp_path, "warp-never-minted").exists()


def test_headless_execute_halts_failed_run_instead_of_exiting_silently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(headless, "_halt_failed_fire", lambda record, result, error, driven=None: seen.append(error))
    source = tmp_path / f"{RUN}.workflow.mjs"
    source.write_text("export const meta={};\nthrow new Error('boom');", encoding="utf-8")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "start").touch()
    import hashlib
    path = tmp_path / "record.json"
    path.write_text(json.dumps({"fire_id": "t", "script_path": str(source),
        "script_sha256": hashlib.sha256(source.read_bytes()).hexdigest(), "repo_root": str(tmp_path),
        "artifact_dir": str(artifacts), "backend": "codex", "journal_path": str(artifacts / "journal.jsonl"),
        "timeout_s": 10}), encoding="utf-8")
    assert headless.execute(path)["exit_code"] == 1
    assert seen and "boom" in seen[0]


def test_a_landed_record_is_not_overwritten_by_a_failed_fire(tmp_path):
    import json
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    run = "warp-2026-11-20-x-111111-20261120T000000-aaaaaa"
    rd = record_dir(tmp_path, run)
    rd.mkdir(parents=True)
    (rd / "halted.json").write_text(json.dumps({"status": halted_run.STATUS_LANDED}), encoding="utf-8")
    assert failed_fire_halt.halt_failed_fire(tmp_path, [run], "boom") == []
    assert json.loads((rd / "halted.json").read_text(encoding="utf-8"))["status"] == halted_run.STATUS_LANDED


def test_a_run_with_no_prior_halt_takes_its_sizing_from_the_token_record_and_names_the_refire(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, run_token

    monkeypatch.setattr(failed_fire_halt, "_commit", lambda *_a, **_k: {"committed": False})
    sizing = "state/sizings/2026-11/2026-11-20-passive-freshness-status-969ba3.yaml"
    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    (tmp_path / ".git").mkdir(exist_ok=True)
    run_token.mint(tmp_path, RUN, f"scratch/warp/{RUN}.workflow.mjs", sizing_rel=sizing)
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN], "script-missing") == [RUN]
    marker = halted_run.read_strict(rd)
    assert marker["sizing_rel"] == sizing
    assert marker["next_action"]["resume"]["sizing"] == sizing and marker["next_action"]["resume"]["run_id"] == RUN


def test_a_run_with_no_sizing_anywhere_halts_with_no_refire(tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN], "boom") == [RUN]
    marker = halted_run.read_strict(rd)
    assert marker["sizing_rel"] is None and "next_action" not in marker


def test_emit_run_hint_never_raises_on_a_malformed_params_shape(tmp_path):
    assert headless._emit_run_hint({"preminted_run_id": RUN}, str(tmp_path)) == RUN
    assert headless._emit_run_hint({"paramsFile": str(tmp_path / "absent.json")}, str(tmp_path)) is None
    assert headless._emit_run_hint({"preminted_run_id": 7}, str(tmp_path)) is None
    assert headless._emit_run_hint("not a dict", str(tmp_path)) is None


def _git_root(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    return tmp_path


def test_the_emit_record_is_live_inside_the_scope_and_gone_after_any_exit(tmp_path):
    from coordinator_core.ops.dispatch_emit import minted_run

    root = _git_root(tmp_path)
    with minted_run.emit_scope(root, RUN):
        assert minted_run.emit_live(root, RUN)
        assert not minted_run.emit_held_by_other(root, RUN)
    assert not minted_run.emit_live(root, RUN)
    with pytest.raises(RuntimeError):
        with minted_run.emit_scope(root, RUN):
            raise RuntimeError("emit failed")
    assert not minted_run.emit_live(root, RUN)


def test_a_dead_pid_record_reads_gone_and_is_removed(tmp_path, monkeypatch):
    from coordinator_core.group_em import session_registry
    from coordinator_core.ops.dispatch_emit import minted_run

    root = _git_root(tmp_path)
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: False)
    path = minted_run._emit_record_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": 4242, "tid": 1, "run_id": RUN, "token": "x"}), encoding="utf-8")
    assert not minted_run.emit_live(root, RUN)
    assert not path.exists()


def test_an_aged_record_reads_gone_even_when_its_pid_is_alive_and_a_young_one_reads_live(tmp_path):
    import os
    import time

    from coordinator_core.ops.dispatch_emit import minted_run

    root = _git_root(tmp_path)
    path = minted_run._emit_record_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": os.getpid(), "tid": 1, "run_id": RUN, "token": "x"}), encoding="utf-8")
    assert minted_run.emit_live(root, RUN)
    old = time.time() - minted_run._EMIT_RECORD_MAX_AGE_SECS - 60
    os.utime(path, (old, old))
    assert not minted_run.emit_live(root, RUN)
    assert not path.exists()


def test_a_commit_thread_that_dies_records_its_error_in_the_stamp(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    stamps: list = []

    def boom(repo_root, run_id):
        raise RuntimeError("commit exploded")

    monkeypatch.setattr(failed_fire_halt, "commit_written_halt", boom)
    assert failed_fire_halt.start_commit("k-err", tmp_path, ["r1"], stamps.append)
    failed_fire_halt.join_commits()
    assert stamps and stamps[-1]["committed"] is False
    assert "commit exploded" in stamps[-1]["error"]


def test_a_nested_or_second_emit_never_removes_the_record_a_live_holder_owns(tmp_path):
    from coordinator_core.ops.dispatch_emit import minted_run

    root = _git_root(tmp_path)
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with minted_run.emit_scope(root, RUN):
            held.set()
            release.wait(10)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(10)
        assert minted_run.emit_held_by_other(root, RUN)
        with minted_run.emit_scope(root, RUN):
            pass
        assert minted_run.emit_live(root, RUN), "a second emit's exit removed the live holder's record"
    finally:
        release.set()
        thread.join(10)
    assert not minted_run.emit_live(root, RUN)

    with minted_run.emit_scope(root, RUN):
        with minted_run.emit_scope(root, RUN):
            pass
        assert minted_run.emit_live(root, RUN), "a nested re-entry's exit removed the outer hold"
    assert not minted_run.emit_live(root, RUN)


def test_dispatch_emit_answers_emit_pending_for_a_preminted_run_another_emit_holds(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import minted_run, op

    root = _git_root(tmp_path)
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with minted_run.emit_scope(root, RUN):
            held.set()
            release.wait(10)

    entered: list = []
    monkeypatch.setattr(op, "_dispatch_emit_body", lambda *_a, **_k: entered.append(1) or {"path": "p", "run_id": RUN})
    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(10)
        reply = op._dispatch_emit({"preminted_run_id": RUN}, root)
        assert reply["status"] == "emit_pending" and reply["path"] == "" and reply["run_id"] == RUN
        assert reply["retry_after"] > 0 and not entered
    finally:
        release.set()
        thread.join(10)
    assert op._dispatch_emit({"preminted_run_id": RUN}, root)["path"] == "p" and entered


def test_an_emit_that_mints_its_own_run_holds_the_record_until_dispatch_emit_exits_by_any_exit(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import minted_run, op

    root = _git_root(tmp_path)
    seen: list = []

    def body(*_a, **_k):
        op._hold_emit_liveness(root, RUN)
        seen.append(minted_run.emit_live(root, RUN))
        if len(seen) == 2:
            raise RuntimeError("emit failed after the mint")
        return {"path": "p"}

    monkeypatch.setattr(op, "_dispatch_emit_body", body)
    assert op._dispatch_emit({}, root) == {"path": "p"}
    assert not minted_run.emit_live(root, RUN)
    with pytest.raises(RuntimeError):
        op._dispatch_emit({}, root)
    assert seen == [True, True] and not minted_run.emit_live(root, RUN)


def _run_wrapper(tmp_path: Path, replies: list) -> dict:
    """Render the deferred wrapper, run it in node with the emit replies queued and a virtual clock, return {result, calls, waited_ms}."""
    from coordinator_core.ops.dispatch_emit import deferred_emit_script as des

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    script = des.write_deferred_script(tmp_path, {"ask_brief": "x", "preminted_run_id": RUN})
    body = "\n".join(ln for ln in script.read_text(encoding="utf-8").splitlines() if not ln.startswith("export const meta"))
    code = (
        f"const REPLIES = {json.dumps(replies)};\n"
        "const calls = []; let waited = 0;\n"
        "const setTimeout = (fn, ms) => { waited += ms; fn(); };\n"
        "const workflow = async () => ({ started: true });\n"
        "const engineOp = async () => { const r = REPLIES[Math.min(calls.length, REPLIES.length - 1)]; calls.push('emit'); return r; };\n"
        f"(async () => {{\n{body}\n}})().then((r) => console.log(JSON.stringify({{ result: r, calls, waited }})));\n"
    )
    out = subprocess.run([node, "--input-type=commonjs", "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_wrapper_re_asks_on_emit_pending_past_five_seconds_and_proceeds(tmp_path):
    pending = {"run_id": RUN, "path": "", "status": "emit_pending", "retry_after": 2}
    landed = {"path": f"scratch/warp/{RUN}.workflow.mjs", "run_id": RUN, "fire_args": {}}
    out = _run_wrapper(tmp_path, [pending, pending, pending, landed])
    assert out["calls"].count("emit") == 4
    assert out["waited"] > 5000
    assert "halted_by" not in out["result"] and out["result"].get("status") != "emit_refused"


def test_the_wrapper_halts_minted_not_started_when_the_emit_stays_pending_past_its_total_wait(tmp_path):
    pending = {"run_id": RUN, "path": "", "status": "emit_pending", "retry_after": 2}
    out = _run_wrapper(tmp_path, [pending])
    assert out["result"]["status"] == "minted_not_started" and out["result"]["run_id"] == RUN
    assert 120000 <= out["waited"] < 130000 and out["calls"].count("emit") > 3


def _driver_log(tmp_path: Path, result: str) -> dict:
    log = tmp_path / "driver.log"
    log.write_text(json.dumps({"type": "result", "subtype": "success", "result": result}) + "\n", encoding="utf-8")
    return {"log_path": str(log)}


def test_marker_only_writes_the_marker_and_commits_nothing(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    monkeypatch.setattr(failed_fire_halt, "_commit", lambda *a, **k: pytest.fail("marker_only committed"))
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN], "boom", marker_only=True) == [RUN]
    assert halted_run.read_strict(rd)["halted"] == "run_failed"


def test_driver_cause_reads_a_json_result_prose_and_nothing(tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    structured = _driver_log(tmp_path, json.dumps({"halted_by": "refusal", "reason": "no ready plan"}))
    assert failed_fire_halt.driver_cause(structured) == ("refusal", "no ready plan")
    nested = _driver_log(tmp_path, json.dumps({"halted_by": {"halted": "ledger-check", "reason": "r"}}))
    assert failed_fire_halt.driver_cause(nested) == ("ledger-check", "r")
    prose = _driver_log(tmp_path, "The halt reason is `plan-blitz reported no ready plan`.")
    assert failed_fire_halt.driver_cause(prose) == (None, "plan-blitz reported no ready plan")
    assert failed_fire_halt.driver_cause(_driver_log(tmp_path, "nothing")) == (None, None)
    assert failed_fire_halt.driver_cause({"log_path": str(tmp_path / "absent.log")}) == (None, None)
    assert failed_fire_halt.driver_cause(_driver_log(tmp_path, json.dumps({"halted_by": "Bad Token!"})))[0] is None


def test_driver_cause_never_reads_plain_prose_halted_by_as_a_cause(tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    assert failed_fire_halt.driver_cause(_driver_log(tmp_path, "The run was halted by the operator."))[0] is None
    assert failed_fire_halt.driver_cause(_driver_log(tmp_path, "halted_by `refusal`"))[0] == "refusal"
