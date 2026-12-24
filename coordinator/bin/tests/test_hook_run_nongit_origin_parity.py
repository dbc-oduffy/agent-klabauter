"""hook-run supplies a cold-path-parity origin for worktree-scoped ops outside a git tree."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parents[1]
_OP = "hooks.agent_postuse_dispatch"
_NONE_SCOPED_OP = "hooks.dispatch_event"


@pytest.fixture
def hook_run(monkeypatch):
    spec = importlib.util.spec_from_file_location("hook_run_nongit_under_test", _BIN / "hook-run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    if str(_BIN / "lib") not in sys.path:
        monkeypatch.syspath_prepend(str(_BIN / "lib"))
    import cc_invoke
    import coordinator_core.ipc as ipc

    seen = {}

    def _capture(op, params, origin_worktree=None):
        seen["origin"] = origin_worktree
        seen["called"] = True
        return {}

    monkeypatch.setenv("COORDINATOR_HOOK_CONTEXT", "0")
    monkeypatch.setattr(cc_invoke, "require_dispatch_engine_on_path", lambda: None)
    monkeypatch.setattr(ipc, "dispatch_from_hook", _capture)
    return mod, seen


def _run(mod, monkeypatch, event):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    assert mod.main(["hook-run", _OP]) == 0
    return out.getvalue()


def _event(**extra):
    return {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}, **extra}


def test_non_git_cwd_dispatches_with_a_git_origin_from_the_fallback_chain(hook_run, monkeypatch, tmp_path):
    mod, seen = hook_run
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    nongit = tmp_path / "nongit"
    nongit.mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    _run(mod, monkeypatch, _event(cwd=str(nongit)))
    assert seen["called"] is True
    assert Path(seen["origin"]).resolve() == project.resolve()


def _isolated_non_git(tmp_path):
    """A directory with no `.git` in it or in any ancestor the walk reaches (a bare tmp_path under the
    system temp root); fail loudly rather than pass vacuously if the box's temp root sits in a repo."""
    from coordinator_core.git.repo_root import show_toplevel

    nongit = tmp_path / "nongit"
    nongit.mkdir()
    if show_toplevel(str(nongit)):
        pytest.skip("temp root sits inside a git worktree on this box")
    return nongit


def test_read_from_a_non_git_cwd_emits_empty_and_never_dispatches(hook_run, monkeypatch, tmp_path):
    mod, seen = hook_run
    nongit = _isolated_non_git(tmp_path)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(nongit)
    out = _run(mod, monkeypatch, _event(cwd=str(nongit)))
    assert json.loads(out) == {}
    assert "called" not in seen
    assert "unreachable" not in out and "hookSpecificOutput" not in out


def test_none_scoped_op_dispatches_from_a_cwd_with_no_git_worktree_and_no_project_dir(hook_run, monkeypatch, tmp_path):
    mod, seen = hook_run
    nongit = _isolated_non_git(tmp_path)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(nongit)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_event(cwd=str(nongit)))))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    assert mod.main(["hook-run", _NONE_SCOPED_OP]) == 0
    assert seen["called"] is True
    assert seen["origin"] is None


def test_dispatch_event_is_none_scoped_and_the_gated_op_stays_common_dir():
    from coordinator_core.op_scopes import OP_KEY_SCOPE, WORKTREE_SCOPED_OPS

    assert OP_KEY_SCOPE[_NONE_SCOPED_OP] == "none"
    assert _NONE_SCOPED_OP not in WORKTREE_SCOPED_OPS
    assert _OP in WORKTREE_SCOPED_OPS


def test_non_git_origin_never_resolves_to_the_door_repo(hook_run, monkeypatch, tmp_path):
    mod, seen = hook_run
    nongit = _isolated_non_git(tmp_path)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(nongit)
    _run(mod, monkeypatch, _event(cwd=str(nongit)))
    assert seen.get("origin") is None


