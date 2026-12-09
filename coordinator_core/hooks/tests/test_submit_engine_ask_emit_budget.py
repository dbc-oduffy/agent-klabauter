"""The submit hook's whole emit stays under the 500ms process-time bar on the real `dispatch.emit`."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.ops.dispatch_emit.tests._receipt_check_fake import RECEIPT_MATCH_FAKE_JS as _RECEIPT_FAKE_JS
from coordinator_core.ops.dispatch_emit import run_token

pytestmark = [pytest.mark.cadence]

BAR_S = 0.5
repo = real.repo


def _token_dir(repo_root):
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.engine_record_home import engine_record_dir

    return engine_record_dir(repo_root) / run_token._DIR


def test_listing_scope_lists_each_session_dir_once_and_never_the_parent(tmp_path, monkeypatch):
    from coordinator_core import launch_records, warp_live

    for session in ("sess", "other"):
        Path(launch_records.record_path(str(tmp_path), session, "t1")).write_text("{}", encoding="utf-8")
    calls = []
    real_listdir = warp_live.os.listdir
    monkeypatch.setattr(warp_live.os, "listdir", lambda p: calls.append(p) or real_listdir(p))
    dirs = [str(tmp_path)]
    with warp_live.listing_scope():
        for session in ("sess", "other", "sess"):
            warp_live.LaunchSnapshot(session, dirs)
    assert sorted(calls) == sorted(launch_records.session_dir(str(tmp_path), s) for s in ("sess", "other"))
    assert str(tmp_path) not in calls
    warp_live.LaunchSnapshot("sess", dirs)
    warp_live.LaunchSnapshot("sess", dirs)
    assert len(calls) == 4  # outside a scope every snapshot lists afresh


def test_worker_threads_join_the_open_sizing_memo_scope_and_only_that_scope():
    from coordinator_core.ops.dispatch_emit import sizing_fire

    seen = lambda params, root: sizing_fire._SIZING_MEMO.get() is not None  # noqa: E731
    with sizing_fire.sizing_memo():
        assert mod._emit_within_budget(seen, {}, Path("."), 5.0) is True
    assert mod._emit_within_budget(seen, {}, Path("."), 5.0) is False


def test_two_ask_submission_parses_each_slice_sizing_once_per_rewrite(repo, monkeypatch):
    """Both child emits and the hook's own reads share one parse of a slice sizing (18 parses before the shared scope)."""
    from coordinator_core.ops.dispatch_emit import sizing_fire
    from coordinator_core.hooks.tests import test_submit_engine_ask_two_ask_process_budget as two

    two._seed_turn(repo, monkeypatch)
    mod.evaluate(real._payload(repo, {"asks": two._two_asks()}))  # warm the imports
    parses: list = []

    def counted(text):
        parses.append(text)
        return real_load(text)

    real_load = sizing_fire._yaml_safe_load
    monkeypatch.setattr(sizing_fire, "_yaml_safe_load", counted)
    env = mod.evaluate(real._payload(repo, {"asks": two._two_asks()}))
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert len(parses) <= 4, len(parses)


def _overrun(repo, monkeypatch, mint: bool):
    import threading

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_STAGE_FILE

    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "1.0")
    release = threading.Event()

    def emit(params, root):
        if mint:  # token first, naming the submitting session, then the run dir: the real emit's order
            run_token.mint(root, "ask-20261029T200000-e3414a", "scratch/warp/ask-20261029T200000-e3414a.workflow.mjs",
                           session_id=params.get("session_id") or None)
            d = root / RECORD_DIR_ROOT / "ask-20261029T200000-e3414a"
            d.mkdir(parents=True)
            (d / RUN_STAGE_FILE).write_text('{"stage": "minted"}', encoding="utf-8")
        release.wait(30)
        return {}

    try:
        return mod.evaluate(real._payload(repo, {"ask": "build the thing", "source": "relayed"}), emit=emit)
    finally:
        release.set()


def test_overrun_with_no_run_minted_is_taken_as_a_deferred_emit(repo, monkeypatch):
    env = _overrun(repo, monkeypatch, mint=False)
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", env
    script = Path(hso["updatedInput"]["scriptPath"])
    text = script.read_text(encoding="utf-8")
    params_file = Path(json.loads(re.search(r"^const PARAMS_FILE = (.*);$", text, re.M).group(1)))
    assert script.parent == repo / "scratch" / "warp" and "dispatch.emit" in text
    assert "build the thing" in params_file.read_text(encoding="utf-8")
    assert script.stem.split(".")[0] in hso["additionalContext"] and "Do not re-submit" in hso["additionalContext"]
    assert "nothing was taken" not in str(env)


