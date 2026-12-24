"""block_perforce_submit: the shell route never writes to Perforce on an armed box."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.bash_guards import block_perforce_submit as guard
from coordinator_core.guard_messages.testing import envelope_of


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))


def _bash(cmd: str) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": cmd}}


@pytest.fixture
def armed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "_armed", lambda: True)


@pytest.mark.parametrize(
    "cmd",
    [
        "p4 submit -d x",
        "p4 shelve -c 123",
        "p4 -p perforce.example-fleet-sports.xyz:1666 submit",
        "git p4 submit",
        "git-p4 submit",
        "p4 $VERB -d x",
        "cd src && p4 reshelve -s 1 -c 2",
    ],
)
def test_server_writes_denied_when_armed(armed, cmd) -> None:
    out = _enveloped(guard.check)(_bash(cmd))
    assert out is not None
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "tool,cmd",
    [
        ("Bash", "p4 submit"),
        ("Bash", "p4 submit -c 123"),
        ("Bash", "p4 -c ws -u me submit"),
        ("Bash", "p4 shelve -c 123"),
        ("Bash", "p4 edit f && p4 submit"),
        ("PowerShell", "& p4.exe submit"),
    ],
)
def test_deny_reason_names_anchor_and_wiki_path(armed, tool, cmd) -> None:
    out = _enveloped(guard.check)({"tool_name": tool, "tool_input": {"command": cmd}})
    assert out is not None
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "P4-SUBMIT-AND-SHELVE-ARE-DENIED-ON-A-NO-SUBMIT-BOX" in reason


@pytest.mark.parametrize(
    "cmd",
    [
        "p4 edit a.cpp",
        "p4 sync //depot/...",
        "p4 revert a.cpp",
        "p4 unshelve -s 123",
        "p4 opened",
        'echo "p4 submit"',
        'grep "p4 submit" notes.txt',
    ],
)
def test_local_and_mention_only_allowed_when_armed(armed, cmd) -> None:
    assert _enveloped(guard.check)(_bash(cmd)) is None


@pytest.mark.parametrize("value", [None, [], ""])
def test_submit_allowed_when_key_absent_or_empty(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value) -> None:
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_dir", lambda: tmp_path)
    flat = {} if value is None else {guard.POLICY_KEY: value}
    monkeypatch.setattr(machine_resolver, "load_flat_registry_file", lambda p: flat)
    assert _enveloped(guard.check)(_bash("p4 submit -d x")) is None


def test_unreadable_registry_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import machine_resolver

    def boom():
        raise OSError("unreadable")

    monkeypatch.setattr(machine_resolver, "registry_dir", boom)
    assert _enveloped(guard.check)(_bash("p4 submit -d x")) is not None


def _registry(monkeypatch, tmp_path, *, vcs=None, policy=None) -> None:
    from coordinator_core import machine_resolver

    reg = tmp_path / "reg"
    reg.mkdir()
    lines = []
    if vcs is not None:
        ws = tmp_path / "ws"
        ws.mkdir()
        lines += [
            "[external_workspaces.ws]",
            f"path = '{ws.as_posix()}'",
            f'vcs = "{vcs}"',
        ]
    if policy is not None:
        lines += ["[policy]", f"p4_no_submit = {policy}"]
    (reg / "registry.local.toml").write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(machine_resolver, "registry_dir", lambda: reg)


@pytest.mark.parametrize("cmd", ["p4 submit -d x", "p4 shelve -c 5"])
def test_armed_by_p4_workspace_alone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cmd) -> None:
    _registry(monkeypatch, tmp_path, vcs="P4")
    assert _enveloped(guard.check)(_bash(cmd)) is not None


def test_armed_by_policy_key_alone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _registry(monkeypatch, tmp_path, policy='["//depot"]')
    assert _enveloped(guard.check)(_bash("p4 submit -d x")) is not None


def test_unarmed_with_neither(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _registry(monkeypatch, tmp_path)
    assert _enveloped(guard.check)(_bash("p4 submit -d x")) is None


def test_git_workspace_alone_does_not_arm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _registry(monkeypatch, tmp_path, vcs="git")
    assert _enveloped(guard.check)(_bash("p4 submit -d x")) is None


def test_empty_policy_key_with_p4_workspace_stays_armed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _registry(monkeypatch, tmp_path, vcs="p4", policy="[]")
    assert _enveloped(guard.check)(_bash("p4 submit -d x")) is not None


def test_p4_workspace_still_allows_local_verbs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _registry(monkeypatch, tmp_path, vcs="p4")
    assert _enveloped(guard.check)(_bash("p4 sync //depot/...")) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "git grep -n run_submit -- scripts/measure_submit_path_cpu.py",
        "git grep -n run_populate",
        "grep -rn 'save_submit' src",
        "egrep 'run_shelve|run_populate' notes.txt",
        "fgrep run_submit notes.txt",
        'rg "run_shelve" .',
        "rg -n save_submit src",
        "grep 'run_submit$' notes.txt",
        "grep '$a[x] run_submit' notes.txt",
        "grep \"run_submit's\" notes.txt",
        "grep 'run(\"submit\"' notes.txt",
        "grep '#run_submit;&|<>`(){}\\' notes.txt",
        "grep 'run_submit\nrun_shelve' notes.txt",
    ],
)
def test_single_search_command_allowed_when_armed(armed, cmd) -> None:
    assert _enveloped(guard.check)(_bash(cmd)) is None


@pytest.mark.parametrize("char", list("\n;&|<>`$(){}\\#"))
def test_unquoted_shell_character_denied(armed, char) -> None:
    assert _enveloped(guard.check)(_bash(f"grep run_submit x {char} y")) is not None


@pytest.mark.parametrize("char", list("\n;&|<>`$(){}\\"))
def test_double_quoted_shell_character_denied(armed, char) -> None:
    assert _enveloped(guard.check)(_bash(f'grep "run_submit{char}" x')) is not None


@pytest.mark.parametrize(
    "cmd",
    [
        "rg --pre sh run_submit",
        "rg --pre=sh run_submit",
        "rg --pre-glob '*.py' run_submit",
        "rg --hostname-bin x run_submit",
        "rg -z run_submit",
        "rg -nz run_submit",
        "rg --search-zip run_submit",
        "rg '--pre=sh' run_submit",
        "git grep -O run_submit",
        "git grep -Osh run_submit",
        "git grep -nOsh run_submit",
        "git grep --open-files-in-pager=sh run_submit",
        "git grep --open-f=sh run_submit",
        "git grep --textconv run_submit",
        "rg run_submit *",
        "rg run_submit src/?.py",
        "git grep run_submit -- [ab].py",
    ],
)
def test_search_option_that_runs_a_program_denied(armed, cmd) -> None:
    assert _enveloped(guard.check)(_bash(cmd)) is not None


@pytest.mark.parametrize(
    "cmd",
    [
        "grep run_submit *.py",
        "rg run_submit -g '*.py'",
        'git grep run_submit -- "*.py"',
    ],
)
def test_glob_that_cannot_add_a_program_option_allowed(armed, cmd) -> None:
    assert _enveloped(guard.check)(_bash(cmd)) is None


_INVOKE = '"${COORDINATOR_SETTINGS_HOME:-$HOME/.agent-coordinator-settings}/bin/coordinator-invoke"'
_EVIDENCE = '{"dir":"d","name":"e.json","content":"def run_submit( in scripts/measure_submit_path_cpu.py"}'


@pytest.mark.parametrize(
    "cmd",
    [
        "cd src && git -C . grep run_populate",
        "git -C . grep run_submit",
        "/usr/bin/grep run_submit x",
        "X=1 grep run_submit x",
        "git log -S run_submit",
        "grep -rn save_submit src | head -20",
        "grep -c run_submit notes.txt 2>/dev/null",
        "find . -type f -name '*run_submit*'",
        "echo 'call p4.run_submit(change)'",
        "printf '%s\\n' run_shelve > notes.txt",
        'git commit -m "explain run_submit and save_submit"',
        f"cat > evidence.json <<'EOF'\n{_EVIDENCE}\nEOF",
        f"{_INVOKE} sidecar.write --params-file - <<'JSON'\n{_EVIDENCE}\nJSON",
        "cat > notes.md <<'EOF'\nNever call p4.run_submit(); it's denied.\nEOF",
        "grep run_submit 'unterminated",
    ],
)
def test_other_mentions_denied_when_armed(armed, cmd) -> None:
    assert _enveloped(guard.check)(_bash(cmd)) is not None


_CALLS = [
    "p4.run_submit(c)",
    'p4.run("submit", "-d", "x")',
    "p4.run_shelve(c)",
    "p4.save_submit(c)",
    'getattr(p4, "run_submit")(c)',
    "p4.run_populate(c)",
]
_PY = "from P4 import P4; p4 = P4(); p4.run_submit(c)"
_DOC = f"<<'EOF'\n{_PY}\nEOF"


@pytest.mark.parametrize("call", _CALLS)
@pytest.mark.parametrize("interp", ["python", "python3", "python3.12", "/usr/bin/python3", "python.exe", "py"])
def test_interpreter_dash_c_call_denied(armed, call, interp) -> None:
    assert _enveloped(guard.check)(_bash(f"{interp} -c '{call}'")) is not None


@pytest.mark.parametrize(
    "cmd",
    [
        f"python3 - {_DOC}",
        f"cat {_DOC.replace(chr(10), ' | python3' + chr(10), 1)}",
        f"echo '{_PY}' | python3",
        f"python3 <<< '{_PY}'",
        f"bash -c \"python3 -c '{_PY}'\"",
        f"env python3 -c '{_PY}'",
        f"uv run python -c '{_PY}'",
        f"eval \"python3 -c '{_PY}'\"",
        f"ssh host \"python3 -c '{_PY}'\"",
        f"bash {_DOC}",
        f"echo \"$(python3 -c '{_PY}')\"",
        f"$PY -c '{_PY}'",
        f"cat > s.py {_DOC}",
        f"echo '{_PY}' > s.py",
        f"echo '{_PY}' | tee s.py",
        f"cat > n.md {_DOC}\n. ./n.md",
        f"grep run_submit x && python3 -c '{_PY}'",
        f"grep run_submit x #'\npython3 -c '{_PY}' #'",
        f"grep \"'\" x; python3 -c '{_PY}'",
    ],
)
def test_runnable_text_denied_when_armed(armed, cmd) -> None:
    assert _enveloped(guard.check)(_bash(cmd)) is not None


@pytest.mark.parametrize(
    "cmd",
    [
        "grep run_submit x; p4 submit",
        "echo run_submit && p4 shelve -c 1",
        "git grep run_submit && git p4 submit",
        "echo run_submit | git-p4 submit",
    ],
)
def test_p4_verb_beside_a_mention_denied(armed, cmd) -> None:
    assert _enveloped(guard.check)(_bash(cmd)) is not None


@pytest.mark.parametrize(
    "cmd",
    [
        "git grep -n run_submit",
        f"Set-Content s.py '{_PY}'",
        f"'{_PY}' | Out-File s.py",
        f"'{_PY}' > s.py",
    ],
)
def test_powershell_name_denied(armed, cmd) -> None:
    out = _enveloped(guard.check)({"tool_name": "PowerShell", "tool_input": {"command": cmd}})
    assert out is not None


@pytest.mark.parametrize(
    "cmd,denied",
    [
        ("git grep -n run_submit -- scripts/measure_submit_path_cpu.py", False),
        ("python3 -c 'p4.run_submit(c)'", True),
    ],
)
def test_dispatch_process(tmp_path: Path, cmd, denied) -> None:
    (tmp_path / "registry.local.toml").write_text('[policy]\np4_no_submit = ["//depot"]\n')
    repo = Path(__file__).resolve().parents[3]
    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.bash_guards.dispatch"],
        input=json.dumps({**_bash(cmd), "hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "t"}),
        capture_output=True,
        text=True,
        cwd=repo,
        env={**os.environ, "MACHINE_LOCAL_REGISTRY_DIR": str(tmp_path)},
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    anchor = "P4-SUBMIT-AND-SHELVE-ARE-DENIED-ON-A-NO-SUBMIT-BOX"
    assert (anchor in out) is denied
    if denied:
        assert '"deny"' in out
