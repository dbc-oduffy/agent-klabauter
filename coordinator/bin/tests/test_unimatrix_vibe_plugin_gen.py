"""Behavior pins for unimatrix-plugin-gen.py's vibe branch: hooks.toml emission, strict shim, AGENTS.md rules."""
import importlib.util
import io
import json
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_BIN = Path(__file__).resolve().parents[1]


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, _BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen = _load("unimatrix_plugin_gen_vibe", "unimatrix-plugin-gen.py")


def test_oversize_command_projects_to_bounded_vibe_skill_parts(tmp_path):
    commands = tmp_path / "commands"
    commands.mkdir()
    body = "Read the ceremony instructions.\n" * 32 + "Finish the ceremony.\n"
    (commands / "ceremony.md").write_text(body, encoding="utf-8")
    cap = 256
    plan = gen._Plan({"commands_to_skills": True, "max_text_bytes": cap,
                     "plugin_root_token": "${PLUGIN_ROOT}"}, ())
    plan.host = "vibe"
    gen._command_skills(plan, tmp_path)
    files = list(plan.files.values())
    assert len(files) > 1
    assert all(len(part) <= cap for part in files)
    assert b"${PLUGIN_ROOT}/skills/ceremony/part-2.md" in files[0]
    assert files[-1].endswith(b"Finish the ceremony.\n")
    assert not plan.unmapped


def test_vibe_projection_excludes_manual_only_commands_and_skills(tmp_path):
    commands = tmp_path / "commands"
    skills = tmp_path / "skills"
    commands.mkdir()
    for name, flag in (("manual", "true"), ("ordinary", "false")):
        (skills / name).mkdir(parents=True)
        (skills / name / "SKILL.md").write_text(
            f"---\ndisable-model-invocation: {flag}\n---\nRead the source skill.\n", encoding="utf-8"
        )
        (commands / f"{name}-command.md").write_text(
            f"---\ndisable-model-invocation: {flag}\n---\nRead the source command.\n", encoding="utf-8"
        )
    plan = gen._Plan({"commands_to_skills": True, "max_text_bytes": 1024,
                     "plugin_root_token": "${PLUGIN_ROOT}"}, ())
    gen._command_skills(plan, tmp_path)
    gen._skills(plan, tmp_path)
    assert set(plan.files) == {"skills/ordinary/SKILL.md", "skills/ordinary-command/SKILL.md"}
    assert (skills / "manual" / "SKILL.md").is_file()
    assert (commands / "manual-command.md").is_file()

_DOOR = '"${COORDINATOR_SETTINGS_HOME:-$HOME/.agent-coordinator-settings}/bin/hook-run"'


def _door_cmd(name) -> str:
    return f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} hooks.{name}"


HOOKS = {
    "hooks": {
        "PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "description": "d", "timeout": 5, "command": _door_cmd("a")}]},
            {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": _door_cmd("b")}]},
            {"matcher": "Weird", "hooks": [{"type": "command", "command": _door_cmd("c")}]},
        ],
        "SessionStart": [{"hooks": [{"type": "command", "command": "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/run.py"}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": _door_cmd("prompt_check")}]}],
        "Stop": [{"hooks": [{"type": "command", "command": _door_cmd("turn_end")}]}],
        "PreCompact": [{"hooks": [{"type": "command", "command": "x"}]}],
    },
}


@pytest.fixture
def plugin(tmp_path: Path):
    root = tmp_path / "src" / "plugin"
    (root / "hooks" / "scripts").mkdir(parents=True)
    (root / "hooks" / "hooks.json").write_text(json.dumps(HOOKS), encoding="utf-8")
    (root / "hooks" / "scripts" / "run.py").write_bytes(b"print(1)\r\n")
    (root / "skills" / "s").mkdir(parents=True)
    (root / "skills" / "s" / "SKILL.md").write_bytes(b"---\nname: s\ndescription: S\n---\nbody\n")
    (root.parent / "global-doctrine").mkdir(parents=True)
    (root.parent / "global-doctrine" / "CLAUDE.md").write_bytes(b"---\ntrigger: auto\n---\n# doctrine\n")
    (root / ".claude-plugin").mkdir()
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "coordinator", "version": "1.0.0"}))
    return root