def test_overrun_after_a_run_was_minted_starts_it_and_names_it(repo, monkeypatch):
    # A minted run is started, never denied: a deny here orphaned the run it had just minted.
    env = _overrun(repo, monkeypatch, mint=True)
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", env
    assert "ask-20261029T200000-e3414a" in json.dumps(env)
    assert "Do not re-submit" in json.dumps(env)


def test_premint_overrun_before_the_record_write_mints_the_chosen_id_and_defers(repo, monkeypatch):
    """An unminted premint overrun is taken: the deferred emit adopts the chosen id (inline or via its params file)."""
    import re
    import threading

    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "1.0")
    release = threading.Event()
    monkeypatch.setattr(mod, "_premint_marker", lambda params, root, run_id=None: release.wait(30))
    try:
        env = mod.evaluate(real._payload(repo, {"ask": "build the thing", "source": "relayed"}))
    finally:
        release.set()
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", env
    found = re.search(r"\bask-\d{8}T\d{6}-[0-9a-f]{6}\b", hso["additionalContext"])
    assert found and "nothing was taken" not in str(env), env
    text = Path(hso["updatedInput"]["scriptPath"]).read_text(encoding="utf-8")
    params_file = re.search(r'^const PARAMS_FILE = "(.*)";$', text, re.MULTILINE)
    if params_file and params_file.group(1):
        text += Path(params_file.group(1)).read_text(encoding="utf-8")
    assert found.group(0) in text  # the deferred emit adopts the chosen id


def test_premint_marker_oserror_retracts_the_deferred_id_before_an_overrun(repo, monkeypatch):
    """A marker that never published leaves no chosen id to defer: the overrun answer must not name it."""
    import threading

    from coordinator_core.ops.dispatch_emit import run_token as rt

    chosen = "ask-20261118T190000-abcdef"
    monkeypatch.setattr(rt, "new_ask_run_id", lambda: chosen)
    monkeypatch.setattr(mod, "_premint_marker", lambda params, root, run_id=None: (_ for _ in ()).throw(OSError("no git dir")))
    release = threading.Event()
    monkeypatch.setattr(mod, "_default_emit", lambda params, root: release.wait(30) and {})
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "1.0")
    try:
        env = mod.evaluate(real._payload(repo, {"ask": "build the thing", "source": "relayed"}))
    finally:
        release.set()
    assert chosen not in json.dumps(env), env


_MAX_TOKEN_DIR_SCANS = 6
_HALTED_SIZING = "state/sizings/2026-10-01-gate.yaml"
_HALTED_RUN = "warp-2026-10-01-gate-20261027T142436-989a2d"


def _halted_refire_overrun(repo, monkeypatch, payload_args):
    """A refire of a halted sizing whose hook outruns its budget after the run's own stage file is touched."""
    import threading

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_STAGE_FILE
    from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker

    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "1.0")
    rd = repo / RECORD_DIR_ROOT / _HALTED_RUN
    write_halt_marker(rd, halted="refusal", sizing_rel=_HALTED_SIZING)
    run_token.mint(repo, _HALTED_RUN, f"scratch/warp/{_HALTED_RUN}.workflow.mjs", session_id=os.environ["COORDINATOR_SESSION_ID"], sizing_rel=_HALTED_SIZING)
    release = threading.Event()

    def slow_persist(root, run_id, brief):
        (root / RECORD_DIR_ROOT / run_id / RUN_STAGE_FILE).write_text('{"stage": "halted"}', encoding="utf-8")
        release.wait(30)

    monkeypatch.setattr(mod, "_persist_em_context", slow_persist)
    try:
        return mod.evaluate({**real._payload(repo, payload_args), "session_id": os.environ["COORDINATOR_SESSION_ID"]})
    finally:
        release.set()


