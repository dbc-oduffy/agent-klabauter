"""host_install_muse: named keys merged into settings.json, other keys kept, idempotent, lock-gated, verified."""
from __future__ import annotations

import subprocess
import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core.install import host_install_muse as him
from coordinator_core.install.host_install_grok import _try_lock


@pytest.fixture(autouse=True)
def _mutation_allowed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setattr(him, "default_catalog_root", lambda: None)
    for name in ("MUSE_HOME", "XDG_CONFIG_HOME", "VIBE_HOME"):
        monkeypatch.delenv(name, raising=False)
    host_home = tmp_path / "hosthome"
    host_home.mkdir()
    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.setenv("USERPROFILE", str(host_home))


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {"PATH": str(tmp_path / "emptybin"), "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    env.update(extra)
    return env


def _file(tmp_path: Path) -> Path:
    return tmp_path / ".config" / "muse" / "settings.json"


def _seed(tmp_path: Path, doc: dict) -> bytes:
    _file(tmp_path).parent.mkdir(parents=True)
    raw = (json.dumps(doc, indent=2) + "\n").encode()
    _file(tmp_path).write_bytes(raw)
    return raw


def test_fresh_home_writes_every_required_key(tmp_path: Path) -> None:
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_WRITTEN
    assert r.config_path == _file(tmp_path)
    doc = json.loads(_file(tmp_path).read_text())
    assert doc["schema_version"] == 1
    assert doc["contributor_mode_enabled"] is False
    assert doc["permissions"] == {"schema_version": 1, "default_profile": ":unrestricted"}
    assert doc["local_session_messaging"]["enabled"] is True
    assert doc["run"] == {"workflow_trigger_mode": "auto", "subagent_delegation_mode": "auto"}
    assert doc["reasoning_effort"] == "high"
    assert doc["model_reasoning_efforts"]["muse-wonder-1.0"] == "medium"
    assert not (_file(tmp_path).parent / him.LOCK_FILE).exists()
    assert him.verify(tmp_path, _env(tmp_path)) == []


def test_existing_tui_and_tools_keys_survive_in_order(tmp_path: Path) -> None:
    seed = {
        "schema_version": 1,
        "model_reasoning_efforts": {"muse-wonder-1.0": "low", "other-model": "max"},
        "tui": {"verbose_output": "less"},
        "contributor_mode_enabled": True,
        "tools": {"web_search": {"mode": "hosted"}},
    }
    _seed(tmp_path, seed)
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_WRITTEN
    doc = json.loads(_file(tmp_path).read_text())
    assert doc["tui"] == seed["tui"]
    assert doc["tools"] == seed["tools"]
    assert doc["model_reasoning_efforts"] == {"muse-wonder-1.0": "medium", "other-model": "max"}
    assert doc["contributor_mode_enabled"] is False
    assert list(doc)[:5] == list(seed)


def test_repairs_preseed_without_schema_version(tmp_path: Path) -> None:
    mcp = {"project-rag": {"command": "/example/project-rag-mcp", "args": []}}
    _seed(tmp_path, {"mcpServers": mcp})

    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_WRITTEN
    current = json.loads(_file(tmp_path).read_text())
    assert current["schema_version"] == 1
    assert current["mcpServers"] == mcp


def test_second_run_reports_current_and_leaves_bytes_identical(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    first = _file(tmp_path).read_bytes()
    mtime = _file(tmp_path).stat().st_mtime_ns
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_CURRENT
    assert _file(tmp_path).read_bytes() == first
    assert _file(tmp_path).stat().st_mtime_ns == mtime


def test_already_satisfied_file_is_not_reformatted(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    doc = json.loads(_file(tmp_path).read_text())
    odd = json.dumps(doc, indent=4).encode()
    _file(tmp_path).write_bytes(odd)
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_CURRENT
    assert _file(tmp_path).read_bytes() == odd


@pytest.mark.parametrize("raw", [b"{not json", b"[1, 2]", b"\xff\xfe"])
def test_malformed_file_is_refused_and_left_byte_identical(tmp_path: Path, raw: bytes) -> None:
    _file(tmp_path).parent.mkdir(parents=True)
    _file(tmp_path).write_bytes(raw)
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_MALFORMED
    assert r.notes
    assert _file(tmp_path).read_bytes() == raw
    assert him.verify(tmp_path, _env(tmp_path))


def test_non_object_parent_is_refused_and_left_byte_identical(tmp_path: Path) -> None:
    raw = _seed(tmp_path, {"run": "legacy-string"})
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_MALFORMED
    assert _file(tmp_path).read_bytes() == raw


def test_verify_lists_a_wrong_key_by_path(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    doc = json.loads(_file(tmp_path).read_text())
    doc["permissions"]["default_profile"] = ":default"
    del doc["run"]["subagent_delegation_mode"]
    doc["contributor_mode_enabled"] = 0
    _file(tmp_path).write_text(json.dumps(doc))
    assert him.verify(tmp_path, _env(tmp_path)) == [
        "contributor_mode_enabled",
        "permissions.default_profile",
        "run.subagent_delegation_mode",
    ]


def test_verify_on_a_missing_file_lists_every_key(tmp_path: Path) -> None:
    assert him.verify(tmp_path, _env(tmp_path)) == [him.dotted(k) for k, _ in him.REQUIRED] + [
        "hooks.SessionStart", "hooks.SessionStart.status-row", "hooks.SessionEnd", "hooks.PreToolUse",
        "hooks.PreToolUse.host-guard", "hooks.PostToolUse",
    ] + [f"workflows/{him.WORKFLOW_NAME}.js"]


def test_check_writes_nothing(tmp_path: Path) -> None:
    assert him.apply(tmp_path, _env(tmp_path), check=True).mcp == him.MCP_WOULD_WRITE
    assert not _file(tmp_path).exists()
    raw = _seed(tmp_path, {"tui": {}})
    assert him.apply(tmp_path, _env(tmp_path), check=True).mcp == him.MCP_WOULD_WRITE
    assert _file(tmp_path).read_bytes() == raw


def test_check_on_a_satisfied_file_reports_current(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    assert him.apply(tmp_path, _env(tmp_path), check=True).mcp == him.MCP_CURRENT


def test_xdg_config_home_overrides_the_default_dir(tmp_path: Path) -> None:
    # external-constraint: muse 1.4.25 reads $XDG_CONFIG_HOME/muse (host_registry's muse spec), not $MUSE_HOME.
    xdg = tmp_path / "xdg"
    r = him.apply(tmp_path, _env(tmp_path, XDG_CONFIG_HOME=str(xdg)))
    assert r.config_path == xdg / "muse" / "settings.json"
    assert (xdg / "muse" / "settings.json").exists()
    assert not _file(tmp_path).exists()


def test_held_lock_skips_and_writes_nothing(tmp_path: Path) -> None:
    import os

    _file(tmp_path).parent.mkdir(parents=True)
    lock = _file(tmp_path).parent / him.LOCK_FILE
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        assert _try_lock(fd)
        r = him.apply(tmp_path, _env(tmp_path))
    finally:
        os.close(fd)
    assert r.mcp == him.MCP_SKIPPED
    assert not _file(tmp_path).exists()
    assert lock.exists()


def test_machine_mutation_switch_refuses_the_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(him.HostInstallRefused):
        him.apply(tmp_path, _env(tmp_path))
    assert not _file(tmp_path).exists()


def _handlers(tmp_path: Path, event: str) -> list[dict]:
    doc = json.loads(_file(tmp_path).read_text())
    return [h for g in doc["hooks"][event] for h in g["hooks"]]


def test_apply_installs_the_registry_hook_for_start_and_end_keeping_foreign_handlers(tmp_path: Path) -> None:
    foreign = {"type": "command", "command": "other-tool --flag"}
    _seed(tmp_path, {"hooks": {"SessionStart": [{"matcher": "", "hooks": [foreign]}]}})
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_WRITTEN
    for event in him.HOOK_EVENTS:
        commands = [h["command"] for h in _handlers(tmp_path, event)]
        assert commands.count(him.hook_command(event)) == 1
    assert foreign in _handlers(tmp_path, "SessionStart")
    assert him.verify(tmp_path, _env(tmp_path)) == []
    first = _file(tmp_path).read_bytes()
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_CURRENT
    assert _file(tmp_path).read_bytes() == first


def test_a_stale_owned_hook_is_replaced_not_duplicated_and_verify_names_the_event(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    doc = json.loads(_file(tmp_path).read_text())
    doc["hooks"]["SessionEnd"][0]["hooks"][0]["command"] = "old coordinator_core.session import host_session_registry --provider muse"
    _file(tmp_path).write_text(json.dumps(doc))
    assert him.verify(tmp_path, _env(tmp_path)) == ["hooks.SessionEnd"]
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_WRITTEN
    assert [h["command"] for h in _handlers(tmp_path, "SessionEnd")] == [him.hook_command("SessionEnd")]


def test_a_registry_row_written_under_the_modules_old_name_is_replaced_not_doubled(tmp_path: Path) -> None:
    old = {"type": "command", "command": him.hook_command("SessionStart").replace("host_session_registry", "external_registry")}
    assert old["command"] != him.hook_command("SessionStart")
    _seed(tmp_path, {"hooks": {"SessionStart": [{"matcher": "", "hooks": [old]}]}})
    him.apply(tmp_path, _env(tmp_path))
    commands = [h["command"] for h in _handlers(tmp_path, "SessionStart")]
    assert old["command"] not in commands
    assert commands.count(him.hook_command("SessionStart")) == 1


def test_a_near_miss_foreign_handler_survives_apply(tmp_path: Path) -> None:
    near = {"type": "command", "command": "tool host_session_registry --provider muse-sync"}
    _seed(tmp_path, {"hooks": {"SessionStart": [{"matcher": "", "hooks": [near]}]}})
    him.apply(tmp_path, _env(tmp_path))
    assert near in _handlers(tmp_path, "SessionStart")


def test_a_non_object_hooks_value_is_refused_and_left_byte_identical(tmp_path: Path) -> None:
    raw = _seed(tmp_path, {"hooks": ["not", "an", "object"]})
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_MALFORMED
    assert _file(tmp_path).read_bytes() == raw


def test_the_installed_hook_command_runs_and_calls_host_session_registry_for_muse(tmp_path: Path) -> None:
    import shlex
    import subprocess
    import sys

    cmd = him.hook_command("SessionStart")
    assert "host_session_registry" in cmd and "--provider" in cmd and "muse" in cmd
    if sys.platform == "win32":
        pytest.skip("posix argv split")
    out = subprocess.run(shlex.split(cmd), input='{"session_id": "x"}', capture_output=True, text=True,
                         env={**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path)}, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert (out.returncode, out.stdout.strip(), out.stderr) == (0, "{}", "")  # muse sees no error text at its start
    ended = subprocess.run(shlex.split(him.hook_command("SessionEnd")), input="[]", capture_output=True, text=True,
                           env={**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path)}, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert ended.returncode == 0 and ended.stderr.startswith("host-session:")  # the registry module did run


def _groups(tmp_path: Path, event: str) -> list[dict]:
    return json.loads(_file(tmp_path).read_text())["hooks"][event]


def test_apply_installs_the_workflow_hooks_scoped_to_the_workflow_tool_keeping_foreign_handlers(tmp_path: Path) -> None:
    foreign = {"type": "command", "command": "other-tool --pre"}
    _seed(tmp_path, {"hooks": {"PreToolUse": [{"matcher": "bash", "hooks": [foreign]}]}})
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_WRITTEN
    for event in him.WORKFLOW_HOOK_EVENTS:
        owned = [g for g in _groups(tmp_path, event) if any(h["command"] == him.workflow_hook_command(event) for h in g["hooks"])]
        assert [g["matcher"] for g in owned] == [him.WORKFLOW_HOOK_MATCHER]
    assert {"matcher": "bash", "hooks": [foreign]} in _groups(tmp_path, "PreToolUse")
    assert him.verify(tmp_path, _env(tmp_path)) == []
    first = _file(tmp_path).read_bytes()
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_CURRENT
    assert _file(tmp_path).read_bytes() == first


def _guard_groups(tmp_path: Path) -> list[dict]:
    return [g for g in _groups(tmp_path, "PreToolUse") if any(him._guard_owned(h) for h in g["hooks"])]


def test_apply_registers_the_host_guard_pretooluse_group_and_keeps_foreign_and_workflow_groups(tmp_path: Path) -> None:
    foreign = {"type": "command", "command": "other-tool --pre"}
    _seed(tmp_path, {"hooks": {"PreToolUse": [{"matcher": "bash", "hooks": [foreign]}]}})
    him.apply(tmp_path, _env(tmp_path))
    groups = _guard_groups(tmp_path)
    assert groups == [{"matcher": him.GUARD_HOOK_MATCHER, "hooks": [{"type": "command", "command": him.guard_hook_command()}]}]
    assert "unimatrix-host-guard.py" in groups[0]["hooks"][0]["command"] and "--host muse" in groups[0]["hooks"][0]["command"]
    assert {"matcher": "bash", "hooks": [foreign]} in _groups(tmp_path, "PreToolUse")
    assert [g["matcher"] for g in _groups(tmp_path, "PreToolUse") if g["hooks"][0]["command"] == him.workflow_hook_command("PreToolUse")] == [him.WORKFLOW_HOOK_MATCHER]
    first = _file(tmp_path).read_bytes()
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_CURRENT
    assert _file(tmp_path).read_bytes() == first


def test_verify_names_the_host_guard_key_when_the_group_is_missing_and_apply_restores_it(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    doc = json.loads(_file(tmp_path).read_text())
    doc["hooks"]["PreToolUse"] = [g for g in doc["hooks"]["PreToolUse"] if not any(him._guard_owned(h) for h in g["hooks"])]
    _file(tmp_path).write_text(json.dumps(doc))
    assert him.verify(tmp_path, _env(tmp_path)) == ["hooks.PreToolUse.host-guard"]
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_WRITTEN
    assert len(_guard_groups(tmp_path)) == 1 and him.verify(tmp_path, _env(tmp_path)) == []


def test_a_stale_host_guard_group_is_replaced_not_duplicated(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    doc = json.loads(_file(tmp_path).read_text())
    owned = next(g for g in doc["hooks"]["PreToolUse"] if any(him._guard_owned(h) for h in g["hooks"]))
    owned["matcher"] = "bash"
    _file(tmp_path).write_text(json.dumps(doc))
    assert him.verify(tmp_path, _env(tmp_path)) == ["hooks.PreToolUse.host-guard"]
    him.apply(tmp_path, _env(tmp_path))
    assert [g["matcher"] for g in _guard_groups(tmp_path)] == [him.GUARD_HOOK_MATCHER]


def test_the_host_guard_matcher_covers_the_muse_shell_and_edit_tools_and_names_the_guard_script(tmp_path: Path) -> None:
    assert set(him.GUARD_HOOK_MATCHER.split("|")) == {"bash", "write_file", "edit_file", "apply_patch", "spawn_agent", "subagent", "subagent_spawn", "send_session_message", "list_peer_sessions"}
    assert him.GUARD_HOOK_SCRIPT == "unimatrix-host-guard.py"
    him.apply(tmp_path, _env(tmp_path))
    assert [g["matcher"] for g in _guard_groups(tmp_path)] == [him.GUARD_HOOK_MATCHER]


def test_the_host_guard_command_renders_per_platform_and_names_the_pinned_script_directory(tmp_path: Path) -> None:
    win = him.guard_hook_command(platform="win32")
    assert "\n" not in win and win.endswith("unimatrix-host-guard.py --host muse")
    him.apply(tmp_path, _env(tmp_path), interpreter="/opt/pinned/bin/python3", dest=tmp_path / "scripts")
    assert _guard_groups(tmp_path)[0]["hooks"][0]["command"] == f"/opt/pinned/bin/python3 {tmp_path / 'scripts' / 'unimatrix-host-guard.py'} --host muse"


def test_uninstall_removes_the_host_guard_group_and_keeps_a_foreign_guard(tmp_path: Path) -> None:
    foreign = {"type": "command", "command": "guard"}
    _seed(tmp_path, {"hooks": {"PreToolUse": [{"matcher": "bash", "hooks": [foreign]}]}})
    him.apply(tmp_path, _env(tmp_path))
    assert _guard_groups(tmp_path)
    him.uninstall(tmp_path, _env(tmp_path))
    assert _groups(tmp_path, "PreToolUse") == [{"matcher": "bash", "hooks": [foreign]}]


def test_a_guard_handler_for_another_host_is_not_owned_and_survives_apply_and_uninstall(tmp_path: Path) -> None:
    foreign = {"type": "command", "command": "python unimatrix-host-guard.py --host codex"}
    assert not him._guard_owned(foreign)
    _seed(tmp_path, {"hooks": {"PreToolUse": [{"matcher": "bash", "hooks": [foreign]}]}})
    him.apply(tmp_path, _env(tmp_path))
    assert {"matcher": "bash", "hooks": [foreign]} in _groups(tmp_path, "PreToolUse")
    him.uninstall(tmp_path, _env(tmp_path))
    assert _groups(tmp_path, "PreToolUse") == [{"matcher": "bash", "hooks": [foreign]}]


def test_a_workflow_hook_with_the_wrong_matcher_is_replaced_not_duplicated(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    doc = json.loads(_file(tmp_path).read_text())
    owned = next(g for g in doc["hooks"]["PostToolUse"] if g["hooks"][0]["command"] == him.workflow_hook_command("PostToolUse"))
    owned["matcher"] = ""
    _file(tmp_path).write_text(json.dumps(doc))
    assert him.verify(tmp_path, _env(tmp_path)) == ["hooks.PostToolUse"]
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_WRITTEN
    assert [g["matcher"] for g in _groups(tmp_path, "PostToolUse")] == [him.WORKFLOW_HOOK_MATCHER]


def test_the_workflow_hook_command_names_this_checkouts_script_and_runs_clean_on_an_unrelated_payload(tmp_path: Path) -> None:
    import shlex
    import subprocess
    import sys

    cmd = him.workflow_hook_command("PreToolUse")
    assert him.WORKFLOW_HOOK_SCRIPT in cmd and him.WORKFLOW_HOOK_FLAG in cmd
    if sys.platform == "win32":
        pytest.skip("posix argv split")
    out = subprocess.run(shlex.split(cmd), input='{"session_id": "x", "tool_name": "bash"}', capture_output=True,
                         text=True, env={**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path)}, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0 and out.stdout.strip() == ""


def _workflow_file(tmp_path: Path) -> Path:
    return _file(tmp_path).parent / him.WORKFLOW_DIR / f"{him.WORKFLOW_NAME}.js"


def test_apply_writes_the_saved_workflow_idempotently_and_check_writes_nothing(tmp_path: Path) -> None:
    assert him.apply(tmp_path, _env(tmp_path), check=True).workflow == him.MCP_WOULD_WRITE
    assert not _workflow_file(tmp_path).exists()
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.workflow == him.MCP_WRITTEN and r.workflow_path == _workflow_file(tmp_path)
    assert _workflow_file(tmp_path) in r.written_paths
    assert _workflow_file(tmp_path).read_text() == him.workflow_script()
    assert him.apply(tmp_path, _env(tmp_path)).workflow == him.MCP_CURRENT


def test_verify_names_a_missing_or_edited_saved_workflow_and_apply_restores_it(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    _workflow_file(tmp_path).write_text("// edited\n")
    assert him.verify(tmp_path, _env(tmp_path)) == [f"workflows/{him.WORKFLOW_NAME}.js"]
    him.apply(tmp_path, _env(tmp_path))
    assert him.verify(tmp_path, _env(tmp_path)) == []


def test_the_saved_workflow_follows_the_run_through_this_checkouts_follower_to_its_terminal_outcome() -> None:
    script = him.workflow_script()
    assert script.startswith("// coordinator-managed:") and 'name: "coordinator-engine-run"' in script
    assert "args.engine_run_id" in script and "args.native_session_id" in script and '"unknown"' in script
    assert "export default async function workflow(host)" in script and "host.agent" in script and "Agent.start" not in script and "Phase.create" not in script
    assert "terminal_outcome" in script and "followed_to_end" in script
    follow = json.loads(script.split("const FOLLOW = ", 1)[1].split(";\n", 1)[0])
    assert follow == him.follow_command() and follow.endswith(him.FOLLOW_RUN_FLAG)
    assert him.WORKFLOW_HOOK_SCRIPT in follow


def test_the_saved_workflow_is_valid_javascript_for_the_muse_module_shape(tmp_path: Path) -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("no node to parse the module")
    path = tmp_path / "wf.mjs"
    path.write_text(him.workflow_script(), encoding="utf-8")
    out = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr


def test_the_saved_workflow_runs_to_the_terminal_outcome_in_a_stubbed_workflow_runtime(tmp_path: Path) -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("no node to run the module")
    path = tmp_path / "wf.mjs"
    path.write_text(him.workflow_script(), encoding="utf-8")
    harness = tmp_path / "run.mjs"
    harness.write_text(
        "const stages = ['minted', 'staged', 'landed'];\n"
        "const commands = [];\n"
        "globalThis.args = { engine_run_id: 'run-1', native_session_id: 'sess-1' };\n"
        "const host = { agent: async (o) => { commands.push(o.input); const s = stages.shift();\n"
        "  return { data: { run_id: 'run-1', stage: s, terminal: s === 'landed' ? 'landed' : '' } }; } };\n"
        f"const mod = await import({json.dumps(path.as_uri())});\n"
        "const out = await mod.default(host);\n"
        "console.log(JSON.stringify({ out, commands }));\n", encoding="utf-8")
    run = subprocess.run([node, str(harness)], capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert run.returncode == 0, run.stderr
    seen = json.loads(run.stdout)
    assert seen["out"] == {"engine_run_id": "run-1", "stages": ["minted", "staged", "landed"],
                           "terminal_outcome": "landed", "followed_to_end": True, "refusal": None}
    assert [c.split("sess-1 run-1 ")[1].split("\n")[0] for c in seen["commands"]] == ["-", "minted", "staged"]


def test_a_follower_that_returns_nothing_ends_the_workflow_without_claiming_completion(tmp_path: Path) -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("no node to run the module")
    path = tmp_path / "wf.mjs"
    path.write_text(him.workflow_script(), encoding="utf-8")
    harness = tmp_path / "run.mjs"
    harness.write_text(
        "globalThis.args = {};\n"
        "const host = { agent: async () => ({ data: null }) };\n"
        f"const mod = await import({json.dumps(path.as_uri())});\n"
        "console.log(JSON.stringify(await mod.default(host)));\n", encoding="utf-8")
    run = subprocess.run([node, str(harness)], capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {"engine_run_id": "unknown", "stages": [], "terminal_outcome": None,
                                      "followed_to_end": False, "refusal": "follower returned no stage"}


def test_the_saved_workflow_lands_where_muse_reads_it_not_under_muse_home(tmp_path: Path) -> None:
    muse_home = tmp_path / "custom-muse-home"
    env = _env(tmp_path, MUSE_HOME=str(muse_home))
    r = him.apply(tmp_path, env)
    assert r.workflow_path == tmp_path / ".config" / "muse" / "workflows" / f"{him.WORKFLOW_NAME}.js"
    assert r.workflow_path.read_text() == him.workflow_script()
    assert not (muse_home / him.WORKFLOW_DIR).exists()
    assert him.verify(tmp_path, env) == []


def test_the_saved_workflow_follows_xdg_config_home(tmp_path: Path) -> None:
    xdg = tmp_path / "xdg"
    env = _env(tmp_path, XDG_CONFIG_HOME=str(xdg))
    r = him.apply(tmp_path, env)
    assert r.workflow_path == xdg / "muse" / "workflows" / f"{him.WORKFLOW_NAME}.js"
    assert r.workflow_path.is_file() and not (tmp_path / ".config" / "muse" / "workflows").exists()


def test_the_status_row_handler_sits_beside_the_registry_handler_on_session_start(tmp_path: Path) -> None:
    foreign = {"type": "command", "command": "other-tool --start"}
    _seed(tmp_path, {"hooks": {"SessionStart": [{"matcher": "", "hooks": [foreign]}]}})
    him.apply(tmp_path, _env(tmp_path))
    commands = [h["command"] for h in _handlers(tmp_path, "SessionStart")]
    assert commands.count(him.row_hook_command()) == 1 and commands.count(him.hook_command("SessionStart")) == 1
    assert foreign in _handlers(tmp_path, "SessionStart")
    assert him.ROW_HOOK_FLAG in him.row_hook_command() and him.WORKFLOW_HOOK_SCRIPT in him.row_hook_command()
    assert not [c for c in (h["command"] for h in _handlers(tmp_path, "SessionEnd")) if him.ROW_HOOK_FLAG in c]
    first = _file(tmp_path).read_bytes()
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_CURRENT and _file(tmp_path).read_bytes() == first


def test_a_missing_or_edited_status_row_handler_is_named_and_restored_without_touching_the_registry_one(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    doc = json.loads(_file(tmp_path).read_text())
    for group in doc["hooks"]["SessionStart"]:
        group["hooks"] = [h for h in group["hooks"] if him.ROW_HOOK_FLAG not in h["command"]]
    _file(tmp_path).write_text(json.dumps(doc))
    assert him.verify(tmp_path, _env(tmp_path)) == ["hooks.SessionStart.status-row"]
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_WRITTEN
    assert him.verify(tmp_path, _env(tmp_path)) == []
    assert [h["command"] for h in _handlers(tmp_path, "SessionStart")].count(him.hook_command("SessionStart")) == 1


def test_the_installed_row_hook_command_runs_clean_on_an_unusable_payload(tmp_path: Path) -> None:
    import shlex
    import subprocess

    if sys.platform == "win32":
        pytest.skip("posix argv split")
    out = subprocess.run(shlex.split(him.row_hook_command()), input='{"session_id": "bad id"}', capture_output=True,
                         text=True, env={**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path)}, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0 and out.stdout == ""


def test_uninstall_removes_every_owned_artifact_and_keeps_everything_personal(tmp_path: Path) -> None:
    foreign_hook = {"type": "command", "command": "other-tool --start"}
    personal_workflow = _workflow_file(tmp_path).parent / "mine.js"
    _seed(tmp_path, {"tui": {"verbose_output": "less"}, "hooks": {
        "SessionStart": [{"matcher": "", "hooks": [foreign_hook]}],
        "PreToolUse": [{"matcher": "bash", "hooks": [{"type": "command", "command": "guard"}]}]}})
    personal = "# my rules\nalways be terse\n"
    _agents(tmp_path).write_text(personal, encoding="utf-8")
    personal_workflow.parent.mkdir(parents=True)
    personal_workflow.write_text("// mine\n")
    him.apply(tmp_path, _env(tmp_path), catalog_root=tmp_path / "skills")
    assert _workflow_file(tmp_path).is_file()
    changed = him.uninstall(tmp_path, _env(tmp_path))
    assert set(changed) == {str(_file(tmp_path)), str(_workflow_file(tmp_path)), str(_agents(tmp_path))}
    doc = json.loads(_file(tmp_path).read_text())
    assert doc["hooks"] == {"SessionStart": [{"matcher": "", "hooks": [foreign_hook]}],
                            "PreToolUse": [{"matcher": "bash", "hooks": [{"type": "command", "command": "guard"}]}]}
    assert doc["tui"] == {"verbose_output": "less"}
    assert not _workflow_file(tmp_path).exists() and personal_workflow.read_text() == "// mine\n"
    assert _agents(tmp_path).read_text(encoding="utf-8") == personal
    assert him.uninstall(tmp_path, _env(tmp_path)) == ()


def test_uninstall_leaves_a_personal_workflow_of_the_same_name_alone(tmp_path: Path) -> None:
    _workflow_file(tmp_path).parent.mkdir(parents=True)
    _workflow_file(tmp_path).write_text("// my own coordinator-engine-run\n")
    assert him.uninstall(tmp_path, _env(tmp_path)) == ()
    assert _workflow_file(tmp_path).read_text() == "// my own coordinator-engine-run\n"


def test_uninstall_leaves_an_unreadable_settings_file_byte_identical(tmp_path: Path) -> None:
    _file(tmp_path).parent.mkdir(parents=True)
    _file(tmp_path).write_bytes(b"{ not json")
    assert him.uninstall(tmp_path, _env(tmp_path)) == ()
    assert _file(tmp_path).read_bytes() == b"{ not json"


def test_the_machine_mutation_switch_refuses_uninstall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    him.apply(tmp_path, _env(tmp_path))
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(him.HostInstallRefused):
        him.uninstall(tmp_path, _env(tmp_path))
    assert _workflow_file(tmp_path).is_file()


def test_the_tests_never_reach_the_real_host_roots(tmp_path: Path) -> None:
    for name in ("MUSE_HOME", "XDG_CONFIG_HOME", "VIBE_HOME"):
        assert name not in os.environ
    assert Path.home() == tmp_path / "hosthome"


def test_the_machine_mutation_switch_refuses_the_workflow_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    him.apply(tmp_path, _env(tmp_path))
    _workflow_file(tmp_path).write_text("// edited\n")
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(him.HostInstallRefused):
        him.apply(tmp_path, _env(tmp_path))
    assert _workflow_file(tmp_path).read_text() == "// edited\n"


def _agents(tmp_path: Path) -> Path:
    return _file(tmp_path).parent / him.INSTR_FILE


def test_catalog_root_writes_a_managed_block_and_keeps_personal_text_through_reapply(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _agents(tmp_path).parent.mkdir(parents=True)
    personal = "# my rules\nalways be terse\n"
    _agents(tmp_path).write_text(personal, encoding="utf-8")
    r = him.apply(tmp_path, _env(tmp_path), catalog_root=root)
    assert (r.instructions, r.instructions_path) == (him.MCP_WRITTEN, _agents(tmp_path))
    assert _agents(tmp_path) in r.written_paths
    text = _agents(tmp_path).read_text(encoding="utf-8")
    assert text.startswith(personal) and f"Coordinator skill catalog (full): {root}" in text
    assert him.verify(tmp_path, _env(tmp_path), catalog_root=root) == []
    first = _agents(tmp_path).read_bytes()
    again = him.apply(tmp_path, _env(tmp_path), catalog_root=root)
    assert again.instructions == him.MCP_CURRENT and _agents(tmp_path).read_bytes() == first
    _agents(tmp_path).write_text("# edited\n" + text.replace("always be terse", "always be brief"), encoding="utf-8")
    moved = tmp_path / "other"
    assert him.verify(tmp_path, _env(tmp_path), catalog_root=moved) == [him.INSTR_FILE]
    assert him.apply(tmp_path, _env(tmp_path), catalog_root=moved).instructions == him.MCP_WRITTEN
    after = _agents(tmp_path).read_text(encoding="utf-8")
    assert after.startswith("# edited\n# my rules\nalways be brief\n") and str(moved) in after and str(root) not in after


def test_no_catalog_root_writes_no_instruction_file(tmp_path: Path) -> None:
    r = him.apply(tmp_path, _env(tmp_path), catalog_root=None)
    assert (r.instructions, r.instructions_path) == (him.INSTR_SKIPPED, None)
    assert not _agents(tmp_path).exists()
    assert him.verify(tmp_path, _env(tmp_path), catalog_root=None) == []


def test_an_unset_catalog_root_resolves_from_the_content_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(him, "default_catalog_root", lambda: tmp_path / "resolved")
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.instructions == him.MCP_WRITTEN and "resolved" in _agents(tmp_path).read_text(encoding="utf-8")


def test_check_writes_no_instruction_file_and_an_incomplete_block_is_left_alone(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    assert him.apply(tmp_path, _env(tmp_path), check=True, catalog_root=root).instructions == him.MCP_WOULD_WRITE
    assert not _agents(tmp_path).exists()
    _agents(tmp_path).parent.mkdir(parents=True)
    broken = f"mine\n{him.INSTR_BEGIN}\nno end\n".encode()
    _agents(tmp_path).write_bytes(broken)
    r = him.apply(tmp_path, _env(tmp_path), catalog_root=root)
    assert r.instructions == him.MCP_MALFORMED and r.notes and _agents(tmp_path).read_bytes() == broken


def test_the_machine_mutation_switch_refuses_the_instruction_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "skills"
    him.apply(tmp_path, _env(tmp_path), catalog_root=None)
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(him.HostInstallRefused):
        him.apply(tmp_path, _env(tmp_path), catalog_root=root)
    assert not _agents(tmp_path).exists()


def test_uninstall_guards_the_workflow_and_instruction_paths_not_only_the_settings_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.install import substrate

    scoped = tmp_path / "scoped"
    outside = tmp_path / "outside"
    env = _env(tmp_path, MUSE_HOME=str(scoped / "muse"), XDG_CONFIG_HOME=str(outside))
    him.apply(tmp_path, env, catalog_root=tmp_path / "skills")
    workflow = him.workflow_file(tmp_path, env)
    assert workflow.is_file() and workflow.is_relative_to(outside)

    def refuse_outside(path: str, *, what: str, check_temp_path: bool = True) -> str | None:
        return None if Path(path).is_relative_to(scoped) else f"refusing to {what}: {path}"

    monkeypatch.setattr(substrate, "_refuse_machine_mutation", refuse_outside)
    with pytest.raises(him.HostInstallRefused):
        him.uninstall(tmp_path, env)
    assert workflow.is_file()


def test_uninstall_leaves_non_utf8_personal_files_alone(tmp_path: Path) -> None:
    _workflow_file(tmp_path).parent.mkdir(parents=True)
    _workflow_file(tmp_path).write_bytes(b"\xff\xfe personal")
    _agents(tmp_path).write_bytes(b"\xff\xfe personal")
    assert him.uninstall(tmp_path, _env(tmp_path)) == ()
    assert _workflow_file(tmp_path).read_bytes() == b"\xff\xfe personal"
    assert _agents(tmp_path).read_bytes() == b"\xff\xfe personal"


def test_apply_replaces_a_non_utf8_workflow_file_without_raising(tmp_path: Path) -> None:
    _workflow_file(tmp_path).parent.mkdir(parents=True)
    _workflow_file(tmp_path).write_bytes(b"\xff\xfe personal")
    assert him.apply(tmp_path, _env(tmp_path), check=True).workflow == him.MCP_WOULD_WRITE


def test_the_win32_hook_command_is_one_line_and_its_code_still_runs(tmp_path: Path) -> None:
    import re
    import subprocess

    cmd = him.hook_command("SessionStart", platform="win32")
    assert "\n" not in cmd and "\r" not in cmd and "host_session_registry" in cmd
    code = re.search(r"-c (.*)$", cmd).group(1)
    code = code[1:-1].replace('\\"', '"') if code.startswith('"') else code
    out = subprocess.run([sys.executable, "-c", code], input='{"session_id": "x"}', capture_output=True,
                         text=True, env={**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path)}, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0 and out.stdout.strip() == "{}"


def _commands(path: Path) -> list[str]:
    hooks = json.loads(path.read_text())["hooks"]
    return [h["command"] for groups in hooks.values() for g in groups for h in g["hooks"]]


def test_every_hook_command_runs_the_given_interpreter_and_a_rerun_elsewhere_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pin = "/opt/pinned/bin/python3"
    him.apply(tmp_path, _env(tmp_path), interpreter=pin, dest=tmp_path / "scripts")
    before = _file(tmp_path).read_bytes()
    assert all(c.startswith(pin + " ") for c in _commands(_file(tmp_path)))
    assert him.verify(tmp_path, _env(tmp_path), interpreter=pin, dest=tmp_path / "scripts") == []
    monkeypatch.setattr(sys, "executable", "/opt/homebrew/opt/python@3.15/bin/python3.15")
    assert him.apply(tmp_path, _env(tmp_path), interpreter=pin, dest=tmp_path / "scripts").mcp == him.MCP_CURRENT
    assert _file(tmp_path).read_bytes() == before
    assert him.verify(tmp_path, _env(tmp_path), interpreter="/opt/other/python3", dest=tmp_path / "scripts") != []


def test_a_hook_written_for_another_interpreter_is_replaced_not_duplicated(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path), interpreter="/old/python3", dest=tmp_path / "scripts")
    assert him.apply(tmp_path, _env(tmp_path), interpreter="/new/python3", dest=tmp_path / "scripts").mcp == him.MCP_WRITTEN
    commands = _commands(_file(tmp_path))
    assert commands and all(c.startswith("/new/python3 ") for c in commands) and not any("/old/python3" in c for c in commands)
    assert len([c for c in commands if "host_session_registry" in c]) == 2


def test_the_registry_hook_given_a_script_directory_names_no_engine_path(tmp_path: Path) -> None:
    engine = str(Path(him.__file__).resolve().parents[2])
    scripts = tmp_path / "settings" / "unimatrix"
    him.apply(tmp_path, _env(tmp_path), interpreter=sys.executable, dest=scripts)
    registry = [c for c in _commands(_file(tmp_path)) if "host_session_registry" in c]
    assert registry and all("hook_roots" in c and engine not in c and str(scripts) in c for c in registry)
    assert him.hook_command("SessionStart").count(engine) == 1


def _installed_registry_hook(tmp_path: Path) -> tuple[str, dict[str, str]]:
    import shutil

    settings = tmp_path / "settings"
    scripts = settings / "unimatrix"
    (settings / "machine-local").mkdir(parents=True)
    shutil.copytree(Path(him.__file__).resolve().parents[2] / "coordinator" / "bin" / "_unimatrix", scripts / "_unimatrix",
                    ignore=shutil.ignore_patterns("__pycache__"))
    him.apply(tmp_path, _env(tmp_path), interpreter=sys.executable, dest=scripts)
    command = next(c for c in _commands(_file(tmp_path)) if "host_session_registry" in c and "SessionStart" in c)
    env = {k: v for k, v in os.environ.items() if not k.startswith("COORDINATOR_")}
    env["COORDINATOR_SETTINGS_HOME"] = str(settings)
    return command, env


def test_the_installed_registry_hook_resolves_the_engine_from_the_registry_at_run_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    command, env = _installed_registry_hook(tmp_path)
    engine = Path(him.__file__).resolve().parents[2]
    (tmp_path / "settings" / "machine-local" / "registry.local.toml").write_text(f'[repos]\nagent_klabauter = "{engine.as_posix()}"\n')
    done = subprocess.run(command, shell=True, input="{}", capture_output=True, text=True, env=env, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert "HookRootsError" not in done.stderr and "No module named" not in done.stderr, done.stderr


def test_the_installed_registry_hook_names_the_key_and_path_when_the_engine_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    command, env = _installed_registry_hook(tmp_path)
    done = subprocess.run(command, shell=True, input="{}", capture_output=True, text=True, env=env, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode != 0 and "repos.agent_klabauter" in done.stderr
    (tmp_path / "settings" / "machine-local" / "registry.local.toml").write_text(f'[repos]\nagent_klabauter = "{(tmp_path / "gone").as_posix()}"\n')
    done = subprocess.run(command, shell=True, input="{}", capture_output=True, text=True, env=env, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode != 0 and "gone" in done.stderr and "not a directory" in done.stderr


def test_the_saved_workflow_script_is_complete_without_a_node_runtime() -> None:
    script = him.workflow_script()
    assert "__FOLLOW__" not in script
    assert json.dumps(him.follow_command()) in script
    assert "export default" in script


def test_guard_and_registry_ownership_recognize_quoted_args_and_legacy_marker() -> None:
    assert him._guard_owned({"command": '"python" "/opt/bin/unimatrix-host-guard.py" "--host" "muse"'}) is True
    assert him._guard_owned({"command": "'python3' '/opt/bin/unimatrix-host-guard.py' '--host' 'codex'"}) is False
    assert him._registry_owned(
        {"command": "python3 -c \"from coordinator_core.session import external_registry as r; r.main(['--provider','muse'])\""}
    ) is True
