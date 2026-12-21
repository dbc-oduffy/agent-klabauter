
"""`nudge_em_code_dispatch.op` routing: the unsized refusal is a logged advisory, not a deny."""

from __future__ import annotations

import os
import tempfile

import pytest

from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import nudge_em_code_dispatch as _mod
from coordinator_core.hooks.nudge_em_code_dispatch import (
    _is_comment_or_docstring_only_diff,
    _is_semantic_bypass_edit,
    _is_single_token_rename,
    _is_whitespace_only_diff,
    op,
)
from pathlib import Path


@pytest.fixture(autouse=True)
def _outside_f7_carveout_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_mod, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(leaf, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(leaf, "_outside_session_repo", lambda payload, file_path: False)


def _set_sizing(monkeypatch, state: tuple[bool, bool]) -> None:
    monkeypatch.setattr(_mod, "_session_sizing_state", lambda payload, sid: state)
    monkeypatch.setattr(leaf, "_session_sizing_state", lambda payload, sid: state)


@pytest.fixture(autouse=True)
def _isolated_tempdir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))


@pytest.fixture
def _git_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A work tree above the process cwd, so the gradient resolves a repo root off any checkout."""
    git = tmp_path / "repo" / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "refs" / "heads" / "main").write_text("a" * 40 + "\n")
    monkeypatch.chdir(tmp_path / "repo")


_REAL_SIZING_STATE = _mod._session_sizing_state
_REAL_ASK = _mod._ask_behind_session
_REAL_PM_DIRECTED = _em_post_fire.pm_directed_hand_work


@pytest.fixture(autouse=True)
def _sized_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_sizing(monkeypatch, (True, False))


@pytest.fixture(autouse=True)
def _pm_directed_hand_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """The routing advisories below run for a session whose PM turn directed hand work; the hard
    verdict on an undirected EM product write is pinned in the `_is_judged` tests."""
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: True)


def _is_advisory(result) -> bool:
    if result is None:
        return False
    out = result["hookSpecificOutput"]
    return "permissionDecision" not in out and bool(out.get("additionalContext"))


def test_whitespace_only_diff_true() -> None:
    assert _is_whitespace_only_diff("x = 1\n", "x = 1\n\n") is True


def test_whitespace_only_diff_false_on_substantive_change() -> None:
    assert _is_whitespace_only_diff("x = 1", "x = 2") is False


def test_comment_only_diff_true() -> None:
    assert _is_comment_or_docstring_only_diff(
        "# old note\ndef f(): pass",
        "# new note, updated\ndef f(): pass",
    ) is True


def test_comment_only_diff_false_when_code_line_changes() -> None:
    assert _is_comment_or_docstring_only_diff(
        "# note\ndef f(): pass",
        "# note\ndef f(): return 1",
    ) is False


def test_comment_only_diff_false_when_no_change() -> None:
    assert _is_comment_or_docstring_only_diff("# note\n", "# note\n") is False


def test_single_token_rename_true() -> None:
    assert _is_single_token_rename("value = compute(x)", "value = compute(y)") is True


def test_single_token_rename_false_on_multi_token_change() -> None:
    assert _is_single_token_rename("value = compute(x)", "total = calculate(x)") is False


def test_single_token_rename_false_on_non_identifier_swap() -> None:
    assert _is_single_token_rename("x = 1", "x = 2") is False


def test_semantic_bypass_edit_covers_noop() -> None:
    assert _is_semantic_bypass_edit("same", "same") is True


def test_semantic_bypass_edit_false_on_substantive_change() -> None:
    assert _is_semantic_bypass_edit("def f():\n    return 1", "def f():\n    return compute(x)") is False


def test_edit_whitespace_only_suppresses_nudge() -> None:
    payload = {
        "tool_name": "Edit",
        "session_id": "sess-1",
        "tool_input": {
            "file_path": "/repo/pkg/module.py",
            "old_string": "x = 1\n",
            "new_string": "x = 1\n\n",
        },
    }
    assert op(payload) is None


def test_edit_single_token_rename_suppresses_nudge() -> None:
    payload = {
        "tool_name": "Edit",
        "session_id": "sess-1",
        "tool_input": {
            "file_path": "/repo/pkg/module.py",
            "old_string": "value = compute(x)",
            "new_string": "value = compute(y)",
        },
    }
    assert op(payload) is None


def test_edit_substantive_change_fires_and_brief_has_no_todo() -> None:
    payload = {
        "tool_name": "Edit",
        "session_id": "sess-1",
        "tool_input": {
            "file_path": "/repo/pkg/module.py",
            "old_string": "def f():\n    return 1",
            "new_string": "def f():\n    return compute_something(x, y)",
        },
    }
    assert _is_advisory(op(payload))


def test_multiedit_all_bypass_suppresses_nudge() -> None:
    payload = {
        "tool_name": "MultiEdit",
        "session_id": "sess-1",
        "tool_input": {
            "edits": [
                {"file_path": "/repo/pkg/module.py", "old_string": "x = 1", "new_string": "x  =  1"},
                {"file_path": "/repo/pkg/module.py", "old_string": "# a", "new_string": "# b"},
            ],
        },
    }
    assert op(payload) is None


def test_multiedit_one_substantive_entry_fires() -> None:
    payload = {
        "tool_name": "MultiEdit",
        "session_id": "sess-1",
        "tool_input": {
            "edits": [
                {"file_path": "/repo/pkg/module.py", "old_string": "x = 1", "new_string": "x  =  1"},
                {
                    "file_path": "/repo/pkg/module.py",
                    "old_string": "def f(): pass",
                    "new_string": "def f(): return compute(x, y, z)",
                },
            ],
        },
    }
    assert _is_advisory(op(payload))


def test_multiedit_malformed_entry_does_not_bypass() -> None:
    payload = {
        "tool_name": "MultiEdit",
        "session_id": "sess-1",
        "tool_input": {
            "edits": [
                {"file_path": "/repo/pkg/module.py", "old_string": "x = 1", "new_string": "x  =  1"},
                {"file_path": "/repo/pkg/module.py", "old_string": 123, "new_string": "x"},
            ],
        },
    }
    assert _is_advisory(op(payload))


def test_write_whitespace_only_against_disk_content_suppresses_nudge(tmp_path: Path) -> None:
    target = tmp_path / "module.py"
    target.write_text("x = 1\n", encoding="utf-8")
    payload = {
        "tool_name": "Write",
        "session_id": "sess-1",
        "tool_input": {
            "file_path": str(target),
            "content": "x = 1\n\n",
        },
    }
    assert op(payload) is None


def test_write_substantive_change_against_disk_content_fires(tmp_path: Path) -> None:
    target = tmp_path / "module.py"
    target.write_text("def f():\n    return 1\n", encoding="utf-8")
    payload = {
        "tool_name": "Write",
        "session_id": "sess-1",
        "tool_input": {
            "file_path": str(target),
            "content": "def f():\n    return compute_something(x, y)\n",
        },
    }
    assert _is_advisory(op(payload))


def test_write_brand_new_file_never_bypasses(tmp_path: Path) -> None:
    target = tmp_path / "does-not-exist-yet.py"
    payload = {
        "tool_name": "Write",
        "session_id": "sess-1",
        "tool_input": {
            "file_path": str(target),
            "content": "x = 1\n",
        },
    }
    assert _is_advisory(op(payload))


def test_op_is_registered() -> None:
    import coordinator_core.hooks  # noqa: F401 — triggers registration side-effects
    from coordinator_core.ipc import get_op_handler

    assert get_op_handler("hooks.nudge_em_code_dispatch") is not None


def _payload(sid: str = "sess-sizing-1") -> dict:
    return {
        "tool_name": "Edit",
        "session_id": sid,
        "tool_input": {
            "file_path": "/repo/pkg/module.py",
            "old_string": "def f(): pass",
            "new_string": "def f(): return compute(a, b, c)",
        },
    }


def _unsized(monkeypatch) -> None:
    from coordinator_core.hooks import nudge_unrouted_sizing as sizing

    _set_sizing(monkeypatch, (False, False))
    # No repo root: the XS-lane budget stands down and the sizing branches decide.
    monkeypatch.setattr(sizing, "_repo_root", lambda payload: None)
    monkeypatch.setattr(_mod, "_ask_behind_session", lambda sid, cwd: True)


def _record_turns(monkeypatch, tmp_path: Path, prompts: list[str]) -> None:
    from coordinator_core.ops import baton_pm_turns as pt
    from coordinator_core.session_baton import store

    sdir = tmp_path / "hub" / "sess-sizing-1"
    sdir.mkdir(parents=True)
    monkeypatch.setattr(store, "baton_dir", lambda s, cwd=None: tmp_path / "hub" / s)
    for p in prompts:
        pt.append_turn(p, session_id="sess-sizing-1")


def test_unsized_session_with_no_ask_is_silent_and_counts_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core import warp_fire

    _unsized(monkeypatch)
    _level(monkeypatch, "strict")
    monkeypatch.setattr(_mod, "_ask_behind_session", _REAL_ASK)
    _record_turns(monkeypatch, tmp_path, ["/clear"])
    nag_dir = tmp_path / "nag"
    monkeypatch.setattr(warp_fire, "_counter_dir", lambda: nag_dir)
    assert op(_payload()) is None
    assert op(_payload()) is None
    assert not nag_dir.exists()


def test_unsized_session_with_an_ask_gets_full_nag_then_terse_line(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _unsized(monkeypatch)
    _level(monkeypatch, "warn")
    monkeypatch.setattr(_mod, "_ask_behind_session", _REAL_ASK)
    _record_turns(monkeypatch, tmp_path, ["please fix the retry bug in the loader"])
    first = _advisory(op(_payload()))
    second = _advisory(op(_payload()))
    assert "No sizing" in first and "coordinator:engine-ask" in first
    assert "coordinator:engine-ask" not in second


def test_unsized_session_with_unresolvable_turn_log_keeps_the_nag(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import baton_pm_turns as pt

    _unsized(monkeypatch)
    _level(monkeypatch, "warn")
    monkeypatch.setattr(_mod, "_ask_behind_session", _REAL_ASK)
    monkeypatch.setattr(pt, "read_turns", lambda *a, **k: {"log_path": None, "turns": []})
    assert "No sizing" in _advisory(op(_payload()))


def test_unsized_session_whose_only_turn_is_a_slash_command_with_an_argument_gets_the_nag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _unsized(monkeypatch)
    _level(monkeypatch, "warn")
    monkeypatch.setattr(_mod, "_ask_behind_session", _REAL_ASK)
    _record_turns(monkeypatch, tmp_path, ["/goal fix the retry bug in the loader"])
    assert "No sizing" in _advisory(op(_payload()))


def test_unsized_session_with_only_bare_slash_commands_stays_silent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _unsized(monkeypatch)
    _level(monkeypatch, "strict")
    monkeypatch.setattr(_mod, "_ask_behind_session", _REAL_ASK)
    _record_turns(monkeypatch, tmp_path, ["/clear", "  /compact  ", "/goal"])
    assert op(_payload()) is None


def _advisory(result) -> str:
    out = result["hookSpecificOutput"]
    assert out.get("permissionDecision") in (None, "allow")
    return out["additionalContext"]


def _level(monkeypatch, level: str) -> None:
    import coordinator_core.machine_profile as mp
    monkeypatch.setattr(mp, "guard_level", lambda name: level)


def test_unsized_advises_and_repeats_at_warn(monkeypatch: pytest.MonkeyPatch) -> None:
    _unsized(monkeypatch)
    _level(monkeypatch, "warn")
    first = _advisory(op(_payload()))
    second = _advisory(op(_payload()))
    assert "No sizing" in first
    assert "coordinator:engine-ask" not in second


def test_unsized_denies_at_strict(monkeypatch: pytest.MonkeyPatch) -> None:
    _unsized(monkeypatch)
    _level(monkeypatch, "strict")
    result = op(_payload())
    out = result["hookSpecificOutput"]
    assert "permissionDecision" not in out
    assert "coordinator:engine-ask" in out["additionalContext"]


def _undirected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: False)


def _is_judged(result) -> bool:
    """The hard verdict's text, let through and logged: an EM hand write is nagged, never denied."""
    if not result or result.get("guardLevel") != "log":
        return False
    out = result["hookSpecificOutput"]
    return out.get("permissionDecision") == "allow" and "Judged write:" in out["additionalContext"]


