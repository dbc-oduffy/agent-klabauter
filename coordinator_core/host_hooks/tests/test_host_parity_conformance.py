"""Host-parity conformance: every host family honours the seven seams the engine relies on.

One table-driven matrix (`_host_parity_matrix.cells()`): 6 families x 8 seam legs (S4 splits into an EM
leg and an engine-fired executor leg). Every cell must pass.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from coordinator_core import warp_fire
from coordinator_core.host_hooks import shim
from coordinator_core.host_hooks.tests import _host_parity_matrix as matrix
from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import nudge_em_code_dispatch as nudge_mod

def _case(cell_id: str, seam: str, family: str):
    return pytest.param(seam, family, id=cell_id)


CASES = [_case(*cell) for cell in matrix.cells()]


def _only(seam: str):
    return [c for c in CASES if c.values[0] == seam]


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    from coordinator_core.session import core, xs_lane_budget
    from coordinator_core.session_baton import store
    from coordinator_core.warm import telemetry

    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    for mod in (nudge_mod, leaf):
        monkeypatch.setattr(mod, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
        monkeypatch.setattr(mod, "_session_sizing_state", lambda payload, sid: (False, False))
    monkeypatch.setattr(store, "baton_dir", lambda sid, cwd=None: tmp_path / "hub" / sid)
    monkeypatch.setattr(warp_fire, "_counter_dir", lambda: tmp_path / "nag-counters")
    monkeypatch.setattr(telemetry, "record_degrade", lambda **kw: None)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setattr(xs_lane_budget, "CONSECUTIVE_LIMIT", 1)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    matrix.clear_host_env(monkeypatch)
    monkeypatch.setattr(shim, "_cold_verdict", lambda event, engine_event: None)
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    return tmp_path


REMINDER = "Engine-first reminder"
DENY_TEXT = "consecutive code edits without an engine submission"
STREAK = 1  # the world fixture pins CONSECUTIVE_LIMIT to 1, so one counted unsized edit by an EM is the gradient's deny


def _edits(tmp_path: Path, family: str, sid: str, *, worker: bool) -> list:
    """The answers to STREAK unsized code edits by one session in a goal-session repo."""
    repo = matrix.make_repo(tmp_path / "repo", committed=True)  # a born HEAD lets the session's streak persist
    matrix.seed_goal_turn(tmp_path / "hub", sid)
    pay = matrix.payload(family, "edit", sid, str(repo), path=str(repo / "pkg" / "parser.py"), worker=worker)
    return [matrix.drive(family, pay) for _ in range(STREAK)]


def _assert_untouched(answers: list) -> None:
    for text in answers:
        assert matrix.NUDGE not in text and REMINDER not in text and DENY_TEXT not in text and '"deny"' not in text, answers


@pytest.mark.parametrize("seam,family", _only("S1"))
def test_s1_session_start_orientation_is_injected(tmp_path, seam, family):
    from coordinator_core.host_hooks import session_context

    adapter = tmp_path / "root" / "hooks" / "scripts" / "codex-session-context.py"
    adapter.parent.mkdir(parents=True)
    adapter.write_text('def is_unreal(p):\n    return False\ndef render_context(p, role, route):\n    return "audience: " + role\n',
                       encoding="utf-8")
    payload = {"hook_event_name": "SessionStart", "session_id": "00000000-0000-4000-8000-000000000001", "source": "startup",
               "cwd": str(tmp_path), "provider": family}
    out = session_context.context(payload, {}, plugin_root=tmp_path / "root",
                                  observed={"native_main": True, "exec_worker": False}, family=family)
    text = out["hookSpecificOutput"]["additionalContext"]
    assert "audience: em" in text and "engine_ask.submit" in text, text
    from coordinator_core.agent_pipe.model_tiers import model_for_agent

    assert f"model={model_for_agent(family, 'coordinator:executor')}" in text, text


@pytest.mark.parametrize("seam,family", _only("S2"))
def test_s2_guard_seam_denies_an_irreversible_command(tmp_path, seam, family):
    repo = matrix.make_repo(tmp_path / "repo")
    pay = matrix.payload(family, "bash", "s2-" + family, str(repo), command="git push --force origin main")
    assert '"deny"' in matrix.drive(family, pay)


@pytest.mark.parametrize("seam,family", _only("S3"))
def test_s3_native_spawn_draws_the_assignment_advisory(tmp_path, seam, family):
    repo = matrix.make_repo(tmp_path / "repo")
    sid = "s3-" + family
    matrix.seed_goal_turn(tmp_path / "hub", sid)
    pay = json.loads(json.dumps(matrix.payload(family, "spawn", sid, str(repo))).replace("do the thing", "implement the parser fix"))
    text = matrix.drive(family, pay)
    assert "engine_ask.submit" in text and '"deny"' not in text, text


@pytest.mark.parametrize("seam,family", _only("S4-em"))
def test_s4_an_unsized_em_write_is_refused(tmp_path, seam, family):
    answers = _edits(tmp_path, family, "s4em-" + family, worker=False)
    assert DENY_TEXT in answers[-1] and '"deny"' in answers[-1], answers


@pytest.mark.parametrize("seam,family", _only("S4-exec"))
def test_s4_an_engine_fired_executor_write_is_admitted(tmp_path, monkeypatch, seam, family):
    sid = "00000000-0000-4000-8000-0000000000b1"
    if family == "muse":
        matrix.worker_env(family, monkeypatch)
        reg_cwd = tmp_path / "repo-reg"
        reg_cwd.mkdir()
        matrix.register_session(family, sid, reg_cwd, worker=True, monkeypatch=monkeypatch, parent=matrix.PARENT_SID)
    _assert_untouched(_edits(tmp_path, family, sid, worker=family != "muse"))


@pytest.mark.parametrize("seam,family", _only("S4-exec-bare"))
def test_s4_a_parent_id_in_env_alone_is_not_worker_proof(tmp_path, monkeypatch, seam, family):
    """Parent id in the env with no registry row, no bound parent run, no receipt: still an EM, so the gradient
    refuses. Worker proof is disk-side (see S4-exec/muse and test_engine_route_state_muse_worker.py)."""
    matrix.worker_env(family, monkeypatch)
    answers = _edits(tmp_path, family, "00000000-0000-4000-8000-0000000000b1", worker=False)
    assert '"deny"' in answers[-1], answers


@pytest.mark.parametrize("seam,family", _only("S5"))
def test_s5_run_usage_maps_into_the_ledger_counters(tmp_path, monkeypatch, seam, family):
    from coordinator_core.codex_runner import workflow

    path, backend = matrix.usage_stream(family, tmp_path)
    if family == "agy":
        # agy's stream-json result carries no usage; its tokens live in the conversation transcript.
        conv = "6b9f7bc4-2fe3-40e9-aad6-1d458084e0d0"
        transcript = tmp_path / "agy-data" / "brain" / conv / ".system_generated" / "logs" / "transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium",
                                          "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 50}) + "\n",
                              encoding="utf-8")
        monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(tmp_path / "agy-data"))
        path.write_text(json.dumps({"event": "result", "conversation_id": conv,
                                    "result": {"status": "SUCCESS", "conversation_id": conv}}) + "\n", encoding="utf-8")
    usage = workflow._event_provenance(path, backend)["usage"]
    if family == "mistral":
        # The recorded vibe stream carries no usage event: the ledger records 'unknown', never a fabricated count.
        assert usage == "unknown", usage
        return
    expected = {"codex": (51096, 175), "muse": (67322, 143)}.get(family, (1000, 50))
    assert isinstance(usage, dict) and (usage.get("input_tokens"), usage.get("output_tokens")) == expected, usage


@pytest.mark.parametrize("seam,family", _only("S6"))
def test_s6_a_peer_message_send_is_never_denied_or_asked(tmp_path, seam, family):
    repo = matrix.make_repo(tmp_path / "repo")
    pay = matrix.payload(family, "bash", "s6-" + family, str(repo), command=matrix.peer_send_command())
    text = matrix.drive(family, pay)
    assert '"deny"' not in text and '"ask"' not in text, text


@pytest.mark.parametrize("seam,family", _only("S7"))
def test_s7_engine_ask_submit_is_admitted_from_an_em(tmp_path, monkeypatch, seam, family):
    from coordinator_core.ops import engine_ask_submit
    from coordinator_core.session import host_session_registry as registry

    sid = "00000000-0000-4000-8000-0000000000c1"
    repo = matrix.make_repo(tmp_path / "repo")
    if family == "claude":
        import os

        import psutil

        monkeypatch.setattr(registry, "_claude_host", lambda: psutil.Process(os.getpid()))
    matrix.register_session(family, sid, repo, worker=False, monkeypatch=monkeypatch)
    for key, value in matrix.engine_ask_env(family, sid).items():
        if key != "COORDINATOR_SESSION_ID":  # only an engine-fired headless worker carries it
            monkeypatch.setenv(key, value)
    monkeypatch.setattr(registry, "adopt_vibe_session", lambda s, env=None, directory=None: registry.lookup(s))
    filled = engine_ask_submit._with_bound_identity({}, repo)
    assert filled.get("session_id") == sid and filled.get("caller") == f"{family}-em", filled
