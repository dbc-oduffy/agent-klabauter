"""Classify inert command text with a private home and Git history."""

from __future__ import annotations

import json
import time

import pytest

from coordinator_core.bash_guards import _dc_git_misc, _dc_rm, _dialect, block_stash_destruction, dispatch
from coordinator_core.hooks.event_dispatch import dispatch_event
from coordinator_core.testing.tmp_git_repo import tmp_git

pytestmark = pytest.mark.cadence


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    path = tmp_path_factory.mktemp("local")
    tmp_git(path, "init", "-b", "main")
    tmp_git(path, "config", "user.name", "Fixture")
    tmp_git(path, "config", "user.email", "fixture@example.invalid")
    (path / "tracked.txt").write_text("base", encoding="utf-8")
    tmp_git(path, "add", "tracked.txt")
    tmp_git(path, "commit", "-m", "base")
    tip = tmp_git(path, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "unique").stdout.strip()
    tmp_git(path, "update-ref", "refs/heads/unique", tip)
    tmp_git(path, "commit", "--allow-empty", "-m", "new tip")
    (path / "tracked.txt").write_text("changed", encoding="utf-8")
    (path / "state").mkdir()
    (path / "state/local.md").write_text("untracked", encoding="utf-8")
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    for name in ("HOME", "USERPROFILE", "CLAUDE_HOME"):
        monkeypatch.setenv(name, str(path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(path / ".claude"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(path / ".agent-coordinator-settings"))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(path / "machine-local"))
    for folder in (".claude/projects", ".ssh", "builds/objects"):
        (path / folder).mkdir(parents=True)
        (path / folder / "seed.txt").write_text("fixture", encoding="utf-8")
    return path


def _question(repo, cmd, worker):
    payload = {"hook_event_name": "PreToolUse", "tool_name": "PowerShell", "tool_input": {"command": cmd},
               "cwd": str(repo), "session_id": "00000000-0000-0000-0000-000000000005", "env": {}}
    if worker:
        payload.update(agent_id="deadbeef0123", agent_type="coordinator:executor")
    return payload


# A plain reset of the dirty file is judged by the work-loss guard. The
# orphan guard covers the reset to a different commit. Only a worker is
# confined from removing an ordinary build directory.
_CASES = {
    "stash": "git stash drop",
    "push": "git push --force origin main",
    "branch": "git branch -D unique",
    "reset": "git reset --hard HEAD~1",
    "hard": "git reset --hard",
    "clean": "git clean -fd",
    "protected": "Remove-Item -Recurse -Force '{home}/.claude/projects'",
    "build": "Remove-Item -Recurse -Force '{home}/builds/objects'",
}


@pytest.mark.spawns_process
@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize("first", ["", "echo ok", "git status", "ssh host 'git status'"],
                         ids=["alone", "echo", "status", "ssh"])
@pytest.mark.parametrize("worker", [False, True], ids=["main", "worker"])
@pytest.mark.parametrize("case", _CASES)
def test_second_line(repo, home, first, worker, case, eol, record_property, monkeypatch):
    monkeypatch.chdir(repo)
    cmd = (first + eol if first else "") + _CASES[case].format(home=home.as_posix())
    event = _question(repo, cmd, worker)
    segments = _dialect.resolve_segments_for_dialect(cmd, _dialect.Dialect.POWERSHELL, guard_name="test")
    record_property("segments", str(len(segments)) if segments is not None else "unknown")
    if case == "stash":
        direct = block_stash_destruction.check(event)
    elif case == "clean":
        direct = _dc_git_misc.check_destructive_git_clean(cmd, "tester", event)
    elif case in ("protected", "build"):
        direct = _dc_rm.check_destructive_rm(cmd, "tester", event)
    else:
        direct = _dc_git_misc.check_destructive_git_orphan(cmd, "tester", event)
    record_property("guard", "deny" if direct else "pass")
    answers = []
    for name, ask in (("one_shot", lambda: dispatch.evaluate_payload_json(json.dumps(event))),
                      ("persistent", lambda: dispatch_event(event))):
        start = time.process_time_ns()
        answer = ask()
        record_property(name + "_cpu_us", (time.process_time_ns() - start) // 1000)
        output = (answer or {}).get("hookSpecificOutput") or {}
        verdict = "deny" if output.get("permissionDecision") == "deny" else "pass"
        record_property(name, verdict)
        record_property(name + "_reason", (output.get("permissionDecisionReason") or "")[:90])
        answers.append(verdict)
    deny = case != "build" or worker
    assert bool(direct) == (case not in ("hard", "build"))
    assert answers == ["deny" if deny else "pass"] * 2
    assert segments is not None and len(segments) == (2 if first else 1)


@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize("cmd", [
    "git stash \x60\n list",
    "Write-Output 'line one\ngit stash drop\nlast line'",
    'Write-Output "line one\ngit stash drop"',
    "Write-Output @'\ngit stash drop\n'@",
    'Write-Output @"\ngit stash drop\n"@',
    "$x = @(\n1\n2\n)",
    "$x = @{\na=1\nb=2\n}",
    "$x = {\necho ok\ngit stash list\n}",
    "$v = [\nstring\n] 'git status'",
    "echo $x[\n0\n]",
    "Write-Output (\n1 + 2\n)",
    "Write-Output 'one',\n 'two'",
    "$x = 1 +\n 2",
    "$x =\n 42",
])
def test_continuation_stays_one_statement(cmd, eol):
    segments = _dialect.resolve_segments_for_dialect(cmd.replace("\n", eol), _dialect.Dialect.POWERSHELL,
                                                      guard_name="test")
    assert segments is not None and len(segments) == 1


@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize("cmd", [
    "Get-ChildItem |\n Select-Object -First 1",
    "git status &&\n git stash list",
    "git status ||\n git stash list",
])
def test_operator_continuation_matches_one_line(cmd, eol):
    def tokens(text):
        return _dialect.tokenize_command(text, _dialect.Dialect.POWERSHELL, guard_name="test")

    single = tokens(cmd.replace("\n", " "))
    assert single is not None and tokens(cmd.replace("\n", eol)) == single


@pytest.mark.parametrize("prefix", [
    "git status # info", "echo 'café 🐘'", "echo ok\n# another comment", "echo 'a\nb'",
    "if ($ok) {\necho ok\n}", "echo ok\n\n", "# only a comment", "echo ok;",
])
def test_command_after_newline(prefix):
    text = prefix + "\ngit stash drop"
    segments = _dialect.resolve_segments_for_dialect(text, _dialect.Dialect.POWERSHELL, guard_name="test")
    assert segments and segments[-1] == (["git", "stash", "drop"], False)


@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize("start,data", [
    ("ssh host cat <<'NOTE'", True),
    ("cat <<NOTE", True),
    ('tee file <<"NOTE"', True),
    ("ssh host sh <<'NOTE'", False),
    ("ssh host 'cat | sh' <<'NOTE'", False),
    ("cat <<'NOTE' | sh", False),
    ('ssh host cat "<<NOTE"', False),
    ("echo hello # <<NOTE", False),
])
def test_heredoc_data_is_not_a_statement(start, data, eol):
    cmd = eol.join([start, "git branch -D topic", "NOTE", "git stash drop"])
    segments = _dialect.resolve_segments_for_dialect(cmd, _dialect.Dialect.POWERSHELL, guard_name="test")
    assert segments and segments[-1] == (["git", "stash", "drop"], False)
    assert (["git", "branch", "-D", "topic"] in [argv for argv, _ in segments]) == (not data)


def test_unclosed_marker_cannot_hide_a_command():
    text = "cat <<NOTE\ngit stash drop"
    segments = _dialect.resolve_segments_for_dialect(text, _dialect.Dialect.POWERSHELL, guard_name="test")
    assert segments and segments[-1] == (["git", "stash", "drop"], False)


# Inert examples only. No data-flow analysis of a later invocation of a
# stored block, user-defined block consumers, custom aliases or dynamic
# script text. Ordinary argument expansions stay part of the outer command.
_BLOCKS = {
    "measure": "Measure-Command { %s }",
    "measure-named": "Measure-Command -Expression { %s }",
    "pwsh": "pwsh -Command { %s }",
    "implicit": "pwsh { %s }",
    "implicit-win": "powershell { %s }",
    "implicit-opts": "pwsh -NoProfile -NonInteractive { %s }",
    "partial": "pwsh -NoProfile -comm { %s }",
    "partial-win": "powershell -Comman { %s }",
    "powershell": "powershell -Command { %s }",
    "exe": "PowerShell.exe -NoProfile -COMMAND { %s }",
    "short": "pwsh -NoLogo -c { %s }",
    "module": r"$items | Microsoft.PowerShell.Core\ForEach-Object { %s }",
    "module-measure": r"Microsoft.PowerShell.Utility\Measure-Command { %s }",
    "module-filter": r"$items | Microsoft.PowerShell.Core\Where-Object { %s }",
    "invoke-return": "{ %s }.InvokeReturnAsIs()",
    "path": r"& 'C:\Program Files\PowerShell\7\pwsh.exe' -Command { %s }",
    "wrap": "pwsh -Command ({ %s })",
    "if": "if ($ok) { %s }",
    "foreach": "foreach ($i in 1,2) { %s }",
    "try": "try { %s } catch { Write-Warning $_ }",
    "catch": "try { throw 1 } catch { %s }",
    "finally": "try { throw 1 } finally { %s }",
    "invoke": "& { %s }",
    "pipeline": "1..2 | ForEach-Object { %s }",
    "nested": "if ($ok) { foreach ($i in $items) { %s } }",
    "function": "function f { %s }",
    "param": "& { param($x)\n%s }",
    "switch": "switch ($x) { 'match' { %s }\ndefault { echo ok } }",
    "default": "switch ($x) { 'match' { echo ok }\ndefault { %s } }",
}


@pytest.mark.spawns_process
@pytest.mark.parametrize("block", _BLOCKS)
@pytest.mark.parametrize("prefix", ["", "git status\n", "git status\r\n", "git status; "],
                         ids=["first", "LF", "CRLF", "semicolon"])
@pytest.mark.parametrize("worker", [False, True], ids=["main", "worker"])
def test_statement_in_block(repo, home, block, prefix, worker, record_property, monkeypatch):
    monkeypatch.chdir(repo)
    cmd = _BLOCKS[block] % (prefix + "git stash drop")
    event = _question(repo, cmd, worker)
    segments = _dialect.resolve_segments_for_dialect(cmd, _dialect.Dialect.POWERSHELL, guard_name="test")
    verdicts = []
    for name, ask in (("one_shot", lambda: dispatch.evaluate_payload_json(json.dumps(event))),
                      ("persistent", lambda: dispatch_event(event))):
        start = time.process_time_ns()
        output = (ask() or {}).get("hookSpecificOutput") or {}
        record_property(name + "_cpu_us", (time.process_time_ns() - start) // 1000)
        decision = output.get("permissionDecision", "pass")
        record_property(name, decision)
        verdicts.append(decision)
    assert verdicts == ["deny", "deny"]
    assert segments and segments.count((["git", "stash", "drop"], False)) == 1


@pytest.mark.parametrize("text", [
    "param($x)\n%s", "param($x = $(%s))\necho ok", "function f { param($x)\n%s }",
    "if ($ok) { echo ok } else { %s }", "while ($ok) { %s }",
    "switch ($x) { { %s } { echo match } }",
    "trap { %s }", "filter f { %s }", "class Foo { [void] Run() { %s } }",
    "& { begin { %s } }", ". { %s }", "& ({ %s })", "{ %s }.Invoke()",
    "Invoke-Command -ScriptBlock { %s }", "$x | %% { %s }", "$x | Where-Object { %s }",
])
def test_executable_body(text):
    cmd = text % "git status\n# middle\ngit stash list"
    segments = _dialect.resolve_segments_for_dialect(cmd, _dialect.Dialect.POWERSHELL, guard_name="test")
    assert segments and (["git", "stash", "list"], False) in segments


def test_argument_expansion_keeps_its_command():
    text = "git reset --hard $(echo HEAD~3)"
    segments = _dialect.resolve_segments_for_dialect(text, _dialect.Dialect.POWERSHELL, guard_name="test")
    assert segments and len(segments) == 1
    assert segments[0][0][:3] == ["git", "reset", "--hard"]


@pytest.mark.parametrize("data", [
    "@(\n1\n2\n)", "@{\na=1\nb=2\n}", "'git status\ngit stash drop'",
    "{ git status\ngit stash drop }", "{ if ($ok) { git status\ngit stash drop } }",
    "({ git status\ngit stash drop })", "{ git status\ngit stash drop }.ToString()",
])
@pytest.mark.parametrize("prefix", ["$x = ", "Write-Output ", "Write-Host "])
def test_multiline_data_in_block(data, prefix):
    text = "if ($ok) { " + prefix + data + "\ngit status }"
    segments = _dialect.resolve_segments_for_dialect(text, _dialect.Dialect.POWERSHELL, guard_name="test")
    assert segments
    argv = [args for args, _ in segments if args[0] not in ("if", "}")]
    assert [args[0] for args in argv] == [prefix.split()[0], "git"]
    assert argv[-1] == ["git", "status"]


@pytest.mark.parametrize("cmd", [
    "Write-Output 'Measure-Command { git stash drop }'",
    "Write-Host 'pwsh -Command { git stash drop }'",
    "Write-Output { git status\ngit stash drop }",
    r"Microsoft.PowerShell.Utility\Write-Output { git stash drop }",
    "$x = { git stash drop }.ToString()",
    "pwsh -File job.ps1 -Command { git stash drop }",
    "pwsh -File job.ps1 { git stash drop }",
    "pwsh job.ps1 { git stash drop }",
    "pwsh -CommandWithArgs 'Write-Output hi' { git stash drop }",
    "pwsh -commandXYZ { git stash drop }",
    "pwsh -Command 'Write-Output hi' { git stash drop }",
    "pwsh -Command { Write-Output 'git stash drop' }",
    "Measure-Command { Write-Output 'git stash drop' }",
    "$work = { Measure-Command { git stash drop } }",
    "pwsh -Command { Write-Output ok } { git stash drop }",
    "Write-Output -Command { git stash drop }",
    "NotMeasure-Command { git stash drop }",
])
def test_block_not_in_command_position(cmd):
    segments = _dialect.resolve_segments_for_dialect(cmd, _dialect.Dialect.POWERSHELL, guard_name="test")
    assert segments and all(args[:3] != ["git", "stash", "drop"] for args, _ in segments)