def _hooks_entries(out: Path) -> list[dict]:
    data = tomllib.loads((out / "ai.mistral.vibe" / "hooks.toml").read_text(encoding="utf-8"))
    return data["hooks"]


def test_vibe_hooks_toml_is_emitted_with_types_matchers_and_strict(plugin, tmp_path: Path) -> None:
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "vibe")
    entries = _hooks_entries(out)
    by_type = {}
    for e in entries:
        by_type.setdefault(e["type"], []).append(e)
        assert set(e) <= {"name", "type", "command", "match", "strict", "timeout"}
        assert e["name"] and e["command"]
    names = [e["name"] for e in entries]
    assert len(names) == len(set(names)), "names must be unique"
    assert [e["match"] for e in by_type["pre_tool"]] == ["bash", "edit|write_file", "Weird"]
    assert all(e.get("strict") is True for e in by_type["pre_tool"])
    assert all(e.get("strict") is True for e in by_type["pre_agent"])
    assert all("strict" not in e for e in by_type["session_start"])
    assert all("strict" not in e for e in by_type["post_agent"])
    assert by_type["pre_tool"][0]["timeout"] == 5
    assert not any(e["type"] == "pre_compact" for e in entries)
    assert [u for u in report["unmapped"] if u["kind"] == "hook-event"] == [
        {"kind": "hook-event", "source": "hooks/hooks.json", "reason": "event 'PreCompact' has no vibe equivalent"}]
    assert (out / "hooks" / "vibe-hook-run.py").is_file()
    assert all("vibe-hook-run.py" in e["command"] for e in by_type["pre_tool"] + by_type["pre_agent"] + by_type["post_agent"])


def test_vibe_session_start_keeps_non_shim_handler_and_no_prefix_env(plugin, tmp_path: Path) -> None:
    out = tmp_path / "out"
    gen.generate(plugin, out, "vibe")
    session = [e for e in _hooks_entries(out) if e["type"] == "session_start"]
    assert len(session) == 1 and session[0]["command"].endswith("hooks/scripts/run.py")
    assert "COORDINATOR_DOOR_STDIN_MODE" not in session[0]["command"]
    assert "${CLAUDE_PLUGIN_ROOT}" not in session[0]["command"]


def test_vibe_tool_handler_that_bypasses_the_shim_is_dropped_and_reported(plugin, tmp_path: Path) -> None:
    foreign = {"type": "command", "command": "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/guard-x.py"}
    (plugin / "hooks" / "hooks.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [foreign, {"type": "command", "command": _door_cmd("a")}]}]}}),
        encoding="utf-8")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "vibe")
    pre = [e for e in _hooks_entries(out) if e["type"] == "pre_tool"]
    assert len(pre) == 1 and "vibe-hook-run.py" in pre[0]["command"]
    assert len([u for u in report["unmapped"] if u["kind"] == "hook-command"]) == 1