def test_overran_refire_of_a_halted_run_refuses_to_resubmit_and_is_never_a_minted_start_or_a_spool(repo, monkeypatch):
    """A halted run's refire that outruns the budget is refused naming the run: a spooled copy would drain into a second launch."""
    def no_spool(payload, root, reason):
        raise AssertionError("the overran refire must not spool its ask")

    monkeypatch.setattr(mod, "_spool_envelope", no_spool)
    env = _halted_refire_overrun(repo, monkeypatch, {"sizing": _HALTED_SIZING})
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny", env
    reason = hso["permissionDecisionReason"]
    assert f"The refire of run {_HALTED_RUN} outran the hook budget" in reason
    assert "updatedInput" not in hso and mod._MINTED_OP not in json.dumps(env)


def test_overran_minted_start_of_a_run_that_is_not_the_refired_one_is_unchanged(repo, monkeypatch):
    """The resume answer is only for the run the call resolved to refire: any other minted run still starts through the op."""
    call = {**_bare_call(), "resume": _HALTED_RUN}
    env = mod._minted_start_envelope(repo, ["ask-20261029T200000-e3414a"], time.monotonic() + 1.0, call)
    assert mod._MINTED_OP in Path(env["hookSpecificOutput"]["updatedInput"]["scriptPath"]).read_text(encoding="utf-8")


def _bare_call():
    return {"t0": time.monotonic(), "wall0": time.time(), "roots": [], "minted": [], "gate": run_token.WriteGate(),
            "gates": [], "session": None, "payload": {"ask": "x"}}


@pytest.mark.deliberate_wall_clock(reason="refusing inside the grace deadline while a write stalls is the behaviour under test")
def test_overrun_with_a_stalled_spool_write_refuses_as_unknown_within_the_grace(monkeypatch):
    import threading

    release = threading.Event()
    monkeypatch.setattr(mod, "_spool_envelope", lambda payload, root, reason: release.wait(30))
    monkeypatch.setattr(mod, "_ENVELOPE_GRACE_S", 0.05)
    monkeypatch.setattr(mod, "_log_fail_open", lambda *a, **k: None)
    start = time.monotonic()
    try:
        env = mod._answer_overran(_bare_call())
    finally:
        release.set()
    assert time.monotonic() - start < 1.0
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny" and "whether the ask was spooled is unknown" in hso["permissionDecisionReason"]


def test_overrun_with_a_premint_answers_the_chosen_id_and_a_deferred_script(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "_log_fail_open", lambda *a, **k: None)
    chosen = "ask-20261118T190000-abcdef"
    call = _bare_call()
    call["premint"] = (tmp_path, {"ask": "x"}, chosen)
    env = mod._answer_overran(call)
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", env
    assert chosen in hso["permissionDecisionReason"]
    text = Path(hso["updatedInput"]["scriptPath"]).read_text(encoding="utf-8")
    params_file = re.search(r'^const PARAMS_FILE = "(.*)";$', text, re.MULTILINE)
    if params_file and params_file.group(1):
        text += Path(params_file.group(1)).read_text(encoding="utf-8")
    assert chosen in text


@pytest.mark.deliberate_wall_clock(reason="refusing inside the grace deadline while a write stalls is the behaviour under test")
def test_overrun_with_a_premint_and_a_stalled_script_write_refuses_within_the_grace(tmp_path, monkeypatch):
    import threading

    release = threading.Event()
    monkeypatch.setattr(mod, "_premint_deferred_envelope", lambda root, params, run_id: release.wait(30))
    monkeypatch.setattr(mod, "_ENVELOPE_GRACE_S", 0.05)
    monkeypatch.setattr(mod, "_log_fail_open", lambda *a, **k: None)
    call = _bare_call()
    call["premint"] = (tmp_path, {"ask": "x"}, "ask-20261118T190000-abcdef")
    start = time.monotonic()
    try:
        env = mod._answer_overran(call)
    finally:
        release.set()
    assert time.monotonic() - start < 1.0
    assert env["hookSpecificOutput"]["permissionDecision"] == "deny", env


def test_overrun_with_a_landed_spool_write_still_answers_the_spool_envelope(monkeypatch):
    spooled = {"hookSpecificOutput": {"permissionDecision": "allow"}}
    monkeypatch.setattr(mod, "_spool_envelope", lambda payload, root, reason: spooled)
    monkeypatch.setattr(mod, "_log_fail_open", lambda *a, **k: None)
    assert mod._answer_overran(_bare_call()) is spooled


