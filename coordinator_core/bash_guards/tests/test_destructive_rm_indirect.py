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
    command = command.replace("SSHROOT", (repo.parent / "user/.ssh").as_posix())
    command = command.replace("JOBDIR", (repo.parent / "work/job").as_posix())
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
    ("'SSHROOT' | ForEach-Object { Remove-Item -Recurse -Force $_ }", True),
    ("'JOBDIR' | ForEach-Object { Remove-Item -Recurse -Force $_ }", False),
    ("'SSHROOT' | % {Remove-Item -Recurse -Force $PSItem}", True),
    ("'JOBDIR' | % {Remove-Item -Recurse -Force $PSItem}", False),
    ("'SSHROOT' | foreach { Remove-Item -Recurse $_ }", True),
    ("'JOBDIR' | foreach { Remove-Item -Recurse $_ }", False),
    ("'SSHROOT' | Where-Object { $_ } | ForEach-Object { Remove-Item -Recurse $PSItem }", True),
    ("'JOBDIR' | Where-Object { $_ } | ForEach-Object { Remove-Item -Recurse $PSItem }", False),
    ("'SSHROOT' | ? { $_ } | % { Write-Host $_; Remove-Item -Force -Recurse $_ }", True),
    ("'JOBDIR' | ? { $_ } | % { Write-Host $_; Remove-Item -Force -Recurse $_ }", False),
    ("Get-Item 'SSHROOT' | ForEach-Object { Remove-Item -Recurse $_.FullName }", True),
    ("Get-Item 'JOBDIR' | ForEach-Object { Remove-Item -Recurse $_.FullName }", False),
    ("$p='SSHROOT'; $p | ForEach-Object { Remove-Item -Recurse $psITEM }", True),
    ("$p='JOBDIR'; $p | ForEach-Object { Remove-Item -Recurse $psITEM }", False),
    ("'JOBDIR' | % { Remove-Item -Recurse 'SSHROOT' }", True),
    ("'SSHROOT' | % { Remove-Item -Recurse 'JOBDIR' }", False),
    ("'SSHROOT' | % { Remove-Item -Recurse $_ -WhatIf }", False),
    ("'SSHROOT' | % { Remove-Item $_ }", False),
    ("'SSHROOT' | % { Write-Output 'Remove-Item -Recurse $_' }", False),
    ("Write-Output 'SSHROOT | % { Remove-Item -Recurse $_ }'", False),
    ("'SSHROOT' | % { Write-Output $_ }; Remove-Item -Recurse 'JOBDIR'", False),
    ("'JOBDIR' | % { Write-Output $_ }; Remove-Item -Recurse $_", True),
    ("'SSHROOT' |\n% { Remove-Item -Recurse ${_} }", True),
    ("'JOBDIR' |\n% { Remove-Item -Recurse ${_} }", False),
    ("'SSHROOT' | % { 'JOBDIR' | % { Write-Host $_ }; Remove-Item -Recurse $_ }", True),
    ("'JOBDIR' | % { 'SSHROOT' | % { Write-Host $_ }; Remove-Item -Recurse $_ }", False),
    ("Get-Names -All | % { Remove-Item -Recurse $PSItem }", True),
    ("'SSHROOT' | % { Remove-Item -Recurse '$_' }", False),
    (r"'SSHROOT' | Microsoft.PowerShell.Core\ForEach-Object { Remove-Item -Recurse $_ }", True),
    (r"'JOBDIR' | Microsoft.PowerShell.Core\ForEach-Object { Remove-Item -Recurse $_ }", False),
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


@pytest.mark.parametrize("worker", [False, True])
@pytest.mark.parametrize("alias", ["ForEach-Object", "foreach", "%"])
def test_pipeline_scratch_follows_literal_policy(ground, alias, worker):
    def denied(cmd):
        event = _payload(ground, cmd, "PowerShell", worker)
        output = (dispatch_event(event) or {}).get("hookSpecificOutput") or {}
        return output.get("permissionDecision") == "deny"

    direct = denied("Remove-Item -Recurse -Force 'JOBDIR'")
    if not worker:
        assert not direct
    assert denied(f"'JOBDIR' | {alias} {{ Remove-Item -Recurse -Force $_ }}") == direct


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


