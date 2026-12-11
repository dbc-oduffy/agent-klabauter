"""
coordinator_core.hooks.tests.test_stop_dispatch — Tier-T test for the Stop
fan-in port (chunk C3, docs/reference/warm-hook-migration.md).

One op lands from this module: the composed fan-in (`hooks.stop_dispatch`).
Three thin wrappers over previously-handler-less library modules
(`_stop_em_report_altitude_handler`, `_nudge_harness_directive_dispatch_handler`,
`_nudge_unrouted_sizing_handler`) remain plain module-level functions the
fan-in calls directly — they lost their `@register_op` registrations
(overengineering-reviewer/Kira, 2026-08-31: no registration, dispatch site,
or cross-module caller found for any of the op keys, in agent-klabauter or
Coordinator-content-repo) but are otherwise unchanged.

Obligations, per this chunk's dispatch brief:
  (a) `hooks.stop_dispatch` is registered and resolvable through
      `warm.hook_http.op_for_path`;
  (b) it is CLASSIFIED — an explicit assertion of the `classify()` result;
  (c) the aggregate `hooks.stop_dispatch` composes without raising on a
      minimal no-signal Stop payload.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import subprocess

import pytest

from coordinator_core.authz.classification import OpClass, classify
from coordinator_core.warm.hook_http import HOOK_PATH, op_for_path
from coordinator_core.session import machinery_paths
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_MODULE = "coordinator_core.hooks.stop_dispatch"

_OP_NAMES = (
    "hooks.stop_dispatch",
)


@pytest.fixture(autouse=True)
def _isolate_drive_root_leg(tmp_path, monkeypatch):
    root = tmp_path / "fake-drive"
    root.mkdir()
    monkeypatch.setenv("COORDINATOR_DRIVE_ROOTS", str(root))
    monkeypatch.setenv("COORDINATOR_DRIVE_ROOT_BASELINE", str(tmp_path / "drive-baseline.json"))


def _make_repo(tmp_path):
    repo_root = tmp_path / "repo"
    (repo_root / ".git").mkdir(parents=True)
    return str(repo_root)


def _share_dir(repo_root: str, session_id: str) -> str:
    path = machinery_paths.share_dir(repo_root, session_id)
    os.makedirs(path, exist_ok=True)
    return path


def test_stop_dispatch_op_registers_and_resolves_through_op_for_path() -> None:
    module = importlib.import_module(_MODULE)
    assert hasattr(module, "_handler")
    assert hasattr(module, "_stop_em_report_altitude_handler")
    assert hasattr(module, "_nudge_harness_directive_dispatch_handler")
    assert hasattr(module, "_nudge_unrouted_sizing_handler")

    from coordinator_core.ipc import _REGISTRY

    for name in _OP_NAMES:
        assert name in _REGISTRY, name
        assert op_for_path(HOOK_PATH + "/" + name) == name

    for name in (
        "hooks.stop_em_report_altitude",
        "hooks.nudge_harness_directive_dispatch",
        "hooks.nudge_unrouted_sizing",
    ):
        assert name not in _REGISTRY, name


def test_classification_matches_each_legs_write_semantics() -> None:
    assert classify("hooks.stop_dispatch") == OpClass.MUTATING
    assert classify("hooks.guard_terminal_review") == OpClass.COMPUTE_ONLY


def test_guard_terminal_review_is_composed_into_the_fold() -> None:
    module = importlib.import_module(_MODULE)
    assert hasattr(module, "_guard_terminal_review_handler")


def _git(repo, *args, env=None):
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=env,
        **no_console_creationflags(),
    )


def _git_repo_with_unreviewed_code_commit(tmp_path, session_id: str) -> str:
    """A fixture repo whose HEAD commit is an uncredited code-diff commit for
    `session_id` — the guard_terminal_review block case (no receipt, no
    window, no Inline-Review trailer)."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "coordinator" / "x.py").parent.mkdir(parents=True, exist_ok=True)
    (repo / "coordinator" / "x.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = "2026-01-01T00:00:00+00:00"
    env["GIT_COMMITTER_DATE"] = "2026-01-01T00:00:00+00:00"
    _git(
        repo,
        "commit",
        "-q",
        "-m",
        f"work\n\nSession-Id: {session_id}",
        env=env,
    )
    return str(repo)


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_aggregate_stop_dispatch_folds_guard_terminal_review_block(tmp_path) -> None:
    from coordinator_core.hooks.stop_dispatch import _handler

    session_id = "sess-terminal-review-1"
    repo_root = _git_repo_with_unreviewed_code_commit(tmp_path, session_id)
    payload = {"cwd": repo_root, "session_id": session_id}

    result = asyncio.run(_handler({"payload": payload}))
    assert "decision" not in result
    assert "unreviewed code commit" in result["systemMessage"]


def test_stop_em_report_altitude_wrapper_suppresses_on_subagent_stop() -> None:
    from coordinator_core.hooks.stop_dispatch import _stop_em_report_altitude_handler

    payload = {"agent_id": "some-subagent"}
    result = _stop_em_report_altitude_handler({"payload": payload})
    assert result == {}


def test_aggregate_stop_dispatch_no_signal_returns_no_advisory(tmp_path) -> None:
    from coordinator_core.hooks.stop_dispatch import _handler

    repo_root = _make_repo(tmp_path)
    _share_dir(repo_root, "sess-1")
    payload = {"cwd": repo_root, "session_id": "sess-1", "agent_id": "some-subagent"}

    result = asyncio.run(_handler({"payload": payload}))
    assert result == {}




# --- CONCATENATE-ALL aggregation parity -------------------------------------
#
# The source dispatcher's contract is CONCATENATE-ALL, never first-fires-wins
# (`_stop_family_runner_contract.py`, and this module's own AGGREGATION
# CONTRACT docstring). A port that returned on the first firing leg would pass
# every single-leg test above and every no-signal test -- the divergence is
# only observable when TWO legs fire at once, which is why this asserts on the
# second leg's text specifically rather than on the first.


def _aggregate(payload):
    mod = importlib.import_module(_MODULE)
    handler = mod._handler
    result = handler({"payload": payload})
    if asyncio.iscoroutine(result):
        result = asyncio.run(result)
    return mod, result


def _silence_all_legs(monkeypatch, mod):
    for name in (
        "_runtime_tripwire_em_check_handler",
        "_watchdog_undischarged_next_move_handler",
        "_guard_drive_root_new_dir_handler",
        "_stop_em_report_altitude_handler",
        "_nudge_harness_directive_dispatch_handler",
        "_nudge_unrouted_sizing_handler",
        "_workflow_stall_stop_handler",
        "_pm_directive_unmapped_handler",
    ):
        monkeypatch.setattr(mod, name, lambda _p: mod_no_advisory(), raising=True)


def mod_no_advisory():
    from coordinator_core.hooks._envelope import no_advisory

    return no_advisory()


def test_two_firing_advisory_legs_both_appear_not_just_the_first(monkeypatch):
    """CONCATENATE-ALL, advisory arm: both legs' text survives the fold."""
    from coordinator_core.hooks._envelope import post_advisory

    mod = importlib.import_module(_MODULE)
    _silence_all_legs(monkeypatch, mod)
    monkeypatch.setattr(
        mod, "_watchdog_undischarged_next_move_handler",
        lambda _p: post_advisory("ALPHA-LEG-TEXT"), raising=True)
    monkeypatch.setattr(
        mod, "_nudge_unrouted_sizing_handler",
        lambda _p: post_advisory("BRAVO-LEG-TEXT"), raising=True)

    _mod, result = _aggregate({"cwd": "", "session_id": "", "transcript_path": ""})
    blob = str(result)
    assert "ALPHA-LEG-TEXT" in blob, f"first firing leg lost: {result!r}"
    assert "BRAVO-LEG-TEXT" in blob, (
        f"second firing leg lost -- this is first-fires-wins, not the "
        f"CONCATENATE-ALL the source dispatcher contracts for: {result!r}"
    )


def test_two_blocking_legs_both_reasons_appear(monkeypatch):
    """CONCATENATE-ALL, block arm: a deny folds every reason, not the first."""
    from coordinator_core.hooks._envelope import deny

    mod = importlib.import_module(_MODULE)
    _silence_all_legs(monkeypatch, mod)
    monkeypatch.setattr(
        mod, "_guard_drive_root_new_dir_handler",
        lambda _p: deny("Stop", "BLOCK-REASON-ONE"), raising=True)
    monkeypatch.setattr(
        mod, "_runtime_tripwire_em_check_handler",
        lambda _p: deny("Stop", "BLOCK-REASON-TWO"), raising=True)

    _mod, result = _aggregate({"cwd": "", "session_id": "", "transcript_path": ""})
    blob = str(result)
    assert "BLOCK-REASON-ONE" in blob and "BLOCK-REASON-TWO" in blob, (
        f"a deny must carry every blocking leg's reason, not the first: {result!r}"
    )


# --- DoE leg parity ---------------------------------------------------------

# Stop REGISTRY keys at coordinator-content-repo@054f62ba51 (stop-dispatch.py `module_key`s).
_DOE_STOP_LEGS = (
    "runtime_tripwire_em_check",
    "nudge_harness_directive_dispatch",
    "nudge_unrouted_sizing",
    "watchdog_undischarged_next_move",
    "guard_manufactured_blocker",
    "stop_em_report_altitude",
    "receiver_state_sensor",
    "group_em_park_spool",
)
_LEG_TO_ENGINE_NAME = {"stop_em_report_altitude": "em_report_altitude"}


def test_every_doe_stop_leg_is_composed() -> None:
    mod = importlib.import_module(_MODULE)
    for key in _DOE_STOP_LEGS:
        engine_name = _LEG_TO_ENGINE_NAME.get(key, key)
        candidates = (f"_{engine_name}_handler", f"_{engine_name}_op", f"_{key}_handler")
        assert any(hasattr(mod, c) for c in candidates), key


def _blocker_payload(tmp_path, session_id="sess-mb"):
    import json

    repo = _make_repo(tmp_path)
    transcript = tmp_path / "t.jsonl"
    entry = {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "Done. This is genuinely yours."}]},
    }
    transcript.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    return {"cwd": repo, "session_id": session_id, "transcript_path": str(transcript)}