@pytest.mark.deliberate_wall_clock(reason="the join deadline a stalled log write cannot hold past is the behaviour under test")
def test_fail_open_log_write_that_stalls_is_left_on_its_thread_past_the_join(monkeypatch):
    import threading

    release = threading.Event()
    monkeypatch.setattr(mod, "_append_fail_open_line", lambda cause, call: release.wait(30))
    monkeypatch.setattr(mod, "_FAIL_OPEN_LOG_JOIN_S", 0.05)
    start = time.monotonic()
    try:
        assert mod._log_fail_open("stalled disk") is None
        assert time.monotonic() - start < 1.0
    finally:
        release.set()


@pytest.mark.deliberate_wall_clock(reason="the deadline a stalled refusal-log write cannot hold past is the behaviour under test")
def test_refusal_log_write_that_stalls_leaves_the_deny_unchanged_within_its_deadline(monkeypatch):
    import threading

    release = threading.Event()
    monkeypatch.setattr(mod, "_append_refusal_log", lambda payload, full: release.wait(30))
    reason = "x" * 600
    env = {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": reason}}
    start = time.monotonic()
    try:
        out = mod._durable_refusal({"cwd": "."}, env, time.monotonic() + 0.1)
    finally:
        release.set()
    assert time.monotonic() - start < 1.0
    assert out["hookSpecificOutput"]["permissionDecisionReason"] == reason


def _stall_record_write(monkeypatch):
    """Stall the run record's temp-file creation until released; `done` is set when the stalled write returns."""
    import tempfile
    import threading

    from coordinator_core.ops.dispatch_emit import run_token

    release, entered, done = threading.Event(), threading.Event(), threading.Event()
    real_mkstemp = tempfile.mkstemp

    def stalled(*args, **kwargs):
        if str(kwargs.get("prefix", "")).startswith(".mint."):
            entered.set()
            release.wait(30)
        return real_mkstemp(*args, **kwargs)

    real_publish = run_token._publish_record

    def publish(path, text, **kwargs):
        try:
            real_publish(path, text, **kwargs)
        finally:
            done.set()

    monkeypatch.setattr(run_token.tempfile, "mkstemp", stalled)
    monkeypatch.setattr(run_token, "_publish_record", publish)
    return release, entered, done


def test_stalled_record_write_refuses_naming_the_disk_and_leaves_no_late_run(repo, monkeypatch):
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "2.5")
    release, entered, done = _stall_record_write(monkeypatch)
    try:
        env = mod.evaluate(real._payload(repo, {"ask": "build the thing", "source": "relayed"}))
        assert entered.is_set()
    finally:
        release.set()
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny", env
    reason = hso["permissionDecisionReason"]
    assert "disk is stalled" in reason and "re-submitting is safe" in reason
    assert done.wait(10)  # the stalled write has now returned
    token_dir = _token_dir(repo)
    assert not list(token_dir.glob("*.json")) and not list(token_dir.glob(".mint.*"))
    assert not list((repo / "scratch" / "warp").glob("defer-*"))  # no deferred emit onto the stalled disk


def test_default_ask_answers_with_a_run_id_before_any_bulk_io_on_a_slow_disk(repo):
    import re

    from coordinator_core.benchmarks.submit_slow_disk_profile import Charger

    charger = Charger(repo, 0.5)
    with charger.active():
        start = time.process_time()
        env = mod.evaluate(real._payload(repo, {"ask": "build the thing", "source": "relayed"}))
        spent_ms = (time.process_time() - start) * 1000.0
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", env
    found = re.search(r"\bask-\d{8}T\d{6}-[0-9a-f]{6}\b", hso["additionalContext"])
    assert found, hso["additionalContext"]
    assert charger.waited_ms + spent_ms < 0.8 * mod._caller_budget_s() * 1000.0, charger.report()
    token_dirs = ".git/coordinator-warp-run-tokens"
    scans = [s for s in charger.report() if s["bulk"]]
    assert all(s["path"].startswith(token_dirs) for s in scans), charger.report()
    assert sum(s["count"] for s in scans) <= _MAX_TOKEN_DIR_SCANS, charger.report()
    assert (_token_dir(repo) / f"{found.group(0)}.json").is_file()
    assert not (repo / "scratch" / "warp" / found.group(0)).exists()  # the prompts are the run's own emit, later


