"""Family parity: the main EM's unsized hand write draws the engine-promotion nag on every host family.

Claude is driven through `write_guards.nudge_em_code_dispatch.check` (Edit/Write) and
`guard_xs_lane_shell_write.check` (shell); codex, grok, agy and mistral (vibe) through `shim.decide`,
on both shim branches (degrade: the warm dial returns nothing; warm: the engine answers through
`_warm_answer`). Every case runs in a tmp_path git repo that is not this one, with a session whose
only recorded PM turn is `/goal fix the parser`.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import zlib
from pathlib import Path

import pytest

from coordinator_core import warp_fire
from coordinator_core.bash_guards import guard_xs_lane_shell_write as shell_guard
from coordinator_core.host_hooks import shim
from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import nudge_em_code_dispatch as nudge_mod
from coordinator_core.write_guards import nudge_em_code_dispatch as write_guard

NUDGE = "No sizing this session."
FIRST_EDIT_NAG = "Engine-first reminder: the ask goes to the engine"
BUDGET = "XS budget spent"
GOAL_TURN = "/goal fix the parser"
FAMILIES = ["claude", "codex", "grok", "agy", "mistral"]
SHIM_FAMILIES = ["codex", "grok", "agy", "mistral"]
_HOST_ENV = (
    "COORDINATOR_AGENT_PROVIDER", "COORDINATOR_AGENT_VENDOR", "COORDINATOR_AGENT_ROLE", "CODEX_THREAD_ID",
    "ANTIGRAVITY_CONVERSATION_ID", "AGY_SESSION_ID", "COORDINATOR_SESSION_ID",
)


def _obj(git: Path, kind: str, payload: bytes) -> str:
    raw = f"{kind} {len(payload)}".encode() + b"\0" + payload
    sha = hashlib.sha1(raw).hexdigest()
    path = git / "objects" / sha[:2] / sha[2:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zlib.compress(raw))
    return sha


def _make_repo(root: Path, committed: bool) -> Path:
    """A hand-built git repo holding `pkg/parser.py`; `committed=False` leaves HEAD unborn, so no XS lane can open."""
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    text = "def parse(x):\n    return x\n"
    (root / "pkg").mkdir()
    (root / "pkg" / "parser.py").write_text(text)
    if committed:
        pkg = _obj(git, "tree", b"100644 parser.py\0" + bytes.fromhex(_obj(git, "blob", text.encode())))
        tree = _obj(git, "tree", b"40000 pkg\0" + bytes.fromhex(pkg))
        sha = _obj(git, "commit", f"tree {tree}\nauthor a <a@b> 0 +0000\ncommitter a <a@b> 0 +0000\n\nm\n".encode())
        (git / "refs" / "heads" / "main").write_text(sha + "\n")
    return root


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.session_baton import store

    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    for mod in (nudge_mod, leaf):
        monkeypatch.setattr(mod, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
        monkeypatch.setattr(mod, "_session_sizing_state", lambda payload, sid: (False, False))
    monkeypatch.setattr(store, "baton_dir", lambda sid, cwd=None: tmp_path / "hub" / sid)
    monkeypatch.setattr(warp_fire, "_counter_dir", lambda: tmp_path / "nag-counters")
    for key in _HOST_ENV:
        monkeypatch.delenv(key, raising=False)
    from coordinator_core.warm import telemetry

    monkeypatch.setattr(telemetry, "record_degrade", lambda **kw: None)


def _seed_goal_turn(tmp_path: Path, sid: str) -> None:
    from coordinator_core.ops import baton_pm_turns

    (tmp_path / "hub" / sid).mkdir(parents=True)
    assert baton_pm_turns.append_turn(GOAL_TURN, session_id=sid)["ok"]


def _spell(path: Path, shape: str) -> str:
    """`forward`: the `C:/...` form Claude on Windows emits; `native`: `str(path)`, backslashes and drive letter on Windows."""
    return path.as_posix() if shape == "forward" else str(path)


_SHAPES = ["forward", "native"]
_BIG_BODY = "".join(f"    value_{i} = compute({i})\n" for i in range(45))


def _edit_input(file_path: str, tool: str, repo_state: str) -> dict:
    big = repo_state == "committed"
    body = _BIG_BODY if big else "    return normalize(x).strip()\n"
    if tool == "Edit":
        return {"file_path": file_path, "old_string": "    return x\n", "new_string": body}
    return {"file_path": file_path, "content": "def parse(x):\n" + body}


def _plus(text: str) -> str:
    return "\n".join("+" + line for line in text.splitlines())


def _codex_patch(tool: str, tool_input: dict) -> str:
    """The native `apply_patch` text for an Edit (`Update File`) or Write (`Add File`) of `tool_input`."""
    if tool == "Edit":
        hunk = f"*** Update File: {tool_input['file_path']}\n@@\n-{tool_input['old_string'].rstrip(chr(10))}\n{_plus(tool_input['new_string'])}"
    else:
        hunk = f"*** Add File: {tool_input['file_path']}\n{_plus(tool_input['content'])}"
    return f"*** Begin Patch\n{hunk}\n*** End Patch"


def _payload(family: str, sid: str, cwd: str, tool: str, tool_input: dict, subagent: bool = False) -> dict:
    """One host-shaped PreToolUse payload for `tool` (`Edit`, `Write` or `Bash`); codex files arrive as `apply_patch`."""
    if family == "codex" and tool in ("Edit", "Write"):
        payload = {"hook_event_name": "PreToolUse", "session_id": sid, "cwd": cwd, "tool_name": "apply_patch",
                   "tool_input": {"command": _codex_patch(tool, tool_input)}}
        if subagent:
            payload["agent_id"] = "sub-1"
        return payload
    if family in ("claude", "codex"):
        name = {"Edit": "Edit", "Write": "Write", "Bash": "exec_command" if family == "codex" else "Bash"}[tool]
        payload = {"hook_event_name": "PreToolUse", "session_id": sid, "cwd": cwd, "tool_name": name, "tool_input": tool_input}
        if subagent:
            payload["agent_id"] = "sub-1"
        return payload
    if family == "grok":
        name = {"Edit": "edit_file", "Write": "write_file", "Bash": "run_command"}[tool]
        payload = {"hook_event_name": "PreToolUse", "session_id": sid, "cwd": cwd, "tool_name": name, "tool_input": tool_input}
        if subagent:
            payload["subagentType"] = "executor"
        return payload
    if family == "mistral":
        name = {"Edit": "file_system.edit", "Write": "file_system.write_file", "Bash": "bash"}[tool]
        payload = {"hook_event_name": "pre_tool", "session_id": sid, "cwd": cwd, "tool_name": name, "tool_input": tool_input}
        if subagent:
            payload["parent_session_id"] = "parent-1"
        return payload
    if tool == "Bash":
        call = {"name": "run_command", "args": {"CommandLine": tool_input["command"]}}
    elif tool == "Edit":
        call = {"name": "edit_file", "args": {"TargetFile": tool_input["file_path"],
                                              "Target": tool_input["old_string"], "Replacement": tool_input["new_string"]}}
    else:
        call = {"name": "write_file", "args": {"TargetFile": tool_input["file_path"], "Content": tool_input["content"]}}
    payload = {"conversationId": sid, "workspacePaths": [cwd], "toolCall": call}
    if subagent:
        payload["agentId"] = "sub-1"
    return payload


def _warm_engine(request: dict):
    """A warm engine that runs the Claude write chain's nag guard on the framed payload, as the real one does."""
    from coordinator_core.host_hooks.tool_policy import _merge

    result = write_guard.check(dict(request["params"]["payload"]))
    return {"result": (_merge([result], []) or {}) if result else {}}