_GLOBS = {
    "Bash": (
        ("rm -rf sta*", True),
        ("rm -rf s?ate", True),
        ("rm -rf s[st]ate", True),
        ("rm -rf s[!a]ate", True),
        ("rm -rf st{at,or}e", True),
        ("rm -rf sta{r..t}e", True),
        ("rm -rf sta{y..u}e", False),
        ("rm -rf sta{t..z..2}e", True),
        ("rm -rf {bu,sta}*", True),
        ("rm -rf sta*/*", True),
        ("rm -rf REPO/st?te", True),
        ("rm -rf ../kee*", True),
        ("cd build && rm -rf ../sta*", True),
        ("sh -c 'rm -rf sta*'", True),
        ("sh -c 'rm -rf bu*'", False),
        ("sh -c 'rm -rf none*'", False),
        ("cd build && sh -c 'rm -rf sta*'", False),
        ('d=sta*; rm -rf "$d"', False),
        ('rm -rf "sta"*', True),
        ("rm -rf 'sta'*", True),
        ('d=sta; rm -rf "$d*"', False),
        ('p=sta; rm -rf "${p}"*', True),
        ('p=sta; rm -rf "${p}*"', False),
        ("ls -d sta* | xargs rm -rf", True),
        ("echo sta* | xargs rm -rf", True),
        ("echo {build,sta*} | xargs rm -rf", True),
        ('for d in sta*; do rm -rf "$d"; done', True),
        ('for d in {build,state}; do rm -rf "$d"; done', True),
        ('d=sta; rm -rf "$d"*', True),
        ('d="sta*"; rm -rf $d', True),
        ('d="sta*"; rm -rf "$d"', False),
        ("rm -rf 'sta*'", False),
        ('rm -rf "st?te"', False),
        ("rm -rf 'st{at,or}e'", False),
        ("rm -rf build/*", False),
        ("rm -rf JOBDIR/a*", False),
        ("rm -rf dist/*.whl", False),
        ("rm -rf s[ab]ate", False),
        ("rm -rf missing/sta*", False),
        ("ls -d bu* | xargs rm -rf", False),
        ('for d in bu*; do rm -rf "$d"; done', False),
        ('for d in no-match*; do rm -rf "$d"; done', False),
        ("rm -f sta*", False),
        ("printf '%s' 'rm -rf sta*'", False),
    ),
    "PowerShell": (
        ("Remove-Item -Recurse -Force sta*", True),
        ("Remove-Item -Recurse -Path 'sta*'", True),
        ("Remove-Item -Recurse -Path 'sta[st]e'", True),
        ("Remove-Item -Recurse 'nothing*'", False),
        ("Remove-Item -Recurse -LP 'sta*'", False),
        ("Remove-Item -Recurse -Path 'sta*' -WhatIf", False),
        ("Remove-Item -Recurse -Path:ST?TE", True),
        ("Remove-Item -Recurse 's[t]ate'", True),
        ("Remove-Item -Recurse .\\sta*", True),
        ("$d='sta*'; Remove-Item -Recurse $d", True),
        ("Get-Item sta* | Remove-Item -Recurse", True),
        ("Get-Item sta* | % {Remove-Item -Recurse $_}", True),
        ("foreach ($d in 'sta*') { Remove-Item -Recurse $d }", True),
        ("Remove-Item -LiteralPath 'sta*' -Recurse", False),
        ("Remove-Item -LiteralPath:sta* -Recurse", False),
        ("Remove-Item -Recurse sta* -WhatIf", False),
        ("Remove-Item -Recurse dist/*.whl", False),
        ("foreach ($d in 'bu*') { Remove-Item -Recurse $d }", False),
        ("Write-Output 'Remove-Item -Recurse sta*'", False),
    )
}