@pytest.mark.spawns_process
def test_dead_temp_sweep_is_skipped_inside_the_hook_budget_and_runs_outside_it(tmp_path):
    import subprocess
    import sys

    from coordinator_core import atomic_replace

    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    dead = tmp_path / f".atomic-write.out.txt.{p.pid}.abc123"
    dead.write_bytes(b"leftover")
    atomic_replace._last_sweep.clear()
    token = mod._BUDGET_VAR.set([1.0])
    try:
        atomic_replace.atomic_write_bytes(tmp_path / "out.txt", b"in-hook")
    finally:
        mod._BUDGET_VAR.reset(token)
    assert dead.exists() and (tmp_path / "out.txt").read_bytes() == b"in-hook"
    atomic_replace.atomic_write_bytes(tmp_path / "out.txt", b"outside")
    assert not dead.exists() and (tmp_path / "out.txt").read_bytes() == b"outside"


def test_unwritable_deferred_script_refuses_and_drops_the_minted_marker(repo, monkeypatch):
    def fail(root, params):
        raise OSError("disk full")

    monkeypatch.setattr(mod, "_write_deferred_script", fail)
    env = mod.evaluate(real._payload(repo, {"ask": "build the thing", "source": "relayed"}))
    assert env["hookSpecificOutput"]["permissionDecision"] == "deny", env
    token_dir = _token_dir(repo)
    assert not list(token_dir.glob("ask-*.json"))


def test_deferred_emit_adopts_the_minted_run_id_and_refuses_another_shape(repo):
    rid = "ask-20261031T120000-abcdef"
    params = {"ask": "build the thing", "ask_source": "relayed", "session_id": "", "preminted_run_id": rid}
    result = mod._default_emit(params, repo)
    assert result["run_id"] == rid and Path(result["path"]).name == f"{rid}.workflow.mjs"
    with pytest.raises(ValueError, match="preminted_run_id"):
        mod._default_emit({**params, "ask": "build another thing", "preminted_run_id": "ask-../escape"}, repo)


def test_ask_with_a_brief_file_keeps_its_synchronous_emit(repo):
    (repo / "brief.md").write_text("BRIEF-FILE", encoding="utf-8")
    env = mod.evaluate(real._payload(repo, {"ask": "build the thing", "source": "relayed", "brief_file": "brief.md"}))
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert not list((repo / "scratch" / "warp").glob("defer-*"))


def test_non_stalled_emit_mints_its_record(repo, monkeypatch):
    real._put_sizing(repo)
    env = mod.evaluate(real._payload(repo, {"sizing": real.REL}))
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert list(_token_dir(repo).glob("*.json"))


def _fan_children():
    from coordinator_core.ops.dispatch_emit.fan_launcher import LaunchChild

    return [
        LaunchChild(run_id=f"ask-r{i}", sizing_rel=f"state/sizings/ask-r{i}.yaml",
                    emit_params={"ask": True, "sizing_path": f"state/sizings/ask-r{i}.yaml", "reserved_run_id": f"ask-r{i}"})
        for i in (1, 2)
    ]


def test_fan_overrun_children_are_deferred_into_the_launcher_not_refused(tmp_path, monkeypatch):
    import json
    import threading

    release = threading.Event()
    monkeypatch.setattr(mod, "_default_emit", lambda params, root: release.wait(5) and {})
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "0.25")
    try:
        launcher = mod._default_launch(tmp_path, "ask-parent", _fan_children(), None)
    finally:
        release.set()
    text = launcher.read_text(encoding="utf-8")
    emitted = json.loads(text.split("const EMITTED = ", 1)[1].split(";\n", 1)[0])
    for child, reply in zip(_fan_children(), emitted):
        assert "error" not in reply and reply["run_id"] == child.run_id, reply
        body = (tmp_path / reply["path"]).read_text(encoding="utf-8")
        params_file = Path(json.loads(re.search(r"^const PARAMS_FILE = (.*);$", body, re.M).group(1)))
        assert reply["path"].startswith("scratch/warp/defer-") and "dispatch.emit" in body
        assert child.run_id in params_file.read_text(encoding="utf-8")


def test_fan_overrun_after_a_run_was_minted_still_names_the_error_for_that_child(repo, monkeypatch):
    # The launcher child emits and starts each run: the hook never consults the emit, so no run is minted
    # on its thread and each child is named by its own reserved id with the deferral note.
    import json

    called = []
    monkeypatch.setattr(mod, "_default_emit", lambda params, root: called.append(params) or {})
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "0.25")
    launcher = mod._default_launch(repo, "ask-parent", _fan_children(), "sess-fan")
    emitted = json.loads(launcher.read_text(encoding="utf-8").split("const EMITTED = ", 1)[1].split(";\n", 1)[0])
    assert called == []
    assert [e["run_id"] for e in emitted] == ["ask-r1", "ask-r2"]
    assert all(e["path"].startswith("scratch/warp/defer-") and "Not emitted in the hook" in e["deferred"] for e in emitted)