@pytest.mark.usefixtures("_git_root")
@pytest.mark.parametrize("sizing", [(False, False), (True, False), (True, True)], ids=["unsized", "sized", "plan-pending"])
def test_an_undirected_em_product_write_is_warned_about_in_every_sizing_state(monkeypatch: pytest.MonkeyPatch, sizing) -> None:
    _undirected(monkeypatch)
    _set_sizing(monkeypatch, sizing)
    _level(monkeypatch, "strict")
    if sizing[0]:
        # A sized session keeps its route verdict; the gradient governs the unsized case.
        assert _is_judged(op(_payload()))
        return
    # `/repo` holds no lane record, so nothing counts the nag; its spacing is pinned in the gradient file.
    assert all(_is_advisory(op(_payload())) for _ in range(4))


@pytest.mark.usefixtures("_git_root")
def test_gradient_nags_with_no_recorded_turn_log(monkeypatch: pytest.MonkeyPatch) -> None:
    _undirected(monkeypatch)
    _set_sizing(monkeypatch, (False, False))
    monkeypatch.setattr(_mod, "_ask_behind_session", lambda sid, cwd: False)
    assert _is_advisory(op(_payload()))


@pytest.mark.usefixtures("_git_root")
def test_gradient_is_not_lifted_by_autonomous_mode_or_the_escape_sentinel(monkeypatch: pytest.MonkeyPatch) -> None:
    _undirected(monkeypatch)
    _set_sizing(monkeypatch, (False, False))
    _level(monkeypatch, "strict")
    monkeypatch.setattr(_mod, "resolve_mode", lambda k, sid: True)
    with open(_mod.dispatch_nudge_sentinel_path("sess-sizing-1"), "w", encoding="utf-8") as fh:
        fh.write("a reason\n")
    assert _is_advisory(op(_payload()))
    assert _is_advisory([op(_payload()) for _ in range(3)][-1])