def test_guard_manufactured_blocker_deny_folds_through(monkeypatch) -> None:
    from coordinator_core.hooks._envelope import deny

    mod = importlib.import_module(_MODULE)
    _silence_all_legs(monkeypatch, mod)
    monkeypatch.setattr(
        mod, "_guard_manufactured_blocker_handler",
        lambda _p: deny("Stop", "MB-BLOCK"), raising=True)

    _mod, result = _aggregate({"cwd": "", "session_id": "", "transcript_path": ""})
    assert result["decision"] == "block"
    assert "MB-BLOCK" in result["reason"]


def test_replayed_stop_payload_fires_blocker_at_most_once(tmp_path, monkeypatch) -> None:
    from coordinator_core.hooks import guard_manufactured_blocker as gmb

    monkeypatch.setattr(gmb, "resolve_posture", lambda _r: "default", raising=True)
    payload = _blocker_payload(tmp_path)

    fired = 0
    for _ in range(2):
        _mod, result = _aggregate(dict(payload))
        assert "decision" not in result
        if "hands the PM nothing actionable" in result.get("systemMessage", ""):
            fired += 1
    assert fired == 1


def test_park_spool_runs_after_receiver_state_sensor(monkeypatch) -> None:
    mod = importlib.import_module(_MODULE)
    _silence_all_legs(monkeypatch, mod)
    calls: list = []

    async def _sensor(_params, repo_root=None):
        calls.append("sensor")
        return {}

    def _spool(_p):
        calls.append("spool")
        return {}

    monkeypatch.setattr(mod, "_receiver_state_sensor_handler", _sensor, raising=True)
    monkeypatch.setattr(mod, "_group_em_park_spool_handler", _spool, raising=True)
    monkeypatch.setattr(mod, "_guard_manufactured_blocker_handler",
                        lambda _p: mod_no_advisory(), raising=True)
    monkeypatch.setattr(mod, "_guard_terminal_review_handler",
                        lambda _p: mod_no_advisory(), raising=True)

    _aggregate({"cwd": "", "session_id": "", "transcript_path": ""})
    assert calls == ["sensor", "spool"]