def test_sizing_submission_emit_process_time_is_under_the_bar(repo):
    real._put_sizing(repo)
    payload = real._payload(repo, {"sizing": real.REL})
    mod.evaluate(payload)  # warm the imports; the bar is the steady-state emit
    (run_dir,) = real._run_dirs(repo)
    for p in sorted(run_dir.rglob("*"), reverse=True):
        p.unlink() if p.is_file() else p.rmdir()
    run_dir.rmdir()

    start = time.process_time()
    env = mod.evaluate(payload)
    spent = time.process_time() - start

    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert spent < BAR_S, f"submit hook emit took {spent:.3f}s process time (bar {BAR_S}s)"


def test_default_ask_with_em_context_mints_its_run_in_hook_under_the_bar(repo):
    """The 7b0ba7 shape (raw relayed ask plus em_context, default args) is accepted under the bar with its run minted in-hook; the bulk emit runs in the background run."""
    payload = real._payload(repo, {
        "ask": "build the thing", "source": "relayed",
        "em_context": "EM context (not the PM's words):\nEngine friction: the emit outran the hook budget.\n",
    })
    mod.evaluate(payload)  # warm the imports; the bar is the steady-state emit

    start = time.process_time()
    env = mod.evaluate(payload)
    spent = time.process_time() - start

    hso = env["hookSpecificOutput"]
    reason = hso["permissionDecisionReason"]
    assert hso["permissionDecision"] == "allow", env
    assert spent < BAR_S, f"submit hook emit took {spent:.3f}s process time (bar {BAR_S}s)"
    assert "emit overrun" not in reason, reason
    found = re.search(r"ask-\d{8}T\d{6}-[0-9a-f]{6}", reason)
    assert found, reason
    assert (_token_dir(repo) / f"{found.group(0)}.json").is_file()