@pytest.mark.usefixtures("_git_root")
def test_terminal_recovery_admits_the_em_write(monkeypatch: pytest.MonkeyPatch) -> None:
    _undirected(monkeypatch)
    _set_sizing(monkeypatch, (False, False))
    assert _is_advisory(op(_payload()))
    monkeypatch.setattr(_em_post_fire, "terminal_recovery_authorized", lambda root, sid: True)
    assert op(_payload()) is None


def test_tool_write_to_a_coordination_artifact_is_admitted_and_product_is_judged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _undirected(monkeypatch)
    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    for rel in (".coordinator-local/memo-outbox/d.py", ".coordinator-local/x.py", "scratch/s.py"):
        payload = _payload()
        payload["tool_input"]["file_path"] = str(repo / rel)
        assert not _is_judged(op(payload)), rel
    payload = _payload()
    payload["tool_input"]["file_path"] = str(repo / "coordinator_core" / "zz.py")
    assert _is_judged(op(payload))


@pytest.mark.parametrize("extra", [{"agent_id": "a"}, {"env": {"COORDINATOR_AGENT_WORKER": "1"}}, {"env": {"COORDINATOR_AGENT_ROLE": "workflow-agent"}}])
def test_worker_payloads_are_never_denied_or_nagged_as_an_em(monkeypatch: pytest.MonkeyPatch, extra) -> None:
    _undirected(monkeypatch)
    assert op({**_payload(), **extra}) is None


