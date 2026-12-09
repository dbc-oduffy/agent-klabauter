"""run_agent stamps run/row env, records the worker, and halts with a recorded send refusal."""

from __future__ import annotations

import types

import pytest

from coordinator_core.codex_runner import sandbox_preflight, worker_attribution as wa
from coordinator_core.codex_runner import workflow as agents

THREAD = "11111111-1111-4111-8111-111111111111"
REFUSAL = "no unique live sender binding: no live local session row carries native session id"
SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: False)
    monkeypatch.setattr(agents, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(agents, "resolve_codex", lambda **_kw: ["codex"])
    monkeypatch.setattr(agents, "shape_codex_child", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "_protected_observer_path", lambda *a, **kw: None)
    seen = {}

    def spawn(argv, prompt, *, env, **_kw):
        seen["env"] = dict(env)
        return types.SimpleNamespace(pid=1, returncode=0)

    monkeypatch.setattr(agents, "_run_admitted", spawn)
    return {"repo": repo, "seen": seen, "tmp": tmp_path}


def _call(rig, **kwargs):
    return agents.run_agent("x", {"schema": SCHEMA}, repo_root=rig["repo"], artifact_dir=rig["tmp"] / "agent", **kwargs)


def _halt(rig, **kwargs) -> str:
    with pytest.raises(agents.AgentFailed) as caught:
        _call(rig, **kwargs)
    return str(caught.value)


def test_env_carries_run_and_row_from_run_id_and_request_id(rig):
    _halt(rig, run_id="run-abc", request_id="C1")
    env = rig["seen"]["env"]
    assert env[wa.RUN_ENV] == "run-abc" and env[wa.ROW_ENV] == "C1"


@pytest.mark.parametrize("run_id,request_id", [(None, "C1"), ("run-abc", None), ("run-abc", "bad:key")])
def test_no_stamp_when_either_key_is_missing_or_not_a_slug(rig, run_id, request_id):
    _halt(rig, run_id=run_id, request_id=request_id)
    env = rig["seen"]["env"]
    assert wa.RUN_ENV not in env and wa.ROW_ENV not in env


def test_attribution_written_at_spawn_then_thread_filled(rig):
    env = {wa.RUN_ENV: "run-abc", wa.ROW_ENV: "C1"}
    proc = types.SimpleNamespace(pid=4242)
    agents._record_worker_attribution(env, proc, "parent-sid", rig["tmp"])
    rec = wa.read_attribution_for("run-abc", "C1")
    assert rec["pid"] == 4242 and rec["parent_session_id"] == "parent-sid" and rec["thread_id"] is None
    agents._record_worker_attribution(env, proc, "parent-sid", rig["tmp"], thread_id=THREAD)
    assert wa.read_attribution(THREAD)["row_id"] == "C1"


def test_no_record_without_run_row_env(rig):
    agents._record_worker_attribution({}, types.SimpleNamespace(pid=1), "p", rig["tmp"])
    assert not (rig["tmp"] / "home" / "unimatrix" / "worker-attribution").exists()


def test_failed_record_write_leaves_a_note_and_does_not_raise(rig, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(rig["tmp"] / "missing"))
    env = {wa.RUN_ENV: "run-abc", wa.ROW_ENV: "C1"}
    agents._record_worker_attribution(env, types.SimpleNamespace(pid=1), "p", rig["tmp"])
    assert "COORDINATOR_SETTINGS_HOME" in (rig["tmp"] / "worker-attribution-error.txt").read_text()


def test_recorded_refusal_is_the_halt_text(rig):
    wa.write_refusal("run-abc", "C1", REFUSAL)
    message = _halt(rig, run_id="run-abc", request_id="C1")
    assert message == f"codex worker send refused: {REFUSAL}"


def test_no_refusal_keeps_the_existing_halt_text(rig):
    message = _halt(rig, run_id="run-abc", request_id="C1")
    assert "returned no schema-valid result" in message and "send refused" not in message


def test_refusal_for_another_row_is_not_surfaced(rig):
    wa.write_refusal("run-abc", "C2", REFUSAL)
    assert "send refused" not in _halt(rig, run_id="run-abc", request_id="C1")