# --- stalled-workflow Stop leg ---------------------------------------------------

_RESUME_TEXT = "Workflow run wf_1 stalled: agent scout idle 120m. Next action: RESUME-CALL."


def _stall_aggregate(monkeypatch, tmp_path, text, **payload_extra):
    mod = importlib.import_module(_MODULE)
    real = mod._workflow_stall_stop_handler
    _silence_all_legs(monkeypatch, mod)
    monkeypatch.setattr(mod, "_workflow_stall_stop_handler", real, raising=True)
    for name in ("_guard_manufactured_blocker_handler", "_guard_terminal_review_handler"):
        monkeypatch.setattr(mod, name, lambda _p: mod_no_advisory(), raising=True)
    monkeypatch.setattr(mod, "workflow_stall_resume_text", lambda *_a: text, raising=True)
    payload = {"cwd": _make_repo(tmp_path), "session_id": "sess-ws", "transcript_path": "", **payload_extra}
    return _aggregate(payload)[1]


def test_stalled_workflow_blocks_with_the_resume_call(monkeypatch, tmp_path) -> None:
    result = _stall_aggregate(monkeypatch, tmp_path, _RESUME_TEXT)
    assert result["decision"] == "block"
    assert "RESUME-CALL" in result["reason"]


def test_stalled_workflow_deny_text_carries_ownership_proof(monkeypatch, tmp_path) -> None:
    text = (_RESUME_TEXT + " Owned by this session (sess-ws); sizing: unknown; serves PM ask: unknown; "
            "a missing harness task id is not evidence of foreign ownership; resume it.")
    result = _stall_aggregate(monkeypatch, tmp_path, text)
    assert result["decision"] == "block"
    assert "Owned by this session (sess-ws)" in result["reason"]
    assert "not evidence of foreign ownership" in result["reason"]