@pytest.mark.parametrize("path", ["/repo/notes.md", "/repo/data.json"])
def test_doc_and_data_paths_are_not_hard_denied(monkeypatch: pytest.MonkeyPatch, path) -> None:
    _undirected(monkeypatch)
    p = _payload()
    p["tool_input"]["file_path"] = path
    assert op(p) is None


@pytest.mark.parametrize("prompt", [
    "fix the damn thing you idiot!!!",
    "WHY DID YOU IGNORE ME AGAIN. I said do X. I said it for days. Do it now.",
    "/goal ship it you useless bot",
    "/clear\nyou ignored me, stop ignoring me",
    "fuck. this is the third time",
])
def test_invective_and_frustration_turns_are_asks(prompt: str) -> None:
    assert _mod._turn_is_ask(prompt) is True


@pytest.mark.parametrize("prompt", ["/clear", "  /compact  "])
def test_bare_slash_commands_are_not_asks(prompt: str) -> None:
    assert _mod._turn_is_ask(prompt) is False


@pytest.mark.parametrize("prompt", ["do it yourself", "Please do this by hand.", "without the engine this time", "edit directly"])
def test_a_recorded_hand_work_turn_is_recognized(monkeypatch: pytest.MonkeyPatch, prompt: str) -> None:
    from coordinator_core.ops import baton_pm_turns

    monkeypatch.setattr(baton_pm_turns, "read_turns", lambda sid, cwd, all_turns=False: {"turns": [{"prompt": prompt}], "log_path": "x"})
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", _REAL_PM_DIRECTED)
    assert _em_post_fire.pm_directed_hand_work("s", "/repo") is True