def test_vibe_manifest_carries_the_mistral_extension_and_rules_are_plain_agents_md(plugin, tmp_path: Path) -> None:
    out = tmp_path / "out"
    gen.generate(plugin, out, "vibe")
    manifest = json.loads((out / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["extensions"] == {"ai.mistral.vibe": {"schemaVersion": 1}}
    rules = (out / "AGENTS.md").read_text(encoding="utf-8")
    assert rules.startswith("# doctrine\n") and "trigger" not in rules


def test_vibe_rules_resolve_agents_md_first_and_fall_back_to_legacy_claude_md(plugin, tmp_path: Path) -> None:
    doctrine = plugin.parent / "global-doctrine"
    (doctrine / "AGENTS.md").write_bytes(b"# agents doctrine\n")
    gen.generate(plugin, tmp_path / "out-agents", "vibe")
    assert (tmp_path / "out-agents" / "AGENTS.md").read_text(encoding="utf-8").startswith("# agents doctrine\n")

    (doctrine / "AGENTS.md").unlink()
    gen.generate(plugin, tmp_path / "out-legacy", "vibe")
    assert (tmp_path / "out-legacy" / "AGENTS.md").read_text(encoding="utf-8").startswith("# doctrine\n")


def test_plugin_gen_doctrine_names_equal_the_slot_module_tuple() -> None:
    from coordinator_core.install import host_doctrine_slots as hds

    assert gen.DOCTRINE_NAMES == hds.SOURCE_NAMES


def test_vibe_hook_cap_is_reported(plugin, tmp_path: Path) -> None:
    groups = [{"matcher": "Bash", "hooks": [{"type": "command", "command": _door_cmd(f"h{i}")}]} for i in range(140)]
    (plugin / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": groups}}), encoding="utf-8")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "vibe")
    assert len(_hooks_entries(out)) == gen.VIBE_MAX_HOOKS
    assert any(u["kind"] == "hook-count" for u in report["unmapped"])


def _load_shim(tree):
    ns = {"__name__": "vibe_hook_run_shim"}
    exec(compile((tree / "hooks" / "vibe-hook-run.py").read_text(encoding="utf-8"), "vibe-hook-run.py", "exec"), ns)
    return ns["main"], ns


_REAL_RUN = subprocess.run
VIBE_EVENT = {
    "hook_event_name": "pre_tool", "session_id": "8f2a", "parent_session_id": None,
    "transcript_path": "/t.jsonl", "cwd": "/w", "tool_name": "file_system.bash",
    "tool_call_id": "c1", "tool_input": {"command": "coordinator-invoke engine_ask.submit --repo X"},
}


def _vibe_shim_run(plugin, tmp_path, monkeypatch, capfd, door_py, argv=("hooks.a",), event=VIBE_EVENT):
    """Drive the generated shim with `event` against a stub door script; returns (rc, stdout, stderr, door stdin)."""
    out = tmp_path / "out"
    gen.generate(plugin, out, "vibe")
    main, ns = _load_shim(out)
    stub = tmp_path / "door_stub.py"
    seen = tmp_path / "door_stdin.json"
    stub.write_text("import sys\nopen(%r, 'w').write(sys.stdin.read())\n%s" % (str(seen), door_py), encoding="utf-8")
    real_run = _REAL_RUN
    monkeypatch.setattr(ns["subprocess"], "run", lambda cmd, **kw: real_run(
        cmd if Path(cmd[1]).name == "unimatrix-host-guard.py" else [sys.executable, str(stub), *cmd[1:]], timeout=30, **kw))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(event).encode("utf-8"))))
    rc = main(list(argv))
    cap = capfd.readouterr()
    return rc, cap.out, cap.err, json.loads(seen.read_text(encoding="utf-8")) if seen.exists() else None