def _drive_shim(monkeypatch: pytest.MonkeyPatch, family: str, branch: str, payload: dict) -> str:
    # invariant: the degrade branch's cold chain misses the host's 500ms wall, so it never answers here.
    monkeypatch.setattr(shim, "_cold_verdict", lambda event, engine_event: None)
    monkeypatch.setattr(shim, "_dial", (lambda request: None) if branch == "degrade" else _warm_engine)
    return json.dumps(shim.decide(family, payload), default=str)


def _drive_claude_write(payload: dict) -> str:
    result = write_guard.check(payload)
    return json.dumps(result, default=str) if result else ""


@pytest.mark.parametrize("shape", _SHAPES)
@pytest.mark.parametrize("branch", ["degrade", "warm"])
@pytest.mark.parametrize("tool", ["Edit", "Write"])
@pytest.mark.parametrize("family", FAMILIES)
def test_unsized_goal_session_edit_or_write_draws_the_nudge(monkeypatch, tmp_path, family, tool, branch, shape):
    if family == "claude" and branch == "warm":
        pytest.skip("Claude has no shim; its one path is write_guards.check")
    repo = _make_repo(tmp_path / "repo", committed=False)
    sid = f"par-{family}-{tool.lower()}"
    _seed_goal_turn(tmp_path, sid)
    file_path = _spell(repo / "pkg" / "parser.py", shape)
    payload = _payload(family, sid, _spell(repo, shape), tool, _edit_input(file_path, tool, "unborn"))
    text = _drive_claude_write(payload) if family == "claude" else _drive_shim(monkeypatch, family, branch, payload)
    assert NUDGE in text or FIRST_EDIT_NAG in text, f"{family} {tool} {branch}: no nag in {text!r}"