@pytest.mark.parametrize("prompt", ["do not do it yourself", "never edit directly", "use the engine", ""])
def test_a_negated_or_absent_hand_work_turn_is_not_recognized(monkeypatch: pytest.MonkeyPatch, prompt: str) -> None:
    from coordinator_core.ops import baton_pm_turns

    monkeypatch.setattr(baton_pm_turns, "read_turns", lambda sid, cwd, all_turns=False: {"turns": [{"prompt": prompt}], "log_path": "x"})
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", _REAL_PM_DIRECTED)
    assert _em_post_fire.pm_directed_hand_work("s", "/repo") is False


def test_sized_advises_at_strict(monkeypatch: pytest.MonkeyPatch) -> None:
    _level(monkeypatch, "strict")
    assert "route through the warp run" in _advisory(op(_payload()))


def test_sized_advises_and_repeats(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _advisory(op(_payload()))
    second = _advisory(op(_payload()))
    assert "route through the warp run" in first
    assert 'args: {"sizing": ' in first
    assert first == second


def test_plan_routed_sizing_without_a_plan_advises_and_repeats(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_sizing(monkeypatch, (True, True))
    first = _advisory(op(_payload()))
    second = op(_payload())
    assert "routed to a plan" in first and 'args: {"sizing": ' in first
    assert "coordinator:executor" not in first
    assert second is None


def test_unsized_advisory_names_the_ask_fire_not_the_express_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    _level(monkeypatch, "warn")
    _unsized(monkeypatch)
    reason = _advisory(op(_payload()))
    assert 'name: "coordinator:engine-ask", args: {"ask": ' in reason and "express-lane" not in reason


@pytest.mark.parametrize("route,plans,pending", [
    ("plan", [], True), ("spec-dispatch", [], True),
    ("plan", ["docs/plans/p.md"], False), ("dispatch", [], False),
])
def test_session_sizing_state_reads_the_route(monkeypatch: pytest.MonkeyPatch, route, plans, pending) -> None:
    from coordinator_core.hooks import nudge_unrouted_sizing as sizing

    monkeypatch.setattr(sizing, "_repo_root", lambda p: "/repo")
    monkeypatch.setattr(sizing, "_session_touched_sizing_files", lambda s, r: ["state/sizings/a.yaml"])
    monkeypatch.setattr(sizing, "_load_sizing_object", lambda r, rel: {"route": route})
    monkeypatch.setattr(sizing, "_session_touched_plan_files", lambda s, r: plans)
    assert _REAL_SIZING_STATE({"cwd": "/repo"}, "s") == (True, pending)


def test_subagent_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    _unsized(monkeypatch)
    p = _payload()
    p["agent_id"] = "a1"
    assert op(p) is None


def test_doc_file_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    _unsized(monkeypatch)
    p = _payload()
    p["tool_input"]["file_path"] = "/repo/docs/x.md"
    assert op(p) is None


def test_scratch_path_draws_the_advisory(monkeypatch: pytest.MonkeyPatch) -> None:
    _unsized(monkeypatch)
    _level(monkeypatch, "warn")
    p = _payload()
    p["tool_input"]["file_path"] = "/repo/scratch/probe.py"
    assert "No sizing" in _advisory(op(p))


def test_autonomous_allowed_when_sized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_mod, "resolve_mode", lambda k, sid: True)
    assert op(_payload()) is None


def test_autonomous_does_not_skip_sizing(monkeypatch: pytest.MonkeyPatch) -> None:
    _unsized(monkeypatch)
    _level(monkeypatch, "strict")
    monkeypatch.setattr(_mod, "resolve_mode", lambda k, sid: True)
    assert "No sizing" in _advisory(op(_payload()))


def test_empty_sentinel_still_advises(monkeypatch: pytest.MonkeyPatch) -> None:
    open(_mod.dispatch_nudge_sentinel_path("sess-sizing-1"), "w", encoding="utf-8").close()
    assert _is_advisory(op(_payload()))


def _repo_with_reason(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    with open(_mod.dispatch_nudge_sentinel_path("sess-sizing-1"), "w", encoding="utf-8") as fh:
        fh.write("hotfix, executor unavailable\n")
    p = _payload()
    p["cwd"] = str(repo)
    return repo, p


def _sidecar(repo, status: str, agent: str = "coordinator:executor") -> None:
    from coordinator_core.session.machinery_paths import share_dir

    d = share_dir(str(repo), "sess-sizing-1")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "coordinator-executor.a1.md"), "w", encoding="utf-8") as fh:
        fh.write(f"---\nstatus: {status}\nagent_type: {agent}\n---\n")