def test_shim_translates_the_vibe_event_name_for_the_door_and_allows(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    rc, out, err, door_in = _vibe_shim_run(plugin, tmp_path, monkeypatch, capfd, "sys.stdout.write('{}')\n")
    assert rc == 0 and json.loads(out) == {"decision": "allow"} and err == ""
    assert door_in["hook_event_name"] == "PreToolUse" and door_in["tool_name"] == "file_system.bash"
    assert door_in["tool_input"] == {"command": "coordinator-invoke engine_ask.submit --repo X"}
    assert door_in["cwd"] == "/w" and door_in["session_id"] == "8f2a"


def test_shim_forwards_unknown_payloads_untouched_with_their_exit(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    rc, out, err, _ = _vibe_shim_run(plugin, tmp_path, monkeypatch, capfd, "sys.stdout.buffer.write(b'raw\\n'); sys.exit(3)\n", event={"unrelated": True})
    assert rc == 3 and out == "raw\n"


@pytest.mark.parametrize("door_py,expected", [
    ("sys.stdout.write(json.dumps({'hookSpecificOutput': {'permissionDecision': 'deny', 'permissionDecisionReason': 'no rm'}}))",
     {"decision": "deny", "reason": "no rm"}),
    ("sys.stdout.write(json.dumps({'decision': 'block', 'reason': 'flat no'}))", {"decision": "deny", "reason": "flat no"}),
    ("sys.stdout.write(json.dumps({'decision': 'deny'}))", {"decision": "deny", "reason": "denied by coordinator guard"}),
    ("sys.exit(2)", {"decision": "deny", "reason": "denied by coordinator guard"}),
    ("sys.stdout.write(json.dumps({'decision': 'ask', 'reason': 'sure?'}))", {"decision": "deny", "reason": "sure?"}),
])
def test_shim_deny_ask_and_exit2_all_deny_with_a_reason(plugin, tmp_path, monkeypatch, capfd, door_py, expected) -> None:
    rc, out, _, _ = _vibe_shim_run(plugin, tmp_path, monkeypatch, capfd, "import json\n" + door_py + "\n")
    assert rc == 0 and json.loads(out) == expected


def test_shim_allow_carries_additional_context_and_system_message(plugin, tmp_path, monkeypatch, capfd) -> None:
    door = ("import json\nsys.stdout.write(json.dumps({'decision': 'allow', 'system_message': 'note',"
            " 'hook_specific_output': {'additional_context': 'ctx'}}))\n")
    rc, out, _, _ = _vibe_shim_run(plugin, tmp_path, monkeypatch, capfd, door, event={"hook_event_name": "session_start", "session_id": "s", "source": "startup"})
    assert rc == 0 and json.loads(out) == {"decision": "allow", "system_message": "note",
                                           "hook_specific_output": {"additional_context": "ctx"}}


def test_shim_guard_answer_short_circuits_the_door(plugin, tmp_path, monkeypatch, capfd) -> None:
    """A guard deny answers without running the door; a guard ask denies (vibe has no ask surface)."""
    out = tmp_path / "out"
    gen.generate(plugin, out, "vibe")
    main, ns = _load_shim(out)
    guard = tmp_path / "unimatrix-host-guard.py"
    guard.write_text("import sys\nsys.stdin.read()\nsys.stdout.write('{\"decision\": \"deny\", \"reason\": \"guarded\"}')\n", encoding="utf-8")

    real_run = _REAL_RUN

    def run(cmd, **kw):
        if Path(cmd[1]).name == "unimatrix-host-guard.py":
            return real_run([sys.executable, str(guard), *cmd[1:]], timeout=30, **kw)
        raise AssertionError("door must not run when the guard answers")

    monkeypatch.setattr(ns["subprocess"], "run", run)
    ns["engine_root"] = lambda: str(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(VIBE_EVENT).encode("utf-8"))))
    rc = main(["--host-guard", str(guard), "--host", "vibe", "hooks.a"])
    cap = capfd.readouterr()
    assert rc == 0 and json.loads(cap.out) == {"decision": "deny", "reason": "guarded"}


def test_vibe_row_is_in_agent_klabauters_table() -> None:
    row = gen.load_table()["vibe"]
    assert row["hooks_format"] == "toml" and row["hooks_path"] == "ai.mistral.vibe/hooks.toml"
    assert row["hook_strict_required"] is True and row["hook_fail_default"] == "open"
    assert set(row["hook_events"]) == {"session_start", "pre_tool", "post_tool", "pre_agent", "post_agent"}