def _hoist_states(monkeypatch, replies):
    from coordinator_core.ops.dispatch_emit import op, prompt_fragments

    seen = []

    def fake(params, root):
        seen.append(prompt_fragments.HOIST_ENABLED)
        reply = replies[len(seen) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(op, "_dispatch_emit", fake)
    return seen


def test_over_cap_script_is_re_emitted_hoisted(monkeypatch, tmp_path):
    over = {"ok": False, "findings": ["composed ask script is over the Workflow runner's 100-byte cap: 200 bytes"]}
    seen = _hoist_states(monkeypatch, [over, {"path": "x.js"}])
    assert mod._default_emit({}, tmp_path) == {"path": "x.js"}
    assert seen == [False, True]


def test_over_cap_raise_is_re_emitted_hoisted(monkeypatch, tmp_path):
    seen = _hoist_states(monkeypatch, [ValueError("script is over the Workflow runner's 100-byte cap"), {"path": "x.js"}])
    assert mod._default_emit({}, tmp_path) == {"path": "x.js"}
    assert seen == [False, True]


def test_under_cap_and_other_errors_are_not_re_emitted(monkeypatch, tmp_path):
    seen = _hoist_states(monkeypatch, [{"path": "x.js"}])
    assert mod._default_emit({}, tmp_path) == {"path": "x.js"}
    assert seen == [False]
    seen = _hoist_states(monkeypatch, [ValueError("boom")])
    with pytest.raises(ValueError):
        mod._default_emit({}, tmp_path)
    assert seen == [False]


def test_deferred_script_carries_target_root_for_the_repo_unkeyed_cli(tmp_path):
    # The relay runs dispatch.emit over the CLI, which has no repo key: without target_root a raw ask refuses.
    import json
    import re

    script = mod._write_deferred_script(tmp_path, {"ask": "build the thing", "session_id": ""})
    params_file = Path(json.loads(re.search(r"^const PARAMS_FILE = (.*);$", script.read_text(encoding="utf-8"), re.M).group(1)))
    assert json.loads(params_file.read_text(encoding="utf-8"))["target_root"] == tmp_path.as_posix()


_NODE_HARNESS = """
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8').replace(/^export const meta[^\\n]*\\n/, '');
const cfg = JSON.parse(process.argv[3]);
const calls = [];
const agent = async (prompt, opts) => {
  calls.push({ agent: prompt });
  return _withRelayArgv(prompt, _withReceipt(cfg.replies.shift()));
};
const workflow = async (o) => { calls.push({ workflow: o }); return cfg.results.shift(); };
const run = new (Object.getPrototypeOf(async function () {}).constructor)('agent', 'workflow', src);
run(agent, workflow).then((out) => console.log(JSON.stringify({ out, calls })));
"""
_RELAY_ARGV_FAKE_JS = r"""
function _withRelayArgv(prompt, reply) {
  if (reply === null || typeof reply !== 'object' || reply.relay_argv || (typeof reply.error === 'string' && reply.error !== '')) return reply;
  const f = /--params-file "([^"]+)"/.exec(prompt);
  if (f) return Object.assign({}, reply, { relay_argv: { verdict: 'MATCH', params_file: f[1] } });
  const s = /"params_sha256":"([0-9a-f]{64})"/.exec(prompt);
  return s ? Object.assign({}, reply, { relay_argv: { verdict: 'MATCH', params_sha256: s[1] } }) : reply;
}
"""
_NODE_HARNESS = _RECEIPT_FAKE_JS + _RELAY_ARGV_FAKE_JS + _NODE_HARNESS


def _run_deferred(tmp_path, params, replies, results):
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = mod._write_deferred_script(tmp_path, params)
    harness = tmp_path / "harness.js"
    harness.write_text(_NODE_HARNESS, encoding="utf-8")
    proc = subprocess.run(
        [node, str(harness), str(script), json.dumps({"replies": replies, "results": results})],
        capture_output=True, text=True, timeout=30, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(proc.stdout)


def _reply(path="scratch/warp/ask-1.workflow.mjs", run_id="ask-1"):
    return {"path": path, "run_id": run_id, "fire_args": {}}


def test_default_deferred_script_emits_the_ask_as_a_launcher_child(tmp_path):
    import json
    import re

    script = mod._write_deferred_script(tmp_path, {"ask": "build the thing", "session_id": ""})
    params_file = Path(json.loads(re.search(r"^const PARAMS_FILE = (.*);$", script.read_text(encoding="utf-8"), re.M).group(1)))
    assert json.loads(params_file.read_text(encoding="utf-8"))["launcher_child"] is True


@pytest.mark.spawns_process
def test_default_deferred_script_hops_the_chain_at_depth_one(tmp_path):
    import json
    import re

    handoff = {"chain": {"ask": "do it", "sizing_path": "state/sizings/s.yaml"}, "run_id": "ask-1"}
    got = _run_deferred(
        tmp_path, {"ask": "build the thing", "session_id": ""},
        replies=[_reply(), _reply("scratch/warp/chain-2.workflow.mjs", "chain-2")],
        results=[handoff, {"done": True}],
    )
    starts = [c["workflow"]["scriptPath"] for c in got["calls"] if "workflow" in c]
    assert [Path(s).name for s in starts] == ["ask-1.workflow.mjs", "chain-2.workflow.mjs"]
    chain_emit = [c["agent"] for c in got["calls"] if "agent" in c][1]
    params_files = [f for f in (tmp_path / "scratch" / "warp").glob("defer-params-*.json") if not f.name.endswith(".headless.json")]
    assert len(params_files) == 1
    carry_id = json.loads(params_files[0].read_text(encoding="utf-8"))["_bind_chain_carry"]
    assert re.fullmatch(r"defer-[0-9a-f]{12}", carry_id)
    assert f'"_chain_carry":{{"id":"{carry_id}","owner":"ask-1"' in chain_emit and "launcher_child" not in chain_emit
    assert got["out"] == {"done": True, "chained_from": "ask-1"}


@pytest.mark.spawns_process
def test_default_deferred_script_returns_a_plain_result_without_a_hop(tmp_path):
    got = _run_deferred(tmp_path, {"ask": "x", "session_id": ""}, replies=[_reply()], results=[{"done": 1}])
    assert got["out"] == {"done": 1}
    assert len([c for c in got["calls"] if "workflow" in c]) == 1


@pytest.mark.spawns_process
def test_a_third_hand_off_from_the_chained_runs_fails_the_hop(tmp_path):
    handoff = {"chain": {"ask": "do it"}}
    got = _run_deferred(
        tmp_path, {"ask": "x", "session_id": ""},
        replies=[_reply(), _reply("scratch/warp/chain-2.workflow.mjs", "chain-2"), _reply("scratch/warp/chain-3.workflow.mjs", "chain-3")],
        results=[handoff, handoff, handoff],
    )
    assert got["out"]["status"] == "failed" and "third hand-off" in got["out"]["error"]
    assert len([c for c in got["calls"] if "workflow" in c]) == 3


@pytest.mark.spawns_process
def test_a_second_hand_off_names_the_chained_run_as_its_parent_and_is_started(tmp_path):
    handoff = {"chain": {"ask": True, "sizing_path": "state/sizings/s.yaml"}}
    got = _run_deferred(
        tmp_path, {"ask": "x", "session_id": ""},
        replies=[_reply(), _reply("scratch/warp/chain-2.workflow.mjs", "chain-2"), _reply("scratch/warp/chain-3.workflow.mjs", "chain-3")],
        results=[handoff, handoff, {"done": True}],
    )
    starts = [Path(c["workflow"]["scriptPath"]).name for c in got["calls"] if "workflow" in c]
    assert starts == ["ask-1.workflow.mjs", "chain-2.workflow.mjs", "chain-3.workflow.mjs"]
    emits = [c["agent"] for c in got["calls"] if "agent" in c]
    assert '"run_json_parent":"ask-1"' in emits[1]
    assert '"run_json_parent":"chain-2"' in emits[2] and '"run_json_parent":"ask-1"' not in emits[2]
    assert got["out"] == {"done": True, "chained_from": "ask-1"}


@pytest.mark.spawns_process
def test_a_second_hand_off_naming_an_already_started_run_is_refused(tmp_path):
    handoff = {"chain": {"ask": "do it", "sizing_path": "state/sizings/s.yaml"}}
    got = _run_deferred(
        tmp_path, {"ask": "x", "session_id": ""},
        replies=[_reply(), _reply("scratch/warp/chain-2.workflow.mjs", "chain-2"), _reply("scratch/warp/chain-2.workflow.mjs", "chain-2")],
        results=[handoff, handoff],
    )
    assert got["out"]["status"] == "failed" and "not a fresh run id" in got["out"]["error"]
    assert len([c for c in got["calls"] if "workflow" in c]) == 2


@pytest.mark.spawns_process
@pytest.mark.parametrize("blank", ["","   ", '""', "''", ' "" '])
@pytest.mark.parametrize("child", [False, True])
def test_blank_reply_path_is_emit_refused_without_starting_a_workflow(tmp_path, blank, child):
    params = {"ask": "x", "session_id": ""}
    if child:
        params["launcher_child"] = True
    got = _run_deferred(tmp_path, params, replies=[_reply(path=blank)], results=[])
    assert got["out"]["status"] == "emit_refused"
    assert not [c for c in got["calls"] if "workflow" in c]


@pytest.mark.spawns_process
def test_launcher_child_deferred_script_still_hands_the_emit_back(tmp_path):
    got = _run_deferred(tmp_path, {"ask": "x", "session_id": "", "launcher_child": True}, replies=[_reply()], results=[])
    assert got["out"]["deferred_emit_pending"]["run_id"] == "ask-1"
    assert not [c for c in got["calls"] if "workflow" in c]


def test_sizing_refire_of_a_halted_run_emits_inside_the_bar_through_the_default_hook(tmp_path):
    """The default `evaluate` of a `{sizing}` refire of a halted run (stranded claim, multi-row plan) mints a
    fresh run and emits synchronously: neither the cold nor the warm call outruns the bar, none is deferred."""
    from coordinator_core.benchmarks import fixture_settings_home
    from coordinator_core.benchmarks import submit_engine_ask_process_budget as bench

    root = tmp_path / "repo"
    root.mkdir()
    bench.build_fixture(root)
    with fixture_settings_home(tmp_path):
        res = bench.measure_shape(root, bench.HALTED_SHAPE, runs=1)
    assert res["decision"] == "allow", res["reason"]
    assert res["envelope"] == bench.ENVELOPE_SYNCHRONOUS, res["reason"]
    assert bench.HALTED_RUN not in res["reason"] and "emitted" in res["reason"], res["reason"]
    assert res["reached_emit_or_launch"] and "emit" in res["phases_ms"]
    assert max(res["cold_process_ms"], res["warm_process_ms"]) < BAR_S * 1000.0, res
    assert res["spawns"] == 0, res["spawn_argv"]
