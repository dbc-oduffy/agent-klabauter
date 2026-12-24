"""A guard chain that runs out of time never answers an empty allow for a shell command: what the door
refuses without a verdict is refused, anything else is allowed with a visible notice. The same holds when
a git lookup of the destructive-git checks got no answer in time.

Commands are question text; nothing runs them.
"""

import time

import pytest

from coordinator_core.bash_guards import _dc_git_probe
from coordinator_core.bash_guards import dispatch
from coordinator_core.hooks import _preuse_phases as pp
from coordinator_core.hooks import event_dispatch as ed
from coordinator_core.warm import residency
from coordinator_core.hooks import preuse_bash_dispatch  # noqa: F401 -- its import is not part of the deadline under test

_REFUSED = ["git push origin main", "git branch -D topic", "git stash drop"]
_TOLD = ["ls -la", "rm -rf build"]


def _ask(command, cwd, tool="Bash", event="PreToolUse"):
    return ed.dispatch_event(
        {"hook_event_name": event, "tool_name": tool, "tool_input": {"command": command}, "session_id": "late", "cwd": str(cwd)}
    )


def _refused(out):
    hso = out.get("hookSpecificOutput", {})
    return hso.get("permissionDecision") == "deny" and hso.get("permissionDecisionReason", "")


def _told(out):
    return "not evaluated" in out.get("systemMessage", "") and "permissionDecision" not in out["hookSpecificOutput"]


@pytest.fixture
def stalled(monkeypatch):
    monkeypatch.setattr(pp, "_door_deadline_s", lambda: 1.0)
    monkeypatch.setattr(dispatch, "evaluate_payload_json", lambda *_a, **_k: time.sleep(3.0))


@pytest.mark.parametrize("command", _REFUSED)
def test_a_late_chain_refuses_what_the_door_refuses(stalled, tmp_path, command):
    out = _ask(command, tmp_path)
    assert command in (_refused(out) or ""), out
    assert "retry once the engine answers" in _refused(out)


@pytest.mark.parametrize("command", ["rm -rf /*", "sudo rm -rf /", "rm -rf /"])
@pytest.mark.parametrize("where", ["in-the-guards", "before-them"])
def test_a_late_chain_refuses_a_root_delete(monkeypatch, stalled, tmp_path, command, where):
    """Klabauter 4.4.2 answered an empty allow here, with nothing in any log."""
    if where == "before-them":
        monkeypatch.setattr(ed, "_chain", lambda _event: time.sleep(3.0))
    assert "BLOCKED: recursive delete of" in (_refused(_ask(command, tmp_path)) or "")


@pytest.mark.parametrize("command", [
    'git commit -m "do not git push yet"', 'git commit -m "first; git push later"', "git commit -m 'a && git push'",
    'git commit -m "drop: git stash drop | git branch -D old"', "git commit -m \"$(cat <<'EOF'\nx; git push\nEOF\n)\"",
    "git log --grep 'git push'", "echo git push", "ls # later; git push",
])
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_a_late_chain_allows_a_command_that_only_names_one(stalled, tmp_path, command, tool):
    assert _told(_ask(command, tmp_path, tool))


@pytest.mark.parametrize("command", ['x="$(git push)"', "bash -c 'git push'", 'git commit -m "a" && GIT -C sub push'])
def test_a_late_chain_refuses_one_that_runs_elsewhere_in_the_command(stalled, tmp_path, command):
    assert _refused(_ask(command, tmp_path))


@pytest.mark.parametrize("command", _TOLD)
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_a_late_chain_says_that_it_allowed_unjudged(stalled, tmp_path, command, tool):
    out = _ask(command, tmp_path, tool)
    assert _told(out), out


def test_a_late_chain_of_another_event_stays_silent(monkeypatch, tmp_path):
    monkeypatch.setattr(pp, "_door_deadline_s", lambda: 0.3)
    monkeypatch.setattr(ed, "_call_op", lambda *_a: time.sleep(1.0))
    assert _ask("git push", tmp_path, event="PostToolUse") == {}


@pytest.fixture(params=["budget_spent", "timed_out"])
def silent_git(request, monkeypatch, tmp_path):
    """No git lookup answers: none may start, or each one times out."""
    if request.param == "budget_spent":
        monkeypatch.setattr(_dc_git_probe, "_GIT_PROBE_BUDGET_SECONDS", 0.0)
    else:
        def _timeout(*_a, **_k):
            raise _dc_git_probe.subprocess.TimeoutExpired("git", 2.0)

        monkeypatch.setattr(_dc_git_probe.subprocess, "run", _timeout)
    return request.param


def test_an_unanswered_reset_lookup_is_told(silent_git, tmp_path):
    out = _ask("git reset --soft HEAD~1 && git reset --keep HEAD~1", tmp_path)
    assert _told(out), out


@pytest.mark.parametrize("engine", [True, False])
def test_an_unanswered_clean_lookup_is_no_silent_allow(silent_git, tmp_path, monkeypatch, engine):
    monkeypatch.setattr(residency, "_serving", engine)
    monkeypatch.setattr(residency, "_resident", False)
    out = _ask("git clean -fd", tmp_path)
    if silent_git == "timed_out":
        assert "timed out" in (_refused(out) or ""), out
    else:
        assert "no verdict in time" in (_refused(out) or "") if engine else _told(out), out


def test_an_unanswered_branch_lookup_is_refused(silent_git, tmp_path):
    out = _ask("git branch -D topic", tmp_path)
    assert _refused(out), out


def test_a_refusal_made_from_the_text_alone_still_wins(silent_git, tmp_path, monkeypatch):
    """The first check's lookup goes unanswered; the refusal comes from a later check that needs none."""
    def _text_only(*_a, **_k):
        _dc_git_probe._git_probe_unanswered.set(True)
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": "BLOCKED by its text"}}

    monkeypatch.setattr(dispatch, "_evaluate_payload_json_budgeted", _text_only)
    out = _ask("git reset --keep HEAD~1", tmp_path)
    assert _refused(out) == "BLOCKED by its text" and "not evaluated" not in str(out)


_KEEP = "git reset --keep HEAD~1"


def test_an_unanswered_lookup_does_not_lose_the_legs_after_the_chain(silent_git, tmp_path, monkeypatch):
    said = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": "survey first"}}
    monkeypatch.setattr(preuse_bash_dispatch, "_prefire_deny", lambda _params: said)
    assert _refused(_ask(_KEEP, tmp_path)) == "survey first"


def test_an_unanswered_lookup_keeps_the_chains_rewrite_and_the_later_ops(silent_git, tmp_path, monkeypatch):
    def _rewrites(*_a, **_k):
        _dc_git_probe._git_probe_unanswered.set(True)
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "from the chain",
                                       "updatedInput": {"command": "rewritten"}}}

    monkeypatch.setattr(dispatch, "_evaluate_payload_json_budgeted", _rewrites)
    asked: list = []
    real = ed._call_op
    monkeypatch.setattr(ed, "_call_op", lambda op, event: asked.append(op) or real(op, event))
    out = _ask(_KEEP, tmp_path)
    hso = out["hookSpecificOutput"]
    assert _told(out) and "from the chain" in hso["additionalContext"]
    assert hso["updatedInput"] == {"command": "rewritten"}
    assert "hooks.preuse_bash_bulk_cpu_priority" in asked


def test_a_command_that_needs_no_lookup_stays_silent(silent_git, tmp_path):
    assert "not evaluated" not in str(_ask("ls -la", tmp_path))