def test_vibe_bootstrap_guard_script_routes_through_shim_script_mode(plugin, tmp_path: Path) -> None:
    handler = {"type": "command", "command": "python3", "timeout": 5,
               "args": ["-c", "bootstrap", "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/guard-x.py",
                        "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/_hook_boot.py"]}
    (plugin / "hooks" / "hooks.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [handler]}]}}), encoding="utf-8")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "vibe")
    pre = [e for e in _hooks_entries(out) if e["type"] == "pre_tool"]
    assert len(pre) == 1
    assert "--script" in pre[0]["command"] and "${CLAUDE_PLUGIN_ROOT}" not in pre[0]["command"]
    assert "guard-x.py" in pre[0]["command"] and "_hook_boot" not in pre[0]["command"]
    assert not [u for u in report["unmapped"] if u["kind"] == "hook-command"]


def test_shim_script_mode_translates_a_guard_verdict(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    handler = {"type": "command", "command": "python3", "timeout": 5,
               "args": ["-c", "bootstrap", "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/guard-x.py",
                        "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/_hook_boot.py"]}
    (plugin / "hooks" / "hooks.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [handler]}]}}), encoding="utf-8")
    out = tmp_path / "out"
    gen.generate(plugin, out, "vibe")
    main, ns = _load_shim(out)
    script = out / "hooks" / "scripts" / "guard-x.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        "import sys\nsys.stdin.read()\n"
        "sys.stdout.write('{\"hookSpecificOutput\": {\"permissionDecision\": \"deny\", "
        "\"permissionDecisionReason\": \"no rm\"}}')\n", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(VIBE_EVENT).encode("utf-8"))))
    rc = main(["--script", str(script), "hooks.x"])
    cap = capfd.readouterr()
    assert rc == 0 and json.loads(cap.out) == {"decision": "deny", "reason": "no rm"}


_installer = _load("unimatrix_install_vibe_receive", "unimatrix-install.py")

_STALE_ROW = ('[[hooks]]\nname = "unimatrix-register-session"\ntype = "session_start"\n'
              'command = "python3 /Users/x/coordinator-content-repo/coordinator/bin/vibe-register-session.py"\n')
_MINE_ROW = '[[hooks]]\nname = "mine"\ntype = "pre_agent"\ncommand = "true"\n'


@pytest.fixture
def receive_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    profile = tmp_path / "vibe-home"
    profile.mkdir()
    monkeypatch.setenv("VIBE_HOME", str(profile))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    dest = tmp_path / "installed-bin"
    dest.mkdir()
    for name in (_installer.VIBE_BOOT, _installer.VIBE_DRAIN, _installer.VIBE_SESSIONSTART_SCRIPT):
        (dest / name).write_text("# script\n", encoding="utf-8")
    return profile, dest, tmp_path / "settings" / "unimatrix" / "vibe-legs"


def _plugin_rows(profile: Path) -> list[dict]:
    hooks = profile / "plugins" / _installer.VIBE_PLUGIN_NAME / "ai.mistral.vibe" / "hooks.toml"
    return tomllib.loads(hooks.read_text(encoding="utf-8"))["hooks"]


def test_seeding_replaces_the_dev_checkout_session_start_row_with_the_installed_bin(receive_env) -> None:
    profile, dest, _ = receive_env
    user = profile / "hooks.toml"
    user.write_text(_STALE_ROW + "\n" + _MINE_ROW, encoding="utf-8")
    assert _installer.seed_vibe_receive_plugin(dest) == "created"
    remaining = [r["name"] for r in tomllib.loads(user.read_text(encoding="utf-8"))["hooks"]]
    assert remaining == ["mine"]
    start = next(r for r in _plugin_rows(profile) if r["type"] == "session_start")
    assert str(dest) in start["command"] and "coordinator-content-repo" not in start["command"]
    assert _installer.seed_vibe_receive_plugin(dest) == "present"


