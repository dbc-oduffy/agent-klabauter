"""Only ask about the text. No shell runs a removal or a substitution."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core import protected_rm_target
from coordinator_core.bash_guards import _dc_rm, dispatch
from coordinator_core.hooks.event_dispatch import dispatch_event
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.testing import git_setup
from coordinator_core.warm.tests.storage_root_forms import open_ground

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture
def ground(tmp_path: Path, monkeypatch):
    with open_ground(tmp_path, monkeypatch) as base:
        home, repo, reg = base / "user", base / "repo", base / "user/settings/machine-local"
        for folder in (reg, repo / "state", repo / "docs", repo / "build", base / "keep me",
                       base / "builds/job", base / "work/job", home / "Documents"):
            folder.mkdir(parents=True)
        for folder in ("state/handoffs", "docs/plans"):
            (repo / folder).mkdir()
            (repo / folder / "record.md").write_text("only copy")
        git_setup.run(["git", "init", "-q"], cwd=str(repo), check=True, capture_output=True)
        (repo / "tracked").write_text("in the index")
        git_setup.run(["git", "add", "tracked"], cwd=str(repo), check=True, capture_output=True)
        reg.joinpath("registry.local.toml").write_text(
            f"[paths]\nprotected_roots = ['{base.as_posix()}/keep me', '{home.as_posix()}/Documents']\n"
            f"scratch_root = '{base.as_posix()}/work'\nbuild_root = '{base.as_posix()}/builds'\n", encoding="utf-8")
        for key in ("HOME", "USERPROFILE", "CLAUDE_HOME"):
            monkeypatch.setenv(key, home.as_posix())
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", reg.parent.as_posix())
        monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", reg.as_posix())
        monkeypatch.setenv("SCRATCH_ROOT", (base / "work").as_posix())
        monkeypatch.setenv("BUILD_ROOT", (base / "builds").as_posix())
        for key in ("COORDINATOR_ALLOW_RM", "UNKNOWN_DIR", "DIR", "X", "dst"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.chdir(repo)
        monkeypatch.setattr(_dc_rm, "_rm_flush_touch", lambda *_a, **_k: None)
        yield repo


def _payload(repo, command, tool, worker=False):
    command = command.replace("KEEP", (repo.parent / "keep me").as_posix()).replace("REPO", repo.as_posix())
    event = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": command},
             "cwd": str(repo), "session_id": "00000000-0000-0000-0000-000000000001"}
    if worker:
        event.update(agent_id="deadbeef0123", agent_type="coordinator:executor")
    return event


_BASH = [
    ('rm -rf state', True),
    ('rm -rf docs', True),
    ('x="KEEP"; rm -rf "$x"', True),
    ('x=state; rm -rf "$x"', True),
    ('x=REPO/state; rm -rf $x', True),
    ('x="REPO"; rm -rf "$x"', True),
    ('export a=REPO; b="$a"; local d="${b}/state"; rm -rf "$d"', True),
    ('x="$HOME"; rm -rf "$x"', True),
    ('DIR=build; rm -rf "$DIR"/*', False),
    ('d=build; rm -rf "${d}/out"', False),
    ('d=""; rm -rf "$d/state"', False),
    ('d=build; d=$(other); rm -rf "$d"', True),
    ('d="$(mktemp -d)"; rm -rf "$d"', False),
    ('d=$(mktemp -d -p "$TMPDIR"); rm -rf "$d"', False),
    ('u=state; (u=build); rm -rf "$u"', True),
    ('d=state; echo ignored | d=build; rm -rf "$d"', True),
    ('d=state; rm -rf "$d"; d=build; rm -rf "$d"', True),
    ('ls build | xargs rm -rf', False),
    ('echo "REPO" | xargs rm -rf', True),
    ('find build -print0 | xargs -0 rm -rf', False),
    ('dst=build; ls "$dst" | xargs rm -rf', False),
    ('x=docs; rm -rf "${x}"', True),
    ('export a=REPO; local b="${a}/docs"; c="$b"; rm -r "$c"', True),
    ('d=build; d=state; rm -rf "$d"; d=build', True),
    ('for d in build state; do rm -rf "$d"; done', True),
    ('ls "KEEP" | xargs rm -rf', True),
    ('echo "KEEP" | xargs -n 1 rm -rf', True),
    ('ls state | xargs rm -rf', True),
    ('find state -print0 | xargs -0 rm -rf', True),
    ('rm -rf "$UNKNOWN_DIR/"*', True),
    ('rm -rf "$UNKNOWN_DIR/state"', True),
    ('rm -rf "$UNKNOWN_DIR"', True),
    ('d=""; rm -rf "$d/"*', True),
    ('d=""; rm -rf "$d/build"', False),
    ('rm -rf "$HOME"', True),
    ('rm -rf "$HOME/out"', False),
    ('rm -rf "$TMPDIR/out"', False),
    ('rm -rf "$BUILD_ROOT/job"', False),
    ('rm -rf "$SCRATCH_ROOT/job"', False),
    ('d=state; d=build; rm -rf "$d"', False),
    ('d=$(mktemp -d); rm -rf "$d"', False),
    ('d=$(mktemp); rm -rf "$d"', False),
    ('d=$(mktemp -d); rm -rf "$d/../../repo/state"', True),
    ('d=$(some_command); rm -rf "$d"', True),
    ('d=build; read d; rm -rf "$d"', True),
    ('for d in $(some_command); do rm -rf "$d"; done', True),
    ('for d in build/a build/b; do rm -rf "$d"; done', False),
    ('printf "text" | xargs rm -rf', False),
    ('cat names | xargs rm -rf', True),
    ('rm -rf "${UNKNOWN_DIR:?}"/*', False),
    ('rm "$UNKNOWN_DIR"', False),
    ("git grep -e 'ls state | xargs rm -rf' -- docs", False),
    ("echo 'x=state; rm -rf $x'", False),
    ("rm -rf '$UNKNOWN_DIR'", False),
    ("cat >note <<'EOF'\nrm -rf $UNKNOWN_DIR\nEOF", False),
]

_PS = [
    ("$x='KEEP'; Remove-Item -Recurse -Force $x", True),
    ("$x='REPO'; Remove-Item -Recurse -Force $x", True),
    ("$x='state'; $x='build'; Remove-Item -Recurse -Force $x", False),
    ("$x='build'; $x='state'; Remove-Item -Recurse -Force $x", True),
    ("$a='REPO'; $b=$a; $d=\"$b/docs\"; Remove-Item $d -Recurse", True),
    ("Get-Item REPO | Remove-Item -Recurse -Force", True),
    ("foreach ($d in @('build','state')) { Remove-Item -Recurse $d }", True),
    ("$dst=Get-Location; Remove-Item -Recurse $dst", True),
    ("$dst = Get-Location; Remove-Item -Recurse $dst", True),
    ("$x = 'state'; Remove-Item -LiteralPath $x -Recurse -Force", True),
    ("$x='build'; $y=$x; Remove-Item -Recurse -Force $y", False),
    ("Remove-Item -Recurse -Force $dst", True),
    ("Remove-Item -Recurse -Force $env:UNKNOWN_DIR/*", True),
    ("Remove-Item -Recurse -Force $env:USERPROFILE/x", False),
    ("Remove-Item -Recurse -Force $env:USERPROFILE/Documents", True),
    ("Get-ChildItem 'KEEP' | Remove-Item -Recurse -Force", True),
    ("Get-Item 'KEEP' | Remove-Item -Recurse -Force", True),
    ("'KEEP' | Remove-Item -Recurse -Force", True),
    ("Get-ChildItem state | Remove-Item -Recurse -Force", True),
    ("Get-Item build | Remove-Item -Recurse -Force", False),
    ("foreach ($d in 'build','state') { Remove-Item -Recurse $d }", True),
    ("foreach ($d in @('build/a','build/b')) { Remove-Item -Recurse $d }", False),
    ("Remove-Item -Recurse -WhatIf $dst", False),
    ("Remove-Item $dst", False),
    ("Write-Output 'Get-Item state | Remove-Item -Recurse'", False),
]
_CASES = [(tool, command, deny) for tool, rows in (("Bash", _BASH), ("Bash", _PS), ("PowerShell", _PS))
          for command, deny in rows]


def _measure(record_property, name, check):
    start = time.process_time_ns()
    result = check()
    record_property(name + "_cpu_us", (time.process_time_ns() - start) // 1000)
    decision = result.get("hookSpecificOutput", {}).get("permissionDecision") if isinstance(result, dict) else result
    record_property(name, "deny" if decision == "deny" or (decision and not isinstance(result, dict)) else "pass")
    return result


@pytest.mark.parametrize("tool,command,deny", _CASES)
def test_indirect_targets(ground, tool, command, deny, record_property):
    event = _payload(ground, command, tool)
    text = event["tool_input"]["command"]
    result = _measure(record_property, "engine", lambda: envelope_of(_dc_rm.check_destructive_rm(text, "ask", event)))
    fallback = _measure(record_property, "fallback", lambda: protected_rm_target.native_refusal(event))
    answers = {"engine": bool(result), "fallback": bool(fallback)}
    assert all(a == deny for a in answers.values()), answers
    if command in ('rm -rf "$UNKNOWN_DIR"', 'd=$(some_command); rm -rf "$d"', 'cat names | xargs rm -rf'):
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert "write the path out" in reason and "\n" not in reason


@pytest.mark.parametrize("worker", [False, True])
@pytest.mark.parametrize("tool,command,deny", _CASES)
def test_both_dispatch_paths(ground, tool, command, deny, worker, record_property):
    event = _payload(ground, command, tool, worker)
    once = _measure(record_property, "one_shot", lambda: dispatch.evaluate_payload_json(json.dumps(event)))
    persistent = _measure(record_property, "persistent", lambda: dispatch_event(event))
    decisions = []
    for answer in (once, persistent):
        output = (answer or {}).get("hookSpecificOutput") or {}
        denied = output.get("permissionDecision") == "deny"
        decisions.append(denied)
        if worker and not deny and denied:
            # The independent subagent policy can already veto even a literal scratch path.
            reason = output["permissionDecisionReason"]
            assert "EM-locked" in reason or "not a capability" in reason, reason
            continue
        assert denied == deny, answer
    assert decisions[0] == decisions[1]


def test_scope_is_per_question_and_uses_the_callers_environment(ground):
    event = _payload(ground, 'rm -rf "$DIR"', "Bash")
    for dest in ("state", "build", "docs", "build"):
        event["env"] = {"DIR": dest}
        for answer in (protected_rm_target.native_refusal(event),
                       _dc_rm.check_destructive_rm(event["tool_input"]["command"], "ask", event)):
            assert bool(answer) == (dest != "build")


def test_override_and_quoted_prose(ground):
    event = _payload(ground, 'rm -rf "$UNKNOWN_DIR"', "Bash")
    event["env"] = {"COORDINATOR_ALLOW_RM": "1"}
    assert protected_rm_target.native_refusal(event) is None
    assert _dc_rm.check_destructive_rm(event["tool_input"]["command"], "ask", event) is None