def test_truncated_submission_without_cwd_dispatches_via_the_project_dir(hook_run, monkeypatch, tmp_path):
    mod, seen = hook_run
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    nongit = _isolated_non_git(tmp_path)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    monkeypatch.chdir(nongit)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"tool_name":"Workflow","tool_input":{"name":"coordinator:engine-ask","args":{"ask":"cut mid'))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    assert mod.main(["hook-run", _OP]) == 0
    assert seen["called"] is True
    assert Path(seen["origin"]).resolve() == project.resolve()


def test_truncated_submission_without_cwd_dispatches_via_the_process_cwd(hook_run, monkeypatch, tmp_path):
    mod, seen = hook_run
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(project)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"tool_name":"Workflow","tool_input":{"name":"coordinator:engine-ask","args":{"ask":"cut mid'))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    assert mod.main(["hook-run", _OP]) == 0
    assert seen["called"] is True
    assert Path(seen["origin"]).resolve() == project.resolve()


def test_post_tool_use_from_a_non_git_cwd_prints_nothing_beyond_empty(hook_run, monkeypatch, tmp_path):
    mod, seen = hook_run
    nongit = _isolated_non_git(tmp_path)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(nongit)
    event = {"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {}, "cwd": str(nongit)}
    out = _run(mod, monkeypatch, event)
    assert out.strip() in ("", "{}")
    assert "called" not in seen


def test_git_cwd_still_resolves_the_worktree_toplevel(hook_run, monkeypatch, tmp_path):
    mod, seen = hook_run
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    _run(mod, monkeypatch, _event(cwd=str(sub)))
    assert Path(seen["origin"]).resolve() == tmp_path.resolve()


def test_missing_cwd_falls_back_to_the_project_dir(hook_run, monkeypatch, tmp_path):
    mod, seen = hook_run
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    _run(mod, monkeypatch, _event())
    assert Path(seen["origin"]).resolve() == tmp_path.resolve()


def test_no_origin_resolvable_emits_empty_and_never_dispatches(hook_run, monkeypatch, capsys):
    mod, seen = hook_run
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)

    import coordinator_core.git.repo_root as repo_root

    monkeypatch.setattr(repo_root, "show_toplevel", lambda cwd=None: None)
    out = _run(mod, monkeypatch, _event())
    assert "called" not in seen
    assert json.loads(out) == {}
    assert "no origin worktree resolvable" in capsys.readouterr().err


def test_no_origin_resolvable_in_advisory_mode_returns_zero_named_on_stderr(hook_run, monkeypatch, capsys):
    mod, seen = hook_run
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)

    import coordinator_core.git.repo_root as repo_root

    monkeypatch.setattr(repo_root, "show_toplevel", lambda cwd=None: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_event())))
    assert mod.main(["hook-run", "--advisory", _OP]) == 0
    assert "called" not in seen
    assert "no origin worktree resolvable" in capsys.readouterr().err


def test_non_string_cwd_falls_back_to_the_project_dir(hook_run, monkeypatch, tmp_path):
    mod, seen = hook_run
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    _run(mod, monkeypatch, _event(cwd=123))
    assert Path(seen["origin"]).resolve() == tmp_path.resolve()


def _serve_through_dispatch_event(monkeypatch, mod, event):
    import coordinator_core.ipc as ipc
    from coordinator_core.hooks.event_dispatch import dispatch_event

    monkeypatch.setattr(ipc, "dispatch_from_hook", lambda op, params, origin_worktree=None: dispatch_event(params["payload"]))
    monkeypatch.setattr(mod, "_ask_for_the_engine_back", lambda: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    assert mod.main(["hook-run", _NONE_SCOPED_OP]) == 0
    return out.getvalue()


def test_precompact_prints_the_steering_line_alone(hook_run, monkeypatch):
    mod, _ = hook_run
    from coordinator_core.hooks import context_pressure_precompact as pre

    monkeypatch.setattr(pre, "run", lambda raw: "PM turns: here")
    assert _serve_through_dispatch_event(monkeypatch, mod, {"hook_event_name": "PreCompact"}) == "PM turns: here"


def test_precompact_with_nothing_to_say_prints_nothing(hook_run, monkeypatch):
    mod, _ = hook_run
    from coordinator_core.hooks import context_pressure_precompact as pre

    monkeypatch.setattr(pre, "run", lambda raw: "")
    assert _serve_through_dispatch_event(monkeypatch, mod, {"hook_event_name": "PreCompact"}) == ""


def test_subagent_start_answer_stays_one_line_of_json(hook_run, monkeypatch):
    mod, _ = hook_run
    from coordinator_core.hooks import subagent_start_leg as leg

    answer = {"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": "role"}}
    monkeypatch.setattr(leg, "subagent_start_answer", lambda event, text="": answer)
    out = _serve_through_dispatch_event(monkeypatch, mod, {"hook_event_name": "SubagentStart"})
    assert out.count("\n") == 1 and out.endswith("\n") and json.loads(out)["hookSpecificOutput"]["additionalContext"].startswith("role")


def test_an_engine_without_render_stdout_still_delivers_the_deny(hook_run, monkeypatch):
    mod, _ = hook_run
    import coordinator_core._hook_envelope as envelope
    import coordinator_core.ipc as ipc

    deny = envelope.deny("PreToolUse", "no")
    monkeypatch.delattr(envelope, "render_stdout")
    monkeypatch.setattr(ipc, "dispatch_from_hook", lambda op, params, origin_worktree=None: deny)
    monkeypatch.setattr(mod, "_ask_for_the_engine_back", lambda: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_event())))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    assert mod.main(["hook-run", _NONE_SCOPED_OP]) == 0
    assert json.loads(out.getvalue()) == deny