def test_seeding_keeps_a_session_start_row_that_is_not_ours(receive_env) -> None:
    profile, dest, _ = receive_env
    foreign = ('[[hooks]]\nname = "unimatrix-register-session"\ntype = "session_start"\n'
               'command = "python3 /opt/other/register.py"\n')
    user = profile / "hooks.toml"
    user.write_text(foreign, encoding="utf-8")
    _installer.seed_vibe_receive_plugin(dest)
    assert user.read_text(encoding="utf-8") == foreign


def test_seeding_adds_the_pre_agent_drain_row_from_the_installed_bin(receive_env) -> None:
    profile, dest, _ = receive_env
    _installer.seed_vibe_receive_plugin(dest)
    drain = next(r for r in _plugin_rows(profile) if r["name"] == "unimatrix-receive")
    assert drain["type"] == "pre_agent"
    assert str(dest / _installer.VIBE_DRAIN) in drain["command"] and "coordinator-content-repo" not in drain["command"]


def test_seeding_creates_the_vibe_legs_spool_directory(receive_env) -> None:
    _, dest, legs = receive_env
    assert not legs.exists()
    _installer.seed_vibe_receive_plugin(dest)
    assert legs.is_dir()


def test_check_mode_reports_the_stale_row_and_missing_spool_without_writing(receive_env) -> None:
    profile, dest, legs = receive_env
    user = profile / "hooks.toml"
    user.write_text(_STALE_ROW, encoding="utf-8")
    assert _installer.seed_vibe_receive_plugin(dest, check=True) == "created"
    assert user.read_text(encoding="utf-8") == _STALE_ROW and not legs.exists()
    assert not (profile / "plugins").exists()


def test_the_peer_vibe_wake_script_is_installed_beside_the_drain() -> None:
    assert _installer.VIBE_WAKE_SCRIPT in _installer.OPTIONAL_SCRIPTS
    assert (_BIN / _installer.VIBE_WAKE_SCRIPT).is_file()


def _generated_argvs(dest: Path) -> list[list[str]]:
    text = _installer._vibe_generated_hooks(dest, interpreter=sys.executable)
    return [shlex.split(row["command"]) for row in tomllib.loads(text)["hooks"]]


def test_every_generated_vibe_row_runs_its_script_through_the_boot(tmp_path: Path) -> None:
    argvs = _generated_argvs(tmp_path)
    assert len(argvs) == len(_installer.VIBE_HOOK_ROWS)
    for argv in argvs:
        assert Path(argv[1]).name == _installer.VIBE_BOOT
        assert Path(argv[2]).parent == tmp_path


def test_a_generated_row_whose_script_is_absent_exits_0_with_one_stderr_line(tmp_path: Path) -> None:
    for argv in _generated_argvs(tmp_path):
        argv[1] = str(_BIN / _installer.VIBE_BOOT)
        res = subprocess.run(argv, input=b"{}", capture_output=True, timeout=30)
        assert res.returncode == 0 and res.stdout == b""
        assert len(res.stderr.decode().splitlines()) == 1 and "missing" in res.stderr.decode()


def test_the_boot_runs_a_present_script_passing_stdin_args_and_exit_status(tmp_path: Path) -> None:
    script = tmp_path / "target.py"
    script.write_text("import sys\nsys.stdout.write(sys.stdin.read() + '|' + ','.join(sys.argv[1:]))\nsys.exit(3)\n",
                      encoding="utf-8")
    boot = _BIN / _installer.VIBE_BOOT
    res = subprocess.run([sys.executable, str(boot), str(script), "--a", "b"], input=b"in", capture_output=True, timeout=30)
    assert res.returncode == 3 and res.stdout == b"in|--a,b"


def test_install_scripts_copies_the_boot(tmp_path: Path) -> None:
    assert _installer.VIBE_BOOT in _installer.OPTIONAL_SCRIPTS
    src = tmp_path / "src"
    src.mkdir()
    for name in _installer.VENDORED_SCRIPTS:
        (src / name).write_text("# stub\n", encoding="utf-8")
    (src / _installer.VIBE_BOOT).write_text("# boot\n", encoding="utf-8")
    dest = tmp_path / "dest"
    assert _installer.VIBE_BOOT in _installer.install_scripts(src, dest)
    assert (dest / _installer.VIBE_BOOT).read_text(encoding="utf-8") == "# boot\n"