@pytest.mark.parametrize("tool,command,deny", [
    (tool, cmd, deny) for tool, pairs in _GLOBS.items() for cmd, deny in pairs
])
def test_recursive_wildcards(ground, tool, command, deny, record_property):
    (ground / ".gitignore").write_text("dist/\n")
    (ground / "dist").mkdir()
    (ground / "dist/package.whl").touch()
    (ground / "build/out").mkdir()
    (ground.parent / "work/job/artifact").touch()
    event = _payload(ground, command, tool)
    text = event["tool_input"]["command"]
    engine = _measure(record_property, "engine", lambda: envelope_of(_dc_rm.check_destructive_rm(text, "ask", event)))
    native = _measure(record_property, "fallback", lambda: protected_rm_target.native_refusal(event))
    assert (bool(engine), bool(native)) == (deny, deny), (engine, native)
    if deny:
        assert "write the path out" not in native, native
        assert "write the path out" not in engine["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("worker", [False, True])
@pytest.mark.parametrize("tool,command,deny", [
    ("Bash", "rm -rf sta*", True),
    ("Bash", "ls -d sta* | xargs rm -rf", True),
    ("Bash", "echo sta* | xargs rm -rf", True),
    ("Bash", 'for d in sta*; do rm -rf "$d"; done', True),
    ("Bash", "rm -rf JOBDIR/*", False),
    ("PowerShell", "Remove-Item -Recurse -Force sta*", True),
    ("PowerShell", "Remove-Item -Recurse JOBDIR/*", False),
])
def test_recursive_wildcards_both_routes(ground, tool, command, deny, worker, record_property):
    test_both_dispatch_paths(ground, tool, command, deny, worker, record_property)


@pytest.mark.parametrize("reason", ["limit", "unreadable", "second_pattern", "range", "braces"])
def test_recursive_wildcards_unverifiable(ground, monkeypatch, reason):
    folder = ground / "dist"
    folder.mkdir()
    if reason == "limit":
        for i in range(160):
            (folder / f"build{i}.whl").touch()
    if reason == "unreadable":
        real = protected_rm_target.os.scandir

        def scan(path):
            if str(path).replace("\\", "/") == folder.as_posix():
                raise PermissionError(path)
            return real(path)

        monkeypatch.setattr(protected_rm_target.os, "scandir", scan)
    text = {
        "second_pattern": "rm -rf d*/*.whl",
        "range": "rm -rf dist/{000..999}.whl",
        "braces": "rm -rf dist/{" + ",".join(str(n) for n in range(65)) + "}.whl",
    }.get(reason, "rm -rf dist/*.whl")
    event = _payload(ground, text, "Bash")
    assert protected_rm_target.native_refusal(event) == protected_rm_target.WRITE_OUT
    result = envelope_of(_dc_rm.check_destructive_rm(text, "ask", event))
    assert "write the path out" in result["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("where", ["tmp", "work", "builds", "repo/scratch"])
def test_large_disposable_wildcards_need_no_listing(ground, monkeypatch, where, record_property):
    folder = Path(protected_rm_target.os.environ["TMPDIR"]) if where == "tmp" else ground.parent / where
    folder.mkdir(exist_ok=True)
    real = protected_rm_target.os.scandir
    probes = []

    def scan(path):
        if str(path).replace("\\", "/") == folder.as_posix():
            probes.append(str(path))
        return real(path)

    monkeypatch.setattr(protected_rm_target.os, "scandir", scan)
    test = f"rm -rf {folder.as_posix()}/pytest-*"
    event = _payload(ground, test, "Bash")
    assert _measure(record_property, "engine", lambda: _dc_rm.check_destructive_rm(test, "ask", event)) is None
    assert _measure(record_property, "fallback", lambda: protected_rm_target.native_refusal(event)) is None
    assert not probes


@pytest.mark.parametrize("tool,pattern,deny", [
    ("Bash", "packages/*/dist", False), ("Bash", "*/node_modules", False),
    ("Bash", "packages/*/state", True), ("PowerShell", "packages/*/docs", True),
    ("Bash", "packages/*/missing", False),
])
def test_one_wildcard_directory_with_a_fixed_suffix(ground, tool, pattern, deny, record_property):
    child = ground / "packages/lib"
    child.mkdir(parents=True)
    git_setup.run(["git", "init", "-q"], cwd=str(child), check=True, capture_output=True)
    for leaf in ("dist", "state", "docs"):
        (child / leaf).mkdir()
    (child / "tracked").write_text("in the index")
    git_setup.run(["git", "add", "tracked"], cwd=str(child), check=True, capture_output=True)
    for leaf in ("state/handoffs", "docs/plans"):
        (child / leaf).mkdir()
        (child / leaf / "only.md").write_text("work")
    (ground / "build/node_modules").mkdir()
    prefix = "rm -rf " if tool == "Bash" else "Remove-Item -Recurse "
    test = prefix + pattern
    event = _payload(ground, test, tool)
    check = lambda cmd: bool(_dc_rm.check_destructive_rm(cmd, "ask", _payload(ground, cmd, tool)))
    plain = test.replace("*", "lib" if "packages/" in pattern else "build")
    assert check(plain) == deny
    assert bool(protected_rm_target.native_refusal(_payload(ground, plain, tool))) == deny
    assert _measure(record_property, "engine", lambda: check(test)) == deny
    assert bool(_measure(record_property, "fallback", lambda: protected_rm_target.native_refusal(event))) == deny


def test_temporary_root_does_not_hide_a_listed_target(ground):
    parent = Path(protected_rm_target.os.environ["TMPDIR"])
    (parent / "pytest-protected").mkdir()
    reg = ground.parent / "user/settings/machine-local/registry.local.toml"
    reg.write_text(f"[paths]\nprotected_roots = ['{parent.as_posix()}/pytest-protected']\n")
    text = f"rm -rf {parent.as_posix()}/pytest-*"
    event = _payload(ground, text, "Bash")
    assert protected_rm_target.native_refusal(event)
    assert _dc_rm.check_destructive_rm(text, "ask", event)


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("pattern,target", [
    ("dist/*.whl", "dist/packet.whl"),
    ("packages/*/dist", "packages/sub/dist"),
    ("*/node_modules", "lib/node_modules"),
])
@pytest.mark.parametrize("kind", ["tracked", "modified", "untracked", "ignored"])
def test_file_status_under_matches_is_judged_like_the_literal(ground, tool, pattern, target, kind, record_property):
    path = ground / target
    if not target.endswith(".whl"):
        path /= "work.txt"
    path.parent.mkdir(parents=True)
    path.write_text("initial")

    def git(*args):
        git_setup.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
                      cwd=str(ground), check=True, capture_output=True)

    if kind == "ignored":
        (ground / ".gitignore").write_text(target + "\n")
        git("add", ".gitignore")
    if kind in ("tracked", "modified"):
        git("add", path.relative_to(ground).as_posix())
    git("commit", "-qm", "seed")
    if kind == "modified":
        path.write_text("edited")
    prefix = "rm -rf " if tool == "Bash" else "Remove-Item -Recurse "

    def check(value):
        cmd = prefix + value
        event = _payload(ground, cmd, tool)
        return bool(envelope_of(_dc_rm.check_destructive_rm(cmd, "ask", event)))

    expected = check(target)
    assert expected == (kind in ("modified", "untracked"))
    assert _measure(record_property, "engine", lambda: check(pattern)) == expected


def test_scan_budget_is_shared_and_checks_only_one_directory(ground, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    scanned = []
    folder = ground / "dist"
    folder.mkdir()
    original = protected_rm_target.os.scandir

    @contextmanager
    def scan(path):
        if str(path).replace("\\", "/") == folder.as_posix():
            scanned.append(path)
            yield (SimpleNamespace(name="something.txt") for _ in range(2100))
        else:
            with original(path) as entries:
                yield entries

    monkeypatch.setattr(protected_rm_target.os, "scandir", scan)
    event = _payload(ground, "rm -rf dist/*.whl; sh -c 'rm -rf dist/x*'", "Bash")
    assert protected_rm_target.native_refusal(event) == protected_rm_target.WRITE_OUT
    assert len(scanned) == 2


@pytest.mark.parametrize("middle", [False, True])
def test_wildcards_at_match_limit(ground, middle, record_property):
    (ground / ".gitignore").write_text("packages/\n")
    for index in range(64):
        path = ground / "packages" / f"unit{index}"
        if middle:
            (path / "dist").mkdir(parents=True)
        else:
            path.parent.mkdir(exist_ok=True)
            path.with_suffix(".whl").touch()
    test = "rm -rf packages/*/dist" if middle else "rm -rf packages/*.whl"
    event = _payload(ground, test, "Bash")
    assert _measure(record_property, "engine", lambda: _dc_rm.check_destructive_rm(test, "ask", event)) is None
    assert _measure(record_property, "fallback", lambda: protected_rm_target.native_refusal(event)) is None
    test_both_dispatch_paths(ground, "Bash", test, False, False, record_property)


def test_scratch_exemption_does_not_skip_link_to_a_protected_tree(ground):
    work = ground.parent / "work"
    try:
        (work / "link").symlink_to(ground, target_is_directory=True)
    except OSError:
        pytest.skip("creating directory links not permitted")
    text = f"rm -rf {work.as_posix()}/link/sta*"
    event = _payload(ground, text, "Bash")
    assert _dc_rm.check_destructive_rm(text, "ask", event)
    assert protected_rm_target.native_refusal(event)
    unlink = f"rm -rf {work.as_posix()}/lin*"
    event = _payload(ground, unlink, "Bash")
    assert _dc_rm.check_destructive_rm(unlink, "ask", event) is None
    assert protected_rm_target.native_refusal(event) is None
