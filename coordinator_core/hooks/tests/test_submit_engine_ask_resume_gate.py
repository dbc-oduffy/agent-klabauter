"""The hook's resume route refuses a cancelled, superseded or closed run and a foreign driver (absent
`args.takeover`), logs a takeover and refreshes the run token, and lets the same or an unrecorded driver through."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask_fresh_refire import RUN, _marker, _payload, _repo
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import resume_gate
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.resume_gate import REFUSE_FOREIGN_DRIVER, TAKEOVER_LOG, ResumeRefused, check_resume

from coordinator_core.hooks.tests.test_submit_engine_ask_fresh_refire import SIZING_REL


def _drive(root, monkeypatch, session, **args):
    monkeypatch.setattr(hrr, "engine_sha", lambda: None)
    monkeypatch.setattr(mod, "_spawn_recompose", lambda r, run_id: True)
    minted: list = []
    monkeypatch.setattr(mod, "_ensure_launcher_run_token", lambda r, run_id, s, sess: minted.append(sess))
    payload = _payload(root, **args)
    payload["session_id"] = session
    params = {"session_id": session, "ask": True, "sizing_path": SIZING_REL}
    envelope, result = mod._resume_route(root, SIZING_REL, payload, params, session, None, retired=[])
    return envelope, result, minted


def _stage(root, session):
    (root / RECORD_DIR_ROOT / RUN / "run-stage.json").write_text(
        json.dumps({"stage": "commit", "session_id": session}), encoding="utf-8")


def _refusal(envelope) -> str:
    out = envelope["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    return out["permissionDecisionReason"]


def _set_marker(root, **fields):
    path = root / RECORD_DIR_ROOT / RUN / "halted.json"
    path.write_text(json.dumps({**_marker(root), **fields}), encoding="utf-8")


def test_a_cancelled_run_is_refused_with_the_fresh_alternative(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=None)
    _set_marker(root, halted="cancelled")
    envelope, result, _ = _drive(root, monkeypatch, "s1")
    assert result is None and "cancelled" in _refusal(envelope) and "fresh" in _refusal(envelope)


@pytest.mark.parametrize("fields", [{"halted": "cancelled"}, {"status": "superseded"}, {"status": "closed"}])
def test_a_fresh_refire_of_a_terminal_run_mints_instead_of_refusing(tmp_path, monkeypatch, fields):
    root = _repo(tmp_path, stamp=None)
    _set_marker(root, **fields)
    envelope, result, _ = _drive(root, monkeypatch, "s1", fresh=True)
    assert (envelope, result) == (None, None)


def test_a_fresh_refire_of_a_foreign_driven_run_is_not_refused(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=None)
    _stage(root, "other")
    envelope, _, _ = _drive(root, monkeypatch, "s1", fresh=True)
    assert envelope is None or envelope["hookSpecificOutput"]["permissionDecision"] != "deny"


@pytest.mark.parametrize("status", ["superseded", "closed"])
def test_a_superseded_or_closed_run_is_refused(tmp_path, status):
    root = _repo(tmp_path, stamp=None)
    _set_marker(root, status=status)
    with pytest.raises(ResumeRefused, match=status) as exc:
        check_resume(root, RUN, "s1", None)
    assert "fresh" in str(exc.value)


def test_a_foreign_driver_is_refused_without_takeover(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=None)
    _stage(root, "other")
    envelope, _, minted = _drive(root, monkeypatch, "s1")
    assert "takeover" in _refusal(envelope) and "other" in _refusal(envelope)
    assert minted == [] and not (root / RECORD_DIR_ROOT / RUN / TAKEOVER_LOG).exists()
    assert REFUSE_FOREIGN_DRIVER == "resume-foreign-driver"


def test_a_foreign_driver_with_takeover_resumes_and_logs(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=None)
    _stage(root, "other")
    envelope, result, minted = _drive(root, monkeypatch, "s1", takeover={"reason": "peer died"})
    assert envelope is not None or result is not None
    assert "s1" in minted
    rows = [json.loads(l) for l in (root / RECORD_DIR_ROOT / RUN / TAKEOVER_LOG).read_text().splitlines()]
    assert len(rows) == 1
    assert (rows[0]["from_session"], rows[0]["to_session"], rows[0]["reason"]) == ("other", "s1", "peer died")
    assert rows[0]["at"]


def test_an_empty_takeover_reason_does_not_take_over(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=None)
    _stage(root, "other")
    envelope, _, _ = _drive(root, monkeypatch, "s1", takeover={"reason": "  "})
    assert "takeover" in _refusal(envelope)


def test_the_same_driver_resumes_without_a_log(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=None)
    _stage(root, "s1")
    envelope, result, minted = _drive(root, monkeypatch, "s1")
    assert envelope is not None or result is not None
    assert not (root / RECORD_DIR_ROOT / RUN / TAKEOVER_LOG).exists()


def _stage_with(root, **fields):
    (root / RECORD_DIR_ROOT / RUN / "run-stage.json").write_text(
        json.dumps({"stage": "commit", **fields}), encoding="utf-8")


@pytest.mark.parametrize("fields", [
    {"session_id": "child", "submitter_session_id": "s1"},
    {"session_id": "child", "adopted_from": ["s1"]},
    {"session_id": "child", "driver_session_ids": ["child", "s1"]},
])
def test_the_submitter_of_a_child_driven_run_needs_no_takeover(tmp_path, fields):
    root = _repo(tmp_path, stamp=None)
    _stage_with(root, **fields)
    assert check_resume(root, RUN, "s1", None) is None
    assert not (root / RECORD_DIR_ROOT / RUN / TAKEOVER_LOG).exists()


def test_a_third_session_is_still_refused_and_takeover_returns_the_prior_driver(tmp_path):
    root = _repo(tmp_path, stamp=None)
    _stage_with(root, session_id="child", submitter_session_id="s1", adopted_from=["s0"], driver_session_ids=["child"])
    with pytest.raises(ResumeRefused) as exc:
        check_resume(root, RUN, "third", None)
    assert exc.value.reason == REFUSE_FOREIGN_DRIVER
    assert check_resume(root, RUN, "third", "peer died") == "child"


def test_the_first_run_stage_stamp_records_the_submitter(tmp_path):
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, stamp_run_stage

    root = _repo(tmp_path, stamp=None)
    (root / RECORD_DIR_ROOT / RUN / "run-stage.json").unlink(missing_ok=True)
    stamp_run_stage(root, RUN, "minted", session_id="s1")
    assert read_run_stage(root, RUN)["submitter_session_id"] == "s1"


def test_a_legacy_record_without_a_submitter_admits_the_session_its_emission_receipt_names(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_run

    root = _repo(tmp_path, stamp=None)
    _stage_with(root, session_id="child")
    monkeypatch.setattr(halted_run, "recorded_emitter", lambda r, run_id: "s1")
    assert check_resume(root, RUN, "s1", None) is None
    with pytest.raises(ResumeRefused) as exc:
        check_resume(root, RUN, "third", None)
    assert exc.value.reason == REFUSE_FOREIGN_DRIVER


def test_every_session_the_stall_detector_reads_as_a_driver_is_an_owner_here():
    from coordinator_core.ops.dispatch_emit.resume_gate import _owners
    from coordinator_core.ops.dispatch_emit.staged_stall import _recorded_sessions

    stage = {"session_id": "a", "adopted_from": ["b", "c"], "driver_session_ids": ["d", "e"]}
    assert set(_recorded_sessions(stage)) <= _owners(stage)


def test_the_first_stamp_of_a_served_request_records_the_carried_caller_as_submitter(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, stamp_run_stage
    from coordinator_core.session import core

    root = _repo(tmp_path, stamp=None)
    (root / RECORD_DIR_ROOT / RUN / "run-stage.json").unlink(missing_ok=True)
    monkeypatch.setattr(core, "carried_session_id", lambda: "caller")
    monkeypatch.setattr(core, "resolve_session_id", lambda *a, **k: "child-env")
    stamp_run_stage(root, RUN, "minted")
    stage = read_run_stage(root, RUN)
    assert stage["submitter_session_id"] == stage["session_id"] == "caller"


def test_takeover_recorded_is_true_only_after_a_takeover_row_is_logged(tmp_path):
    from coordinator_core.ops.dispatch_emit.resume_gate import record_takeover, takeover_recorded

    root = _repo(tmp_path, stamp=None)
    rd = root / RECORD_DIR_ROOT / RUN
    assert takeover_recorded(rd) is False
    record_takeover(rd, "child", "s1", "peer died")
    assert takeover_recorded(rd) is True


def test_an_unrecorded_driver_is_not_refused(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=None)
    envelope, result, _ = _drive(root, monkeypatch, "s1")
    assert envelope is not None or result is not None


def test_an_engine_ask_missing_route_refusal_names_the_takeover_call_that_rebinds(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.ops.dispatch_emit.op import SUBMITTED_EM_ROUTE

    root = _repo(tmp_path, stamp=None)
    route = {"version": 1, "session_id": "other", "provider": "claude"}
    ledger.run_dir(root, RUN).mkdir(parents=True, exist_ok=True)
    ledger.bind_verified_route(root, RUN, route)
    token = SUBMITTED_EM_ROUTE.set({**route, "session_id": "s1"})
    try:
        envelope, result, _ = _drive(root, monkeypatch, "s1")
    finally:
        SUBMITTED_EM_ROUTE.reset(token)
    assert result is None and "no matching authenticated route" in _refusal(envelope)
    assert "call workflow.fire on it with takeover: true" in _refusal(envelope)


def test_takeover_is_an_accepted_key_on_both_surfaces():
    from coordinator_core.ops import engine_ask_submit

    assert "takeover" in mod._ARGS_KEYS and "takeover" in engine_ask_submit._KNOWN_KEYS


def test_a_run_live_under_a_foreign_session_is_refused_even_with_takeover(tmp_path, monkeypatch):
    """A takeover names a dead driver; a live one is never taken over. The live check runs before the resume gate."""
    from coordinator_core.warm import live_runs

    root = _repo(tmp_path, stamp=None)
    _stage(root, "other")
    monkeypatch.setattr(live_runs, "run_is_live", lambda r, run_id, **kw: run_id == RUN)
    envelope, result, minted = _drive(root, monkeypatch, "s1", takeover={"reason": "peer is slow"})
    assert result is None and "is live" in _refusal(envelope) and "second launcher" in _refusal(envelope)
    assert minted == [] and not (root / RECORD_DIR_ROOT / RUN / TAKEOVER_LOG).exists()
    stage = json.loads((root / RECORD_DIR_ROOT / RUN / "run-stage.json").read_text(encoding="utf-8"))
    assert stage["session_id"] == "other"


BOOT = 1_700_000_000.0


@pytest.fixture
def iso_liveness(tmp_path_factory, monkeypatch):
    """An empty harness registry and projects root, so liveness reads only what a test writes."""
    from coordinator_core.session import liveness

    cfg = tmp_path_factory.mktemp("claude-config")
    (cfg / "sessions").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.setattr(liveness, "_registry_snapshot_cache", None)
    monkeypatch.setattr(liveness, "_registry_snapshot_cache_at", None)
    yield cfg
    monkeypatch.setattr(liveness, "_registry_snapshot_cache", None)
    monkeypatch.setattr(liveness, "_registry_snapshot_cache_at", None)


pytestmark = [pytest.mark.complete, pytest.mark.usefixtures("iso_liveness")]


def dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    return proc.pid


def write_session(root, sid, *, pid=None, start=None, last_activity=None) -> None:
    """A real local session record: a meta.json naming a stable pid, or recency only."""
    from coordinator_core.session import core

    sdir = core.session_dir(sid, str(root))
    os.makedirs(sdir)
    meta = {}
    if pid is not None:
        meta.update(stable_pid=str(pid), stable_pid_start_epoch=str(int(start)))
    if last_activity is not None:
        meta["last_activity"] = last_activity
    with open(os.path.join(sdir, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh)
    if last_activity is not None:
        stamp = datetime.fromisoformat(last_activity.replace("Z", "+00:00")).timestamp()
        os.utime(os.path.join(sdir, "meta.json"), (stamp, stamp))


def write_live_session(root, sid) -> None:
    import psutil

    write_session(root, sid, pid=os.getpid(), start=psutil.Process().create_time())


def write_dead_session(root, sid) -> int:
    pid = dead_pid()
    write_session(root, sid, pid=pid, start=time.time() - 3600)
    return pid


def write_transcript(cfg, sid, mtime) -> None:
    path = cfg / "projects" / "-slug" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))


def takeover_rows(root) -> list:
    path = root / RECORD_DIR_ROOT / RUN / TAKEOVER_LOG
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_a_dead_driver_is_taken_over_by_a_default_refire_and_logged(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=None)
    _stage(root, "other")
    pid = write_dead_session(root, "other")
    envelope, result, minted = _drive(root, monkeypatch, "s1")
    assert envelope is not None or result is not None
    assert "s1" in minted
    (row,) = takeover_rows(root)
    assert (row["from_session"], row["to_session"], row["automatic"]) == ("other", "s1", True)
    assert row["liveness_basis"] == "stable-pid" and row["evidence"]["stable_pid"] == str(pid)
    assert "proven dead" in row["reason"] and row["at"]


def test_a_live_driver_is_refused_by_a_default_refire(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=None)
    _stage(root, "other")
    write_live_session(root, "other")
    envelope, result, minted = _drive(root, monkeypatch, "s1")
    text = _refusal(envelope)
    assert result is None and "other" in text and "is live" in text and "takeover" in text and "fresh" in text
    assert minted == [] and takeover_rows(root) == []


def test_a_dead_external_host_driver_is_taken_over_by_default(tmp_path, monkeypatch):
    from coordinator_core.session import liveness

    root = _repo(tmp_path, stamp=None)
    _stage(root, "old-vibe")
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda sid, cwd: (False, "host-gone"))
    envelope, result, minted = _drive(root, monkeypatch, "s1")
    assert envelope is not None or result is not None
    assert "s1" in minted
    (row,) = takeover_rows(root)
    assert (row["from_session"], row["to_session"], row["automatic"]) == ("old-vibe", "s1", True)
    assert row["liveness_basis"] == "host-gone"


def test_a_driver_with_no_local_record_is_refused_as_unproven(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=None)
    _stage(root, "other")
    monkeypatch.setattr(resume_gate, "_boot_epoch", lambda: time.time())
    envelope, _, minted = _drive(root, monkeypatch, "s1")
    text = _refusal(envelope)
    assert "could not be proven dead" in text and "takeover" in text and "fresh" in text
    assert minted == [] and takeover_rows(root) == []


def test_a_driver_whose_only_trace_is_a_transcript_from_before_the_boot_is_taken_over(
    tmp_path, monkeypatch, iso_liveness
):
    root = _repo(tmp_path, stamp=None)
    _stage(root, "other")
    write_transcript(iso_liveness, "other", BOOT - 3600)
    monkeypatch.setattr(resume_gate, "_boot_epoch", lambda: BOOT)
    envelope, result, minted = _drive(root, monkeypatch, "s1")
    assert envelope is not None or result is not None
    (row,) = takeover_rows(root)
    assert row["automatic"] is True and row["liveness_basis"] == "unknown"
    assert row["evidence"]["boot_time"] > row["evidence"]["last_activity"]


@pytest.mark.parametrize("transcript_age_before_boot", [-3600, 30])
def test_a_transcript_from_after_the_boot_or_inside_the_margin_keeps_the_refusal(
    tmp_path, monkeypatch, iso_liveness, transcript_age_before_boot
):
    root = _repo(tmp_path, stamp=None)
    _stage(root, "other")
    write_transcript(iso_liveness, "other", BOOT - transcript_age_before_boot)
    monkeypatch.setattr(resume_gate, "_boot_epoch", lambda: BOOT)
    envelope, _, minted = _drive(root, monkeypatch, "s1")
    assert "could not be proven dead" in _refusal(envelope)
    assert minted == [] and takeover_rows(root) == []


@pytest.mark.parametrize("boot", [None, 0.0])
def test_a_recency_only_record_without_boot_evidence_is_refused(tmp_path, monkeypatch, boot):
    root = _repo(tmp_path, stamp=None)
    _stage(root, "other")
    write_session(root, "other", last_activity="2020-01-01T00:00:00Z")
    monkeypatch.setattr(resume_gate, "_boot_epoch", lambda: boot)
    envelope, _, _ = _drive(root, monkeypatch, "s1")
    assert "could not be proven dead" in _refusal(envelope) and takeover_rows(root) == []


def test_a_recency_only_record_from_before_the_boot_is_taken_over(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=None)
    _stage(root, "other")
    write_session(root, "other", last_activity="2020-01-01T00:00:00Z")
    monkeypatch.setattr(resume_gate, "_boot_epoch", lambda: time.time())
    envelope, result, _ = _drive(root, monkeypatch, "s1")
    assert envelope is not None or result is not None
    (row,) = takeover_rows(root)
    assert row["liveness_basis"] == "recency-window" and row["evidence"]["last_activity"] == "2020-01-01T00:00:00Z"


def test_an_unreadable_boot_time_is_read_as_none_not_a_crash(monkeypatch):
    import builtins

    real = builtins.__import__

    def refuse_psutil(name, *a, **k):
        if name == "psutil":
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", refuse_psutil)
    assert resume_gate._boot_epoch() is None


def test_the_real_boot_time_is_a_past_epoch():
    boot = resume_gate._boot_epoch()
    assert boot is not None and 0 < boot < time.time()


def test_a_live_submitter_of_a_dead_child_keeps_the_refusal(tmp_path):
    root = _repo(tmp_path, stamp=None)
    _stage_with(root, session_id="child", submitter_session_id="sub")
    write_dead_session(root, "child")
    write_live_session(root, "sub")
    with pytest.raises(ResumeRefused) as exc:
        check_resume(root, RUN, "third", None)
    assert exc.value.reason == REFUSE_FOREIGN_DRIVER and "sub" in str(exc.value) and "is live" in str(exc.value)


def test_a_dead_child_and_dead_submitter_are_taken_over_and_both_are_logged(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=None)
    _stage_with(root, session_id="child", submitter_session_id="sub")
    write_dead_session(root, "child")
    write_dead_session(root, "sub")
    _, result, _ = _drive(root, monkeypatch, "third")
    (row,) = takeover_rows(root)
    assert row["from_session"] == "child"
    assert [d["session"] for d in row["other_dead_drivers"]] == ["sub"]


def test_a_session_in_adopted_from_has_lost_the_run_and_does_not_block_a_dead_driver(tmp_path):
    root = _repo(tmp_path, stamp=None)
    _stage_with(root, session_id="child", adopted_from=["old"])
    write_dead_session(root, "child")
    write_live_session(root, "old")
    assert check_resume(root, RUN, "third", None) == "child"


def test_an_explicit_takeover_reason_logs_no_automatic_evidence(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=None)
    _stage(root, "other")
    write_live_session(root, "other")
    _drive(root, monkeypatch, "s1", takeover={"reason": "peer died"})
    (row,) = takeover_rows(root)
    assert row["reason"] == "peer died" and "automatic" not in row and "evidence" not in row
