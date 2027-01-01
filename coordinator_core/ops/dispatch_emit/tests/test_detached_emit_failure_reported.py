"""Every failed detached emit tells the submitting session once, naming a resume call that yields the same run's script."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.agent_pipe import notice_ledger
from coordinator_core.hooks.submit_engine_ask import _default_emit
from coordinator_core.ops.dispatch_emit import detached_emit, halted_run, minted_run, op, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, RUN_STAGE_FILE, record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _SIZING_REL, _write_sizing
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _PLUGIN_ROOT

RUN = "ask-20261223T000000-abcdef"
SIZING = "state/sizings/2026-12/x-9929be.yaml"


@pytest.fixture
def root(tmp_path):
    (tmp_path / ".git").mkdir()
    record_dir(tmp_path, RUN).mkdir(parents=True)
    _stage(tmp_path, {"stage": "minted"})
    return tmp_path


@pytest.fixture
def sent(monkeypatch):
    out: list = []

    def deliver(subject, from_identity, target, text):
        out.append(SimpleNamespace(subject=subject, target=target, text=text))
        return SimpleNamespace(status="delivered", reason="")

    monkeypatch.setattr(notice_ledger, "deliver", deliver)
    return out


def _stage(root: Path, body: dict) -> None:
    (record_dir(root, RUN) / RUN_STAGE_FILE).write_text(json.dumps(body), encoding="utf-8")


def _script_path(root: Path) -> Path:
    return root / RUN_DIR_ROOT / f"{RUN}{minted_run.RUN_SCRIPT_SUFFIX}"


def _write_script(root: Path, text: str = "// script\n") -> None:
    path = _script_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _spill(root: Path, name: str = "defer-params-aaaaaaaaaaaa.json", text: str | None = None) -> Path:
    path = root / "scratch" / "warp" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"ask": "x", "session_id": "s-1", "preminted_run_id": RUN, "target_root": root.as_posix(), "emit_kind": "first-submit"}
    path.write_text(json.dumps(body) if text is None else text, encoding="utf-8")
    return path


def _raising(_params, _root):
    raise RuntimeError("boom")


def _good(_params, root):
    _write_script(root)
    return {"run_id": RUN}


def _run(root, params, emit=_raising, **kw):
    kw.setdefault("fire", lambda *a, **k: None)
    return detached_emit.run(root, RUN, 0, params, emit=emit, poll_s=0.01, **kw)


def _resume_by_recompose(root: Path, monkeypatch, text: str) -> None:
    """Run the recompose call the notice printed, with the emit itself now healthy."""
    printed = json.loads(shlex.split(text[text.index("coordinator-invoke") :])[2])
    assert printed == {"run_id": RUN, "action": "recompose"}

    def healthy(params, repo_root=None, **_kw):
        assert "emit_kind" not in params
        _write_script(Path(repo_root))
        return {"run_id": params["preminted_run_id"], "path": str(_script_path(Path(repo_root)))}

    monkeypatch.setattr(op, "_dispatch_emit", healthy)
    out = minted_run._handler(printed, root)
    assert out["ok"], out
    assert _script_path(root).is_file()


@pytest.mark.parametrize(
    "emit, cause",
    [
        (_raising, "RuntimeError: boom"),
        (lambda p, r: {"error": "gate refused"}, "gate refused"),
        (lambda p, r: {"run_id": RUN}, "without writing the run script"),
    ],
)
def test_a_failed_emit_sends_one_notice_whose_recompose_writes_the_script(root, sent, monkeypatch, emit, cause):
    assert _run(root, _spill(root), emit) == 1
    assert len(sent) == 1
    assert sent[0].target == "s-1" and RUN in sent[0].text and cause in sent[0].text
    _resume_by_recompose(root, monkeypatch, sent[0].text)


def test_a_second_attempt_failing_the_same_way_is_told_again(root, sent):
    assert _run(root, _spill(root, "defer-params-111111111111.json")) == 1
    assert _run(root, _spill(root, "defer-params-222222222222.json")) == 1
    assert len(sent) == 2 and sent[0].subject != sent[1].subject


def test_the_hook_exit_timeout_is_told_and_resumable(root, sent, monkeypatch):
    run_token.mint(root, RUN, f"{RUN_DIR_ROOT}/{RUN}{minted_run.RUN_SCRIPT_SUFFIX}", session_id="s-1", sizing_rel=None)
    params = _spill(root)
    assert detached_emit.run(root, RUN, os.getpid(), params, emit=_raising, wait_cap_s=0.05, poll_s=0.01) == 1
    assert len(sent) == 1 and "still held the emit" in sent[0].text
    _resume_by_recompose(root, monkeypatch, sent[0].text)


def test_an_unclaimable_record_is_told(root, sent, monkeypatch):
    monkeypatch.setattr(minted_run, "_read_emit_record", lambda path: None)
    assert _run(root, _spill(root)) == 1
    assert len(sent) == 1 and "could not be claimed" in sent[0].text
    assert '"action":"recompose"' in sent[0].text


def test_a_capped_live_holder_is_told_once(root, sent):
    holder = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    try:
        path = minted_run._emit_record_path(root, RUN)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": holder.pid, "run_id": RUN, "token": "t"}), encoding="utf-8")
        assert _run(root, _spill(root), live_holder_cap_s=0.05) == 1
    finally:
        holder.kill()
        holder.wait()
    assert len(sent) == 1 and "another emitter still holds it" in sent[0].text


def test_a_holder_changed_twice_is_told_once(root, sent, monkeypatch):
    monkeypatch.setattr(minted_run, "_read_emit_record", lambda path: {"pid": -1})
    monkeypatch.setattr(detached_emit, "_await_live_holder", lambda *a: "gone")
    assert _run(root, _spill(root)) == 1
    assert len(sent) == 1 and "changed holders twice" in sent[0].text


@pytest.mark.parametrize("body", ["{not json", "[1]"])
def test_unusable_params_name_the_sizing_resubmission(root, sent, monkeypatch, body):
    run_token.mint(root, RUN, f"{RUN_DIR_ROOT}/{RUN}{minted_run.RUN_SCRIPT_SUFFIX}", session_id="s-1", sizing_rel=SIZING)
    assert _run(root, _spill(root, text=body)) == 1
    assert len(sent) == 1 and "recompose" not in sent[0].text
    words = shlex.split(sent[0].text[sent[0].text.index("coordinator-invoke") :])
    assert words[1] == "dispatch.emit"
    assert json.loads(words[2]) == {"ask": True, "sizing_path": SIZING, "preminted_run_id": RUN, "target_root": root.as_posix()}


def test_a_failed_start_names_start_and_the_call_yields_the_script(root, sent):
    def no_fire(*_a, **_k):
        raise RuntimeError("no engine")

    assert _run(root, _spill(root), _good, fire=no_fire) == 0
    assert len(sent) == 1 and "its start failed" in sent[0].text
    assert '"action":"start"' in sent[0].text
    assert minted_run.start_args(root, RUN, wait=False, mint=False)["script_path"].endswith(f"{RUN}.workflow.mjs")


def test_an_exception_caught_in_main_is_told(root, sent, monkeypatch):
    def explode(*_a, **_k):
        raise KeyError("lost")

    monkeypatch.setattr(detached_emit, "run", explode)
    monkeypatch.setattr(detached_emit, "capture_stderr", lambda *a: None)
    monkeypatch.setattr(detached_emit, "install_exit_recorders", lambda *a: None)
    params = _spill(root)
    assert detached_emit.main([str(root), RUN, "0", str(params)]) == 1
    assert params.exists()
    assert len(sent) == 1 and sent[0].target == "s-1" and "KeyError" in sent[0].text


def _refired(root: Path) -> Path:
    """A halted, staged attempt whose script is still on disk, then a new hand-off."""
    _stage(root, {"stage": "halted", "staged_at": "2026-12-22T00:00:00+00:00"})
    _write_script(root, "// old\n")
    old = time.time() - 3600
    os.utime(_script_path(root), (old, old))
    return _spill(root)


def test_a_refire_over_an_old_script_is_emitted_again_and_started(root, sent):
    fired: list = []
    assert _run(root, _refired(root), _good, fire=lambda r, run_id, **kw: fired.append(run_id)) == 0
    assert fired == [RUN] and not sent
    assert _script_path(root).read_text(encoding="utf-8") == "// script\n"


def test_a_refire_whose_old_script_is_gone_is_written_and_started_once(root, sent):
    _stage(root, {"stage": "halted", "staged_at": "2026-12-22T00:00:00+00:00"})
    fired: list = []
    assert _run(root, _spill(root), _good, fire=lambda r, run_id, **kw: fired.append(run_id)) == 0
    assert fired == [RUN] and not sent
    assert _script_path(root).read_text(encoding="utf-8") == "// script\n"


def test_a_live_refired_run_is_not_fired_again(root, sent, monkeypatch):
    monkeypatch.setattr(detached_emit, "_run_live", lambda *a: True)
    fired: list = []
    assert _run(root, _refired(root), _good, fire=lambda *a, **k: fired.append(1)) == 0
    assert fired == []


@pytest.mark.skipif(not _PLUGIN_ROOT, reason="plugin root did not resolve; plan-blitz.mjs is unreachable")
def test_the_params_file_call_of_a_failed_refire_writes_a_new_script(tmp_path, sent, monkeypatch):
    """The printed `dispatch.emit --params-file` runs the real emit over the failed attempt's halt marker."""
    session = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    (tmp_path / ".git").mkdir()
    _write_sizing(tmp_path)
    run_id = op.mint_warp_run_id(_SIZING_REL)
    body = {"ask": True, "sizing_path": _SIZING_REL, "session_id": session, "preminted_run_id": run_id, "target_root": tmp_path.as_posix()}
    script = tmp_path / RUN_DIR_ROOT / f"{run_id}{minted_run.RUN_SCRIPT_SUFFIX}"

    def attempt(name, emit):
        params = _spill(tmp_path, name, json.dumps(body))
        return detached_emit.run(tmp_path, run_id, 0, params, emit=emit, poll_s=0.01, fire=lambda *a, **k: None)

    assert attempt("defer-params-111111111111.json", _default_emit) == 0, sent
    old = time.time() - 3600
    os.utime(script, (old, old))
    (record_dir(tmp_path, run_id) / RUN_STAGE_FILE).write_text(
        json.dumps({"stage": "halted", "staged_at": "2026-12-22T00:00:00+00:00"}), encoding="utf-8"
    )
    assert attempt("defer-params-222222222222.json", _raising) == 1
    assert (record_dir(tmp_path, run_id) / halted_run.HALTED_FILE).exists()
    words = shlex.split(sent[-1].text[sent[-1].text.index("coordinator-invoke") :])
    assert words[1:3] == ["dispatch.emit", "--params-file"]

    out = op._dispatch_emit(json.loads(Path(words[3]).read_text(encoding="utf-8")), tmp_path)

    assert out.get("run_id") == run_id and not out.get("error"), out
    assert script.stat().st_mtime > old + 1


def test_a_failed_refire_names_the_params_file_emit_not_recompose(root, sent):
    params = _refired(root)
    assert _run(root, params) == 1
    assert len(sent) == 1 and "recompose" not in sent[0].text
    words = shlex.split(sent[0].text[sent[0].text.index("coordinator-invoke") :])
    assert words[1:3] == ["dispatch.emit", "--params-file"]
    kept = json.loads(Path(words[3]).read_text(encoding="utf-8"))
    assert kept["preminted_run_id"] == RUN and "emit_kind" not in kept