def test_stop_hook_active_downgrades_stalled_workflow_to_advisory(monkeypatch, tmp_path) -> None:
    result = _stall_aggregate(monkeypatch, tmp_path, _RESUME_TEXT, stop_hook_active=True)
    assert "hookSpecificOutput" not in result
    assert result.get("decision") != "block"
    assert "RESUME-CALL" in result["systemMessage"]


def test_subagent_stop_is_silent_for_stalled_workflow(monkeypatch, tmp_path) -> None:
    result = _stall_aggregate(monkeypatch, tmp_path, _RESUME_TEXT, agent_id="a1")
    assert "RESUME-CALL" not in str(result)


def test_settled_workflow_adds_nothing(monkeypatch, tmp_path) -> None:
    result = _stall_aggregate(monkeypatch, tmp_path, "")
    assert result == mod_no_advisory()


# --- unmapped PM directive Stop leg ----------------------------------------------

_PM_SID = "sid-turn20"


def _pm_session(monkeypatch, tmp_path):
    import shutil
    from pathlib import Path

    from coordinator_core.ops import baton_pm_turns as PT
    from coordinator_core.session_baton import store

    fixture = Path(__file__).resolve().parent / "fixtures" / "pm_turns_two_directives.jsonl"
    sdir = tmp_path / "coordinator-sessions" / _PM_SID
    sdir.mkdir(parents=True)
    monkeypatch.setattr(store, "baton_dir",
                        lambda s, cwd=None: tmp_path / "coordinator-sessions" / s)
    shutil.copy(fixture, sdir / PT.PM_TURNS_FILENAME)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def _pm_aggregate(monkeypatch, tmp_path, **payload_extra):
    mod = importlib.import_module(_MODULE)
    real = mod._pm_directive_unmapped_handler
    _silence_all_legs(monkeypatch, mod)
    monkeypatch.setattr(mod, "_pm_directive_unmapped_handler", real, raising=True)
    for name in ("_guard_manufactured_blocker_handler", "_guard_terminal_review_handler"):
        monkeypatch.setattr(mod, name, lambda _p: mod_no_advisory(), raising=True)
    payload = {"cwd": _make_repo(tmp_path), "session_id": _PM_SID, "transcript_path": "",
               **payload_extra}
    return _aggregate(payload)[1]


def test_stop_leg_is_registered_last_in_the_fold() -> None:
    mod = importlib.import_module(_MODULE)
    assert mod._FOLDED_LEGS[-1][0] == "paused_runs"
    assert mod._FOLDED_LEGS[-2][0] == "pm_directive_unmapped"
    assert len(mod._FOLDED_LEGS) == 12
    assert "deferred_release_drain" in [n for n, _ in mod._FOLDED_LEGS]


