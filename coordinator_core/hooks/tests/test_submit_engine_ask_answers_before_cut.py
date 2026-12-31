"""`hooks.submit_engine_ask` answers before the warm server cuts the op, with every wait past the emit stalled,
and names the run when, and only when, the call minted one."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.ops.dispatch_emit import minted_run, run_token

pytestmark = pytest.mark.complete

repo = real.repo
RUN_ID = "ask-20261029T200000-e3414a"
_STALL_S = 60.0


def test_the_held_server_cut_equals_the_servers_and_the_reply_is_due_before_it():
    from coordinator_core.warm import server

    assert mod._SERVER_CUT_S == server._SUBMIT_ASK_LANE_BUDGET_SECS
    assert mod._caller_budget_s() * mod._TAIL_SHARE <= mod._SERVER_CUT_S - mod._REPLY_MARGIN_S + 1e-9
    assert mod._caller_budget_s() * mod._ANSWER_SHARE < mod._SERVER_CUT_S - mod._REPLY_MARGIN_S


@pytest.mark.deliberate_wall_clock(reason="no time is left; the wait must be none")
def test_a_wait_with_nothing_left_adds_no_floor():
    token = mod._REPLY_BY.set(time.monotonic() - 1.0)
    release = threading.Event()
    try:
        started = time.monotonic()
        assert mod._quick(lambda: release.wait(_STALL_S), time.monotonic() + 1.0) is None
        assert time.monotonic() - started < 0.04
    finally:
        release.set()
        mod._REPLY_BY.reset(token)


def _stall_everything(monkeypatch, release: threading.Event, minted: threading.Event) -> None:
    """Every spool and log write stalls; every record read stalls once a run is minted."""

    def stalled(*_a, **_k):
        release.wait(_STALL_S)

    for name in ("_append_fail_open_line", "_append_refusal_log", "_spool_envelope", "_refire_fallback_spool",
                 "_write_receipted_script"):
        monkeypatch.setattr(mod, name, stalled)

    def after_mint(owner, name):
        original = getattr(owner, name)

        def read(*a, **k):
            if minted.is_set():
                release.wait(_STALL_S)
            return original(*a, **k)

        monkeypatch.setattr(owner, name, read)

    after_mint(run_token, "minted_at")
    after_mint(run_token, "live_records")
    after_mint(minted_run, "start_args")


def _mint(root: Path, payload: dict, minted: threading.Event) -> None:
    run_token.mint(root, RUN_ID, "state/never.workflow.mjs", session_id=payload["session_id"], marker=True)
    mod._note_minted(RUN_ID)
    minted.set()


@pytest.mark.parametrize("mints", [True, False], ids=["minted", "nothing-minted"])
@pytest.mark.parametrize("shape", ["sizing", "raw", "refire"])
@pytest.mark.deliberate_wall_clock(reason="bounds the reply against the server cut; blocked time burns no CPU")
def test_the_reply_beats_the_server_cut(repo, monkeypatch, shape, mints):
    monkeypatch.delenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", raising=False)
    release, minted = threading.Event(), threading.Event()
    real._put_sizing(repo)
    args = {"ask": "build the thing", "source": "relayed"} if shape == "raw" else {"sizing": real.REL}
    payload = real._payload(repo, args)

    def block(*_a, **_k):
        if mints:
            _mint(repo, payload, minted)
        release.wait(_STALL_S)
        raise RuntimeError("released after the answer")

    if shape == "refire":
        def refire(*a, **k):
            mod._note_resume("ask-20261029T100000-aaaaaa")
            block()

        monkeypatch.setattr(mod, "_resume_route", refire)
    elif shape == "raw":
        # a plain raw ask defers its emit, so the stall is in the work ahead of the reply
        monkeypatch.setattr(mod, "_emit_within_budget", block)
    else:
        monkeypatch.setattr(mod, "_mint_run", block)
    _stall_everything(monkeypatch, release, minted)

    try:
        started = time.monotonic()
        env = mod._handler(payload)
        took = time.monotonic() - started
    finally:
        release.set()

    assert took < mod._SERVER_CUT_S, (took, env)
    assert (RUN_ID in str(env)) is mints, env
    if mints:
        assert "whether a run was minted is unknown" not in str(env)


@pytest.mark.parametrize("fails", [True, False])
def test_detached_emit_notifies_and_keeps_params_only_when_it_fails(tmp_path, monkeypatch, fails):
    from coordinator_core.agent_pipe import notice_ledger
    from coordinator_core.ops.dispatch_emit import detached_emit
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    run_id = "ask-20261223T000000-abcdef"
    sent = []
    monkeypatch.setattr(notice_ledger, "deliver", lambda *a: sent.append(a) or SimpleNamespace(status="delivered", reason=""))
    (tmp_path / ".git").mkdir()
    spill = tmp_path / "defer-params.json"
    spill.write_text(json.dumps({"session_id": "s-1", "emit_kind": "ask"}), encoding="utf-8")

    def run(root, rid, hook_pid, params_file, *, hook_birth=None, workflow_session=None):
        def emit(params, emit_root):
            if fails:
                raise RuntimeError("boom")
            script = emit_root / RUN_DIR_ROOT / f"{rid}.workflow.mjs"
            script.parent.mkdir(parents=True, exist_ok=True)
            script.write_text("x", encoding="utf-8")
            return {}

        return real_run(root, rid, hook_pid, params_file, emit=emit, fire=lambda *a, **k: None)

    real_run = detached_emit.run
    monkeypatch.setattr(detached_emit, "run", run)
    monkeypatch.setattr(detached_emit, "capture_stderr", lambda *a: None)
    monkeypatch.setattr(detached_emit, "install_exit_recorders", lambda *a: None)
    code = detached_emit.main([str(tmp_path), run_id, "0", str(spill)])

    assert code == (1 if fails else 0)
    assert spill.exists() is fails
    if fails:
        assert "emit_kind" not in json.loads(spill.read_text(encoding="utf-8"))
        assert len(sent) == 1
        assert sent[0][2] == "s-1" and run_id in sent[0][3] and '"action":"recompose"' in sent[0][3]
    else:
        assert not sent