@pytest.mark.parametrize("shape", _SHAPES)
@pytest.mark.parametrize("branch", ["degrade", "warm"])
@pytest.mark.parametrize("tool", ["Edit", "Write"])
@pytest.mark.parametrize("family", FAMILIES)
def test_committed_repo_over_budget_write_is_advised_on_every_family(monkeypatch, tmp_path, family, tool, branch, shape):
    if family == "claude" and branch == "warm":
        pytest.skip("Claude has no shim; its one path is write_guards.check")
    monkeypatch.setattr(leaf._em_post_fire, "hand_work_admitted", lambda root, sid, cwd=None: True)
    repo = _make_repo(tmp_path / "repo", committed=True)
    sid = f"par-{family}-{tool.lower()}-big"
    _seed_goal_turn(tmp_path, sid)
    file_path = _spell(repo / "pkg" / "parser.py", shape)
    payload = _payload(family, sid, _spell(repo, shape), tool, _edit_input(file_path, tool, "committed"))
    text = _drive_claude_write(payload) if family == "claude" else _drive_shim(monkeypatch, family, branch, payload)
    assert BUDGET in text, f"{family} {tool} {branch}: no budget advisory in {text!r}"


def _heredoc(path: Path) -> str:
    return f"cat > {path.as_posix()} <<'EOF'\n{_BIG_BODY}EOF"


@pytest.mark.parametrize("family", FAMILIES)
def test_shell_write_over_budget_reaches_the_family(monkeypatch, tmp_path, family):
    monkeypatch.setattr(leaf._em_post_fire, "hand_work_admitted", lambda root, sid, cwd=None: True)
    repo = _make_repo(tmp_path / "repo", committed=True)
    sid = f"par-{family}-shell"
    _seed_goal_turn(tmp_path, sid)
    command = _heredoc(repo / "pkg" / "fresh.py")
    cwd = str(repo)
    if family == "claude":
        from coordinator_core import guard_advisory_counter as counter

        fires: list = []
        monkeypatch.setattr(counter, "record_advisory_fire", lambda name, session, where=None: fires.append((name, session)))
        payload = _payload(family, sid, cwd, "Bash", {"command": command})
        assert shell_guard.check(command, sid, cwd, payload) is None
        assert ("xs-lane-shell-write", sid) in fires
        return
    payload = _payload(family, sid, cwd, "Bash", {"command": command})
    # degrade branch only: the warm engine's own shell chain is not driven here.
    text = _drive_shim(monkeypatch, family, "degrade", payload)
    assert BUDGET in text or NUDGE in text, f"{family} shell write: no advisory in {text!r}"


@pytest.mark.parametrize("branch", ["degrade", "warm"])
@pytest.mark.parametrize("tool", ["Edit", "Write"])
@pytest.mark.parametrize("family", FAMILIES)
def test_subagent_write_draws_no_nag(monkeypatch, tmp_path, family, tool, branch):
    if family == "claude" and branch == "warm":
        pytest.skip("Claude has no shim; its one path is write_guards.check")
    repo = _make_repo(tmp_path / "repo", committed=False)
    sid = f"par-{family}-{tool.lower()}-sub"
    _seed_goal_turn(tmp_path, sid)
    file_path = _spell(repo / "pkg" / "parser.py", "forward")
    payload = _payload(family, sid, str(repo), tool, _edit_input(file_path, tool, "unborn"), subagent=True)
    text = _drive_claude_write(payload) if family == "claude" else _drive_shim(monkeypatch, family, branch, payload)
    assert NUDGE not in text and BUDGET not in text, f"{family} subagent {tool} {branch}: nagged: {text!r}"
    assert '"deny"' not in text


@pytest.mark.parametrize("family", SHIM_FAMILIES)
def test_subagent_shell_write_draws_no_nag(monkeypatch, tmp_path, family):
    repo = _make_repo(tmp_path / "repo", committed=True)
    sid = f"par-{family}-shell-sub"
    _seed_goal_turn(tmp_path, sid)
    payload = _payload(family, sid, str(repo), "Bash", {"command": _heredoc(repo / "pkg" / "fresh.py")}, subagent=True)
    text = _drive_shim(monkeypatch, family, "degrade", payload)
    assert NUDGE not in text and BUDGET not in text, f"{family} subagent shell: nagged: {text!r}"