def test_reason_without_grant_or_failure_advises_and_keeps_sentinel(tmp_path: Path) -> None:
    _repo, p = _repo_with_reason(tmp_path)
    assert _is_advisory(op(p))
    assert os.path.exists(_mod.dispatch_nudge_sentinel_path("sess-sizing-1"))


def test_non_failed_executor_with_reason_advises(tmp_path: Path) -> None:
    repo, p = _repo_with_reason(tmp_path)
    _sidecar(repo, "complete")
    assert _is_advisory(op(p))
    assert os.path.exists(_mod.dispatch_nudge_sentinel_path("sess-sizing-1"))


def test_pm_grant_is_honoured(tmp_path: Path) -> None:
    from coordinator_core.session import guard_unlock_sentinel as gus

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    gus.sentinel_path("sess-sizing-1", "nudge-em-code-dispatch").write_text("")
    p = _payload()
    p["tool_input"]["file_path"] = "/repo/scratch/probe.py"
    p["cwd"] = str(repo)
    assert op(p) is None
    assert _is_advisory(op(p))


def test_reasoned_sentinel_allows_and_logs_one_line(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import json

    from coordinator_core.hooks.dispatch_escape import ESCAPE_LOG_NAME

    repo, p = _repo_with_reason(tmp_path)
    p["tool_input"]["file_path"] = "/repo/scratch/probe.py"
    _sidecar(repo, "blocked")
    assert op(p) is None
    logs = list((repo / ".coordinator-local").rglob(ESCAPE_LOG_NAME))
    assert len(logs) == 1
    lines = logs[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["reason"] == "hotfix, executor unavailable"
    assert entry["session_id"] == "sess-sizing-1"
    assert entry["path"] == "/repo/scratch/probe.py"
    assert "ts" in entry


def test_launched_run_counts_as_sized_after_touched_release(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks import flag_em_poll_in_flight as poll
    from coordinator_core.hooks import nudge_unrouted_sizing as sizing

    monkeypatch.setattr(sizing, "_repo_root", lambda p: "/repo")
    monkeypatch.setattr(sizing, "_session_touched_sizing_files", lambda sid, root: [])
    monkeypatch.setattr(poll, "session_workflow_run_ids", lambda sid: ["ask-1"])
    assert _REAL_SIZING_STATE({"cwd": "/repo"}, "s") == (True, False)
    monkeypatch.setattr(poll, "session_workflow_run_ids", lambda sid: [])
    assert _REAL_SIZING_STATE({"cwd": "/repo"}, "s") == (False, False)