def test_stop_leg_drains_pending_deferred_release(monkeypatch, tmp_path) -> None:
    mod = importlib.import_module(_MODULE)
    from coordinator_core.session import deferred_release

    calls = []
    monkeypatch.setattr(deferred_release, "has_pending", lambda s, c: True)
    monkeypatch.setattr(deferred_release, "drain", lambda s, c: calls.append((s, c)) or [])
    payload = {"session_id": "sid-x", "cwd": str(tmp_path)}
    mod._deferred_release_stop_handler({"payload": payload})
    assert calls == [("sid-x", str(tmp_path))]
    calls.clear()
    mod._deferred_release_stop_handler({"payload": {**payload, "agent_id": "a"}})
    assert calls == []
    monkeypatch.setattr(deferred_release, "has_pending", lambda s, c: False)
    mod._deferred_release_stop_handler({"payload": payload})
    assert calls == []


def test_unmapped_turn_20_directives_are_one_pointer_line(monkeypatch, tmp_path) -> None:
    _pm_session(monkeypatch, tmp_path)
    result = _pm_aggregate(monkeypatch, tmp_path)
    assert result.get("decision") != "block"
    text = result["systemMessage"]
    assert text.count("UNMAPPED PM directive") == 1
    assert "2 UNMAPPED" in text and "baton.pm_directive_unmapped" in text
    assert len(text.encode("utf-8")) <= 300


def test_mapped_directives_add_nothing(monkeypatch, tmp_path) -> None:
    import json

    home = _pm_session(monkeypatch, tmp_path)
    tasks = home / ".claude" / "tasks" / _PM_SID
    tasks.mkdir(parents=True)
    (tasks / "1.json").write_text(json.dumps({"subject": "Handle PM turn 20 asks"}),
                                  encoding="utf-8")
    assert _pm_aggregate(monkeypatch, tmp_path) == mod_no_advisory()


def test_subagent_stop_is_silent_for_unmapped_directives(monkeypatch, tmp_path) -> None:
    _pm_session(monkeypatch, tmp_path)
    assert _pm_aggregate(monkeypatch, tmp_path, agent_id="a1") == mod_no_advisory()


def test_chained_stop_still_only_advises(monkeypatch, tmp_path) -> None:
    _pm_session(monkeypatch, tmp_path)
    result = _pm_aggregate(monkeypatch, tmp_path, stop_hook_active=True)
    assert result.get("decision") != "block"
    assert "UNMAPPED PM directive" in result["systemMessage"]


def test_stop_advisory_pastes_no_directive_text_and_stays_under_the_cap(monkeypatch) -> None:
    mod = importlib.import_module(_MODULE)
    entries = [{"turn": i, "index": 0, "text": "x" * 1000} for i in range(30)]
    pdm = importlib.import_module("coordinator_core.ops.pm_directive_map")
    monkeypatch.setattr(pdm, "unmapped_directives", lambda *_a, **_k: entries, raising=True)
    result = mod._pm_directive_unmapped_handler({"payload": {"session_id": "s"}})
    context = result["hookSpecificOutput"]["additionalContext"]
    assert "xxx" not in context
    assert "30 UNMAPPED PM directive(s)" in context
    assert len(context.encode("utf-8")) <= 300


def test_stop_leg_import_failure_gives_no_advisory(monkeypatch) -> None:
    import sys

    mod = importlib.import_module(_MODULE)
    monkeypatch.setitem(sys.modules, "coordinator_core.ops.pm_directive_map", None)
    result = mod._pm_directive_unmapped_handler({"payload": {"session_id": "s"}})
    assert result == mod_no_advisory()


def test_stop_leg_call_failure_gives_no_advisory(monkeypatch) -> None:
    mod = importlib.import_module(_MODULE)
    pdm = importlib.import_module("coordinator_core.ops.pm_directive_map")

    def _boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(pdm, "unmapped_directives", _boom, raising=True)
    result = mod._pm_directive_unmapped_handler({"payload": {"session_id": "s"}})
    assert result == mod_no_advisory()