def _nt_shim(plugin, tmp_path, monkeypatch, files, run):
    """Generated vibe shim with os.name simulated as nt over a settings home holding `files` in bin/."""
    import os
    import types
    out = tmp_path / "out"
    gen.generate(plugin, out, "vibe")
    main, ns = _load_shim(out)
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    for name in files:
        (home / "bin" / name).write_text("", encoding="utf-8")
    monkeypatch.setitem(ns, "os", types.SimpleNamespace(name="nt", environ=os.environ, path=os.path))
    monkeypatch.setattr(ns["subprocess"], "run", run)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("COMSPEC", "C:/Windows/System32/cmd.exe")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}")))
    return main, home


class _Done:
    returncode = 0


def test_windows_shim_spawns_the_exe_once_when_it_is_installed(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    main, home = _nt_shim(plugin, tmp_path, monkeypatch, ["hook-run.exe", "hook-run.cmd"], lambda c, **kw: calls.append(c) or _Done())
    assert main(["hooks.a"]) == 0
    assert calls == [[str(home / "bin" / "hook-run.exe"), "hooks.a"]]


def test_windows_shim_runs_the_cmd_through_comspec_when_only_the_cmd_is_installed(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    main, home = _nt_shim(plugin, tmp_path, monkeypatch, ["hook-run.cmd"], lambda c, **kw: calls.append(c) or _Done())
    assert main(["hooks.a"]) == 0
    assert calls == ['"C:/Windows/System32/cmd.exe" /d /s /c "%s hooks.a"' % (home / "bin" / "hook-run.cmd")]


def test_windows_shim_falls_back_to_the_cmd_when_the_exe_is_blocked(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if isinstance(cmd, list):
            raise OSError(4551, "blocked by Smart App Control")
        return _Done()

    main, home = _nt_shim(plugin, tmp_path, monkeypatch, ["hook-run.exe", "hook-run.cmd"], run)
    assert main(["hooks.a"]) == 0
    assert len(calls) == 2 and calls[0][0].endswith("hook-run.exe") and "/d /s /c" in calls[1]


def test_windows_shim_names_every_door_it_tried_and_exits_127_when_none_runs(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    def run(cmd, **kw):
        raise FileNotFoundError(2, "nope")

    main, _ = _nt_shim(plugin, tmp_path, monkeypatch, [], run)
    assert main(["hooks.a"]) == 127
    err = capfd.readouterr().err
    assert "hook-run.exe" in err and "cmd.exe" in err and "tried" in err


@pytest.mark.parametrize("host", ["mistral", "muse", "agy", "codex", "grok"])
def test_a_real_home_is_never_pointed_at_a_temporary_folder(tmp_path, monkeypatch, host):
    """trap: another repository's test left a live box's Vibe hooks naming its own folder, which pytest then deleted."""
    home, overlay = tmp_path / "home", tmp_path / "overlay"
    monkeypatch.setenv("VIBE_HOME", str(home / ".vibe"))
    monkeypatch.setattr(_installer, "_is_temp_dir_root", lambda path: Path(path).is_relative_to(overlay))
    target = home / host / "hooks.json"
    seed = {
        "mistral": lambda: _installer.seed_vibe_receive_plugin(overlay),
        "muse": lambda: _installer.seed_muse_hooks(target, overlay, check=True),
        "agy": lambda: _installer.seed_agy_hook(target, overlay),
        "codex": lambda: _installer.seed_codex_hook(target, overlay),
        "grok": lambda: _installer.seed_grok_hook(target, overlay),
    }[host]
    with pytest.raises(ValueError, match="temporary folder"):
        seed()
    assert not home.exists()
