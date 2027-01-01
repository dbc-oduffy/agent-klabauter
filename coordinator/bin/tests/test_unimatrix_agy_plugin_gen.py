"""Behavior pins for unimatrix-plugin-gen.py (table-driven plugin tree translation) and its installer wiring."""
import ast
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_BIN = Path(__file__).resolve().parents[1]


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, _BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen = _load("unimatrix_plugin_gen", "unimatrix-plugin-gen.py")
ui = _load("unimatrix_install_for_gen", "unimatrix-install.py")

_DOOR = '"${COORDINATOR_SETTINGS_HOME:-$HOME/.agent-coordinator-settings}/bin/hook-run"'
_PASS2 = "; rc=$?; [ $rc -eq 2 ] && rc=0; exit $rc"


def _door_cmd(name) -> str:
    return f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} hooks.{name}"


HOOKS = {
    "description": "top level string agy refuses",
    "hooks": {
        "PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "description": "d", "command": _door_cmd("a")}]},
            {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": _door_cmd("b")}]},
            {"matcher": "Weird", "hooks": [{"type": "command", "command": _door_cmd("c")}]},
        ],
        "SessionStart": [{"hooks": [{"type": "command", "command": "python ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/run.py"}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "z"}]}],
    },
}


def _agent(name, model) -> str:
    return f"---\r\nname: {name}\r\nmodel: {model}\r\ntools: [Read]\r\n---\r\nbody ${{CLAUDE_PLUGIN_ROOT}}/x\r\n"


@pytest.fixture
def plugin(tmp_path: Path):
    root = tmp_path / "src" / "plugin"
    for n, m in (("a-opus", "opus"), ("a-sonnet", "sonnet"), ("a-haiku", "haiku"), ("a-odd", "gpt-9")):
        (root / "agents").mkdir(parents=True, exist_ok=True)
        (root / "agents" / f"{n}.md").write_bytes(_agent(n, m).encode())
    (root / "commands" / "sub").mkdir(parents=True)
    (root / "commands" / "foo.md").write_bytes(b"---\r\ndescription: Foo\r\n---\r\nrun foo\r\n")
    (root / "commands" / "sub" / "bar.md").write_bytes(b"no frontmatter, no trailing newline")
    (root / "skills" / "real-dir").mkdir(parents=True)
    (root / "skills" / "real-dir" / "SKILL.md").write_bytes(b"---\nname: real-name\ndescription: R\n---\nbody\n")
    (root / "skills" / "real-dir" / "ref.txt").write_bytes(b"ref\r\n")
    (root / "skills" / "flat.md").write_bytes(b"flat skill\n")
    (root / "skills" / "codex-core-skills.txt").write_text("foo\nsub-bar\nreal-dir\n")
    (root / "hooks" / "scripts").mkdir(parents=True)
    (root / "hooks" / "hooks.json").write_text(json.dumps(HOOKS), encoding="utf-8")
    (root / "hooks" / "scripts" / "run.py").write_bytes(b"print(1)\r\n")
    (root / "extras").mkdir()
    (root / "extras" / "x.txt").write_bytes(b"x\n")
    (root.parent / "global-doctrine" / "rules").mkdir(parents=True)
    (root.parent / "global-doctrine" / "CLAUDE.md").write_bytes(b"# doctrine\r\n")
    (root.parent / "global-doctrine" / "rules" / "rules.md").write_bytes(b"- rule\n")
    return root


def _tree(out):
    found = {p.relative_to(out).as_posix(): p.read_bytes() for p in out.rglob("*") if p.is_file()}
    return dict(sorted(found.items()))


def _include_core(plugin, *names):
    manifest = plugin / "skills" / "codex-core-skills.txt"
    manifest.write_text(manifest.read_text() + "".join(f"{name}\n" for name in names))


def test_agy_resident_core_selection_and_invalid_manifest_preserve_tree(plugin, tmp_path):
    manifest = plugin / "skills" / "codex-core-skills.txt"
    (plugin / "commands" / "merging-to-main.md").write_text("Merge\n")
    manifest.write_text("# installed core\nsub-bar\nmerge-to-main\n")
    out = tmp_path / "out"
    gen.validate_agy_core(plugin)
    assert not out.exists()
    gen.generate(plugin, out, "agy")
    before = _tree(out)
    assert {p for p in before if p.startswith("skills/")} == {
        "skills/sub-bar/SKILL.md", "skills/merging-to-main/SKILL.md",
        f"skills/{gen.TOOL_SURFACE_SKILL}/SKILL.md",
    }
    assert (plugin / "skills" / "real-dir" / "ref.txt").is_file()
    assert (plugin / "commands" / "foo.md").is_file()
    gen.generate(plugin, out, "agy")
    assert _tree(out) == before
    (plugin / "commands" / "hidden.md").write_text("---\nuser-invocable: false\n---\nHidden\n")
    for invalid in ("", "../foo\n", "unknown\n", "hidden\n", None):
        if invalid is None:
            manifest.unlink()
        else:
            manifest.write_text(invalid)
        with pytest.raises(ValueError, match="core skills"):
            gen.generate(plugin, out, "agy")
        with pytest.raises(ValueError, match="core skills"):
            gen.validate_agy_core(plugin)
        assert _tree(out) == before


def _unmapped(report):
    return {(u["kind"], u["source"]) for u in report["unmapped"]}


def test_tiers_translated_and_unknown_model_dropped_and_reported(plugin, tmp_path: Path) -> None:
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    t = _tree(out)
    assert b"model: pro\n" in t["agents/a-opus.md"]
    assert b"model: flash\n" in t["agents/a-sonnet.md"]
    assert b"model: flash_lite\n" in t["agents/a-haiku.md"]
    assert b"model:" not in t["agents/a-odd.md"]
    assert ("agent-model", "agents/a-odd.md") in _unmapped(report)
    assert b"${PLUGIN_ROOT}/x" in t["agents/a-opus.md"] and b"CLAUDE_PLUGIN_ROOT" not in t["agents/a-opus.md"]


def test_agent_tools_become_agy_native_names_and_unmapped_are_dropped_and_reported(plugin, tmp_path: Path) -> None:
    claude = {"Bash", "PowerShell", "Read", "Grep", "Glob", "Edit", "ToolSearch", "mcp__project-rag__project_symbol", "TaskCreate"}
    (plugin / "agents" / "b-inline.md").write_bytes(
        b"---\nname: b-inline\ntools: [Read, Bash, PowerShell, ToolSearch, mcp__project-rag__project_symbol]\n---\nbody\n")
    (plugin / "agents" / "b-csv.md").write_bytes(b"---\nname: b-csv\ntools: Read, Grep, Glob, Edit\nmodel: opus\n---\nbody\n")
    (plugin / "agents" / "b-block.md").write_bytes(b"---\nname: b-block\ntools:\n  - Bash\n  - Write\n  - ToolSearch\nmodel: opus\n---\nbody\n")
    (plugin / "agents" / "b-none.md").write_bytes(b"---\nname: b-none\ntools: [TaskCreate]\n---\nbody\n")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    t = _tree(out)
    assert b"tools: [read_file, send_message]\n" in t["agents/a-opus.md"]
    assert b"tools: [read_file, run_command, manage_task, send_message]\n" in t["agents/b-inline.md"]
    assert b"tools: [read_file, edit_file, send_message]\n" in t["agents/b-csv.md"]
    assert b"tools: [run_command, manage_task, write_file, send_message]\nmodel: pro\n" in t["agents/b-block.md"]
    assert b"tools:" not in t["agents/b-none.md"]
    for rel, data in t.items():
        if rel.startswith("agents/"):
            decoded = data.decode()
            (line,) = [ln for ln in decoded.split("\n") if ln.startswith("tools:")] or [""]
            assert not claude & set(re.findall(r"[\w-]+", line)), rel
            assert not {"call_mcp_tool", "list_resources", "read_resource"} & set(re.findall(r"[\w-]+", line)), rel
    reasons = {u["reason"] for u in report["unmapped"] if u["kind"] == "agent-tool"}
    assert "tool 'TaskCreate' has no agy name; dropped" in reasons
    assert "tool 'ToolSearch' has no agy name; dropped" in reasons
    assert "tool 'mcp__project-rag__project_symbol' has no agy name; dropped" in reasons
    assert not any(f"'{t}'" in r for r in reasons for t in ("Read", "Bash", "PowerShell"))


def test_generated_agents_carry_no_ide_only_tool_and_are_subagents(plugin, tmp_path: Path) -> None:
    (plugin / "agents" / "b-glob.md").write_bytes(b"---\nname: b-glob\ntools: [Glob, Grep, WebSearch, Agent]\nmainAgent: true\n---\nbody\n")
    (plugin / "agents" / "b-notools.md").write_bytes(b"---\nname: b-notools\n---\nbody\n")
    (plugin / "agents" / "group-em-assistant.md").write_bytes(
        b'---\nname: group-em-assistant\ntools: ["Read", "Bash", "PowerShell", "Write", "SendMessage", "ToolSearch"]\n---\nbody\n')
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    agents = {k: v.decode() for k, v in _tree(out).items() if k.startswith("agents/")}
    assert len(agents) == len(list((plugin / "agents").glob("*.md")))
    for rel, text in agents.items():
        assert "find_by_name" not in text and "grep_search" not in text, rel
        assert "call_mcp_tool" not in text and "list_resources" not in text and "read_resource" not in text, rel
        assert "\nsubagent: true\n" in text and "\nmainAgent: false\n" in text and "mainAgent: true" not in text, rel
    assert "tools: [read_file, search_web, invoke_subagent, send_message]\n" in agents["agents/b-glob.md"]
    assert "tools: [read_file, run_command, manage_task, write_file, send_message]\n" in agents["agents/group-em-assistant.md"]
    assert "tools:" not in agents["agents/b-notools.md"]
    assert all("tools: [" not in a or "send_message" in a for a in agents.values())


def test_other_mapped_claude_tools_become_native_names(plugin, tmp_path: Path) -> None:
    (plugin / "agents" / "b-misc.md").write_bytes(
        b"---\nname: b-misc\ntools: [SendMessage, WebFetch, AskUserQuestion, Workflow, MultiEdit, NotebookEdit]\n---\nbody\n")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    text = (out / "agents" / "b-misc.md").read_text(encoding="utf-8")
    assert "tools: [send_message, search_web, ask_question, run_workflow, edit_file, notebook_edit]\n" in text
    assert not [u for u in report["unmapped"] if u["kind"] == "agent-tool" and u["source"] == "agents/b-misc.md"]


def test_null_tier_drops_model_and_reports(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    table = gen.load_table()
    table["agy"]["tiers"]["haiku"] = None
    monkeypatch.setattr(gen, "load_table", lambda: table)
    report = gen.generate(plugin, tmp_path / "out", "agy")
    assert b"model:" not in (tmp_path / "out" / "agents" / "a-haiku.md").read_bytes()
    assert ("agent-model", "agents/a-haiku.md") in _unmapped(report)


def test_hooks_at_root_schema_matchers_and_plugin_root(plugin, tmp_path: Path) -> None:
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    assert not (out / "hooks" / "hooks.json").exists()
    data = json.loads((out / "hooks.json").read_text(encoding="utf-8"))
    assert "description" not in data
    assert "hooks" not in data
    pre = data["pre-tool-use"]["PreToolUse"]
    assert [g["matcher"] for g in pre] == ["run_command|manage_task", "edit_file|write_file", "Weird"]
    assert "description" not in pre[0]["hooks"][0]
    assert pre[0]["hooks"][0]["command"].endswith(" hooks.a")
    (start,) = data["session-start"]["SessionStart"]
    assert start["command"] == f"python {out.resolve().as_posix()}/hooks/scripts/run.py"
    assert not any("UserPromptSubmit" in v for v in data.values())
    assert {("matcher", "hooks/hooks.json"), ("hook-event", "hooks/hooks.json")} <= _unmapped(report)


def test_hooks_json_is_keyed_by_hook_name_with_count_matching_source_events(plugin, tmp_path: Path) -> None:
    hooks = json.loads((plugin / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    hooks["hooks"]["SessionStart"] = [{"hooks": [{"type": "command", "command": "s"}]}]
    hooks["hooks"]["PostToolUse"] = [{"matcher": "Bash", "hooks": [{"type": "command", "command": "p"}]}]
    (plugin / "hooks" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    data = json.loads((out / "hooks.json").read_text(encoding="utf-8"))
    supported = set(hooks["hooks"]) & set(gen.load_table()["agy"]["hook_events"])
    assert "hooks" not in data
    assert len(data) == len(supported) == 3
    for name, body in data.items():
        assert isinstance(body, dict) and len(body) == 1, name
        (event,) = body
        assert event in supported and isinstance(body[event], list) and body[event], name


def test_claude_only_tool_names_are_rewritten_in_matchers(plugin, tmp_path: Path) -> None:
    claude_only = {"Read", "Grep", "Glob", "MultiEdit", "NotebookEdit"}
    hooks = {"hooks": {"PreToolUse": [
        {"matcher": "Read|Grep|Glob", "hooks": [{"type": "command", "command": _door_cmd("a")}]},
        {"matcher": "Write|Edit|MultiEdit|NotebookEdit", "hooks": [{"type": "command", "command": _door_cmd("b")}]},
        {"matcher": "Write|Edit|MultiEdit|Bash|PowerShell", "hooks": [{"type": "command", "command": _door_cmd("c")}]},
    ]}}
    (plugin / "hooks" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    pre = json.loads((out / "hooks.json").read_text(encoding="utf-8"))["pre-tool-use"]["PreToolUse"]
    assert [g["matcher"] for g in pre] == [
        "read_file",
        "write_file|edit_file|notebook_edit",
        "write_file|edit_file|run_command|manage_task"]
    for g in pre:
        assert not claude_only & set(g["matcher"].split("|"))
    assert not any(u["kind"] == "matcher" and any(f"'{t}'" in u["reason"] for t in claude_only) for u in report["unmapped"])


def test_mcp_matcher_maps_to_call_mcp_tool_and_filters_on_the_server(plugin, tmp_path: Path) -> None:
    hooks = {"hooks": {"PostToolUse": [
        {"matcher": "mcp__example-retrieval-repo__.*|Agent|SendMessage|AskUserQuestion|Workflow",
         "hooks": [{"type": "command", "command": _door_cmd("a")}]},
        {"matcher": "Bash", "hooks": [{"type": "command", "command": _door_cmd("b")}]},
    ]}}
    (plugin / "hooks" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    post = json.loads((out / "hooks.json").read_text(encoding="utf-8"))["post-tool-use"]["PostToolUse"]
    assert post[0]["matcher"] == "call_mcp_tool|invoke_subagent|send_message|ask_question|run_workflow"
    assert post[0]["hooks"][0]["command"].endswith(" hooks.a --server example-retrieval-repo")
    assert "--server" not in post[1]["hooks"][0]["command"]


def _mcp_event(server, event=None) -> dict:
    ev = {"conversationId": "c", "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": server, "ToolName": "t", "Arguments": {"q": 1}}}}
    return {**ev, **(event or {})}


def test_shim_server_filter_skips_the_door_for_another_server_and_names_the_claude_tool_for_its_own(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    argv = ("--server", "project-rag", "hooks.a")
    rc, out, _, door_in = _agy_shim_run(plugin, tmp_path, monkeypatch, capfd, "sys.stdout.write('{}')\n", argv=argv, event=_mcp_event("other"))
    assert rc == 0 and json.loads(out) == {"decision": "allow"} and door_in is None
    (tmp_path / "b").mkdir()
    (tmp_path / "c").mkdir()
    rc, out, _, door_in = _agy_shim_run(plugin, tmp_path / "b", monkeypatch, capfd, "sys.stdout.write('{}')\n", argv=argv,
                                        event=_mcp_event("other", {"hookEventName": "PostToolUse"}))
    assert rc == 0 and out == "{}" and door_in is None
    rc, out, _, door_in = _agy_shim_run(plugin, tmp_path / "c", monkeypatch, capfd, "sys.stdout.write('{}')\n", argv=argv, event=_mcp_event("project-rag"))
    assert rc == 0 and door_in["tool_name"] == "mcp__project-rag__t" and door_in["tool_input"] == {"q": 1}


def test_shim_translates_manage_task_to_a_bash_command(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    ev = {"conversationId": "c", "toolCall": {"name": "manage_task", "args": {"CommandLine": "git status"}}}
    rc, _, _, door_in = _agy_shim_run(plugin, tmp_path, monkeypatch, capfd, "sys.stdout.write('{}')\n", event=ev)
    assert rc == 0 and door_in["tool_name"] == "Bash" and door_in["tool_input"] == {"command": "git status"}


def test_non_tool_events_are_flat_command_handlers_and_tool_events_stay_grouped(plugin, tmp_path: Path) -> None:
    hooks = json.loads((plugin / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    hooks["hooks"]["SessionStart"] = [{"matcher": "startup", "hooks": [
        {"type": "command", "command": "s1"}, {"type": "command", "command": "s2"}]}]
    hooks["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "stop"}]}]
    (plugin / "hooks" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    named = json.loads((out / "hooks.json").read_text(encoding="utf-8"))
    data = {event: entries for body in named.values() for event, entries in body.items()}
    assert data["SessionStart"] == [{"type": "command", "command": "s1"}, {"type": "command", "command": "s2"}]
    assert data["Stop"] == [{"type": "command", "command": "stop"}]
    assert all("hooks" in g for g in data["PreToolUse"])
    for event, entries in data.items():
        for e in entries:
            for h in e["hooks"] if event in ("PreToolUse", "PostToolUse") else [e]:
                assert h.get("command"), (event, h)
    assert any(u["kind"] == "matcher" and "SessionStart" in u["reason"] for u in report["unmapped"])


def test_manifest_written_at_root_from_source_manifest(plugin, tmp_path: Path) -> None:
    (plugin / ".claude-plugin").mkdir()
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps(
        {"name": "coord", "version": "4.6.17", "description": "D", "logo": "assets/logo.png", "author": "x"}), encoding="utf-8")
    (plugin / "assets").mkdir()
    (plugin / "assets" / "logo.png").write_bytes(b"\x89PNG\x00")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    assert json.loads((out / "plugin.json").read_text(encoding="utf-8")) == {
        "name": "coord", "version": "4.6.17", "description": "D", "logo": "assets/logo.png"}
    assert (out / "assets" / "logo.png").read_bytes() == b"\x89PNG\x00"
    assert ("surface", ".claude-plugin") not in _unmapped(report)


def test_manifest_without_source_has_no_logo_and_reports(plugin, tmp_path: Path) -> None:
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    manifest = json.loads((out / "plugin.json").read_text(encoding="utf-8"))
    assert manifest == {"name": "plugin"}
    assert ("manifest", ".claude-plugin/plugin.json") in _unmapped(report)


def test_agy_plugin_validate_accepts_generated_tree(plugin, tmp_path: Path) -> None:
    agy = shutil.which("agy")
    if not agy:
        pytest.skip("agy not on PATH (validate proves the tree loads, not that a hook fires: "
                    "${PLUGIN_ROOT} expansion and a guard running need a live agy session, covered by nothing here)")
    (plugin / ".claude-plugin").mkdir()
    (plugin / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "coord", "version": "1.0.0", "description": "D", "logo": "assets/logo.png"}),
        encoding="utf-8")
    (plugin / "assets").mkdir()
    (plugin / "assets" / "logo.png").write_bytes(b"\x89PNG\x00")
    hooks = json.loads((plugin / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    hooks["hooks"]["SessionStart"] = [{"hooks": [{"type": "command", "command": "s"}]}]
    hooks["hooks"]["PreToolUse"] = [
        {"matcher": "Read|Grep|Glob", "hooks": [{"type": "command", "command": _door_cmd("a")}]},
        {"matcher": "Write|Edit|MultiEdit|NotebookEdit", "hooks": [{"type": "command", "command": _door_cmd("b")}]}]
    (plugin / "hooks" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    proc = subprocess.run([agy, "plugin", "validate", str(out), "--strict", "--json"],
                          capture_output=True, text=True, timeout=60,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert re.search(r'"hooks"\s*:\s*2\b', proc.stdout), proc.stdout
    assert not re.search(r'"warnings"\s*:\s*(\[\s*[^\]\s]|[1-9])', proc.stdout), proc.stdout
    assert not re.search(r"never match", proc.stdout), proc.stdout
    assert (out / "rules" / "coordinator-doctrine.md").is_file()
    assert re.search(r'"rules"\s*:\s*1\b', proc.stdout) and "no valid trigger" not in proc.stdout, proc.stdout
    assert re.search(r'"findings"\s*:\s*\[\s*\]', proc.stdout), proc.stdout


def test_commands_become_skills_and_skill_folder_matches_frontmatter_name(plugin, tmp_path: Path) -> None:
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    t = _tree(out)
    assert not (out / "commands").exists()
    assert t["skills/foo/SKILL.md"].startswith(b"---\nname: foo\ndescription: Foo\n---\n")
    assert t["skills/sub-bar/SKILL.md"].startswith(b'---\nname: sub-bar\ndescription: "no frontmatter, no trailing newline"\n---\n')
    assert "skills/real-name/SKILL.md" in t and t["skills/real-name/ref.txt"] == b"ref\n"
    assert "skills/real-dir/SKILL.md" not in t
    assert ("skill", "skills/flat.md") in _unmapped(report)


@pytest.mark.parametrize("host", ["agy", "vibe"])
def test_command_skill_is_not_replaced_by_a_same_named_source_skill_stub(plugin, tmp_path: Path, host) -> None:
    commands = ("distill", "update-docs", "workday-complete", "workweek-complete")
    _include_core(plugin, *commands)
    for name in commands:
        (plugin / "commands" / f"{name}.md").write_text(
            f"---\ndescription: D\n---\nFirst step for {name}.\nLast step for {name}.\n", encoding="utf-8"
        )
        folder = plugin / "skills" / name
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: D\n---\nOpen commands/{name}.md\n", encoding="utf-8"
        )
    out = tmp_path / "out"
    report = gen.generate(plugin, out, host)
    for name in commands:
        projected = f"skills/{name}/SKILL.md"
        text = (out / projected).read_text(encoding="utf-8")
        source = (plugin / "commands" / f"{name}.md").read_text(encoding="utf-8")
        assert text.split("\n---\n", 1)[1] == source.split("\n---\n", 1)[1]
        assert ("skill", projected) in _unmapped(report)
    assert (out / "skills" / "real-name" / "SKILL.md").is_file()


def test_rules_written_at_table_path_and_unknown_surface_reported(plugin, tmp_path: Path) -> None:
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    rules = gen.load_table()["agy"]["rules_path"]
    text = (out / rules).read_text(encoding="utf-8")
    assert text.startswith("---\ntrigger: always_on\n---\n")
    assert "# doctrine" not in text and "- rule" not in text
    assert gen.TOOL_SURFACE_SKILL in text and "read_file" not in text and len(text) < 300
    skill = (out / "skills" / gen.TOOL_SURFACE_SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert skill.startswith(f"---\nname: {gen.TOOL_SURFACE_SKILL}\n")
    assert "## Agy Tool & Surface Mapping" in skill
    assert "`Read` -> `read_file`" in skill
    assert "`SendMessage` -> `send_message`" in skill and "`unimatrix-send.py`" in skill
    assert "`WebSearch` / `WebFetch` -> `search_web`" in skill and "`call_mcp_tool`" in skill
    assert "find_by_name" not in skill and "grep_search" not in skill
    assert len(skill.encode("utf-8")) <= gen.load_table()["agy"]["max_text_bytes"]
    assert ("surface", "extras") in _unmapped(report)
    assert json.loads((out / "UNMAPPED.json").read_text(encoding="utf-8"))["unmapped"] == report["unmapped"]


@pytest.mark.parametrize("host", ["codex", "grok"])
def test_empty_host_rules_item_names_agents_md_when_it_is_the_source(plugin, tmp_path: Path, host) -> None:
    doctrine = plugin.parent / "global-doctrine"
    (doctrine / "CLAUDE.md").unlink()
    (doctrine / "AGENTS.md").write_bytes(b"# doctrine\r\n")
    report = gen.generate(plugin, tmp_path / "out", host)
    assert {u["source"] for u in report["unmapped"] if u["kind"] == "rules"} == {"global-doctrine/AGENTS.md"}


def test_oversize_skill_is_reported_and_not_written(plugin, tmp_path: Path) -> None:
    (plugin / "skills" / "big").mkdir()
    (plugin / "skills" / "big" / "SKILL.md").write_bytes(b"---\nname: big\n---\n" + b"x" * 24001)
    report = gen.generate(plugin, tmp_path / "out", "vibe")
    assert not (tmp_path / "out" / "skills" / "big").exists()
    assert ("oversize", "skills/big/SKILL.md") in _unmapped(report)


def test_agy_oversize_core_skill_refuses_before_replacing_inventory(plugin, tmp_path: Path) -> None:
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    before = _tree(out)
    big = plugin / "skills" / "big"
    big.mkdir()
    cap = gen.load_table()["agy"]["max_text_bytes"]
    (big / "SKILL.md").write_bytes(b"---\nname: big\n---\n" + b"x" * (cap + 1))
    gen.generate(plugin, out, "agy")
    assert _tree(out) == before
    _include_core(plugin, "big")
    with pytest.raises(ValueError, match="core skills unresolved.*big"):
        gen.validate_agy_core(plugin)
    with pytest.raises(ValueError, match="core skills unresolved.*big"):
        gen.generate(plugin, out, "agy")
    assert _tree(out) == before


@pytest.mark.parametrize("host", ["codex", "grok"])
def test_empty_host_maps_report_every_item_unmappable(plugin, tmp_path: Path, host) -> None:
    out = tmp_path / "out"
    report = gen.generate(plugin, out, host)
    assert report["written"] == ["UNMAPPED.json"]
    kinds = {u["kind"] for u in report["unmapped"]}
    assert {"agent", "command", "skill", "hooks", "rules"} <= kinds
    assert {u["source"] for u in report["unmapped"] if u["kind"] == "agent"} == {
        f"agents/{n}.md" for n in ("a-opus", "a-sonnet", "a-haiku", "a-odd")}


def test_unknown_host_raises(plugin, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        gen.generate(plugin, tmp_path / "out", "nope")


def test_every_text_file_is_lf_and_order_is_sorted(plugin, tmp_path: Path) -> None:
    (plugin / "hooks" / "scripts" / "blob.bin").write_bytes(b"\x00\r\n\xff")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    on_disk = _tree(out)
    assert (out / "hooks" / "scripts" / "blob.bin").read_bytes() == b"\x00\r\n\xff"
    for rel, data in on_disk.items():
        if b"\x00" in data:
            continue
        assert b"\r" not in data, rel
        assert data.endswith(b"\n"), rel
    assert report["written"] == sorted(report["written"])
    assert report["written"] == sorted(on_disk)
    assert report["unmapped"] == sorted(report["unmapped"], key=lambda u: (u["kind"], u["source"], u["reason"]))
    raw = (out / "UNMAPPED.json").read_text(encoding="utf-8")
    assert raw == json.dumps(json.loads(raw), indent=2, sort_keys=True) + "\n"


def test_snippets_dir_ships_so_plugin_root_snippet_citations_resolve(plugin, tmp_path: Path) -> None:
    (plugin / "snippets").mkdir()
    (plugin / "snippets" / "resolve-coordinator-bin.md").write_bytes(b"# resolve\r\n")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    assert (out / "snippets" / "resolve-coordinator-bin.md").read_bytes() == b"# resolve\n"
    assert "snippets/resolve-coordinator-bin.md" in report["written"]
    assert ("surface", "snippets") not in _unmapped(report)
    assert ("surface", "extras") in _unmapped(report)


def test_symlinks_in_source_are_not_followed_or_created(plugin, tmp_path: Path) -> None:
    try:
        (plugin / "agents" / "link.md").symlink_to(plugin / "agents" / "a-opus.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    assert not any(p.is_symlink() for p in out.rglob("*"))
    assert "agents/link.md" not in _tree(out)


def test_out_dir_policy_clears_prior_run_and_refuses_foreign_dirs(plugin, tmp_path: Path) -> None:
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    (out / "stale.txt").write_text("old", encoding="utf-8")
    gen.generate(plugin, out, "agy")
    assert not (out / "stale.txt").exists()
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("mine", encoding="utf-8")
    with pytest.raises(ValueError):
        gen.generate(plugin, foreign, "agy")
    assert (foreign / "keep.txt").read_text(encoding="utf-8") == "mine"
    with pytest.raises(ValueError):
        gen.generate(plugin, plugin / "inside", "agy")


def test_generator_imports_only_stdlib_and_no_subprocess() -> None:
    tree = ast.parse((_BIN / "unimatrix-plugin-gen.py").read_text(encoding="utf-8"))
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            mods.add((node.module or "").split(".")[0])
    assert mods <= set(sys.stdlib_module_names)
    assert "subprocess" not in mods


def test_twice_byte_identical(plugin, tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        buf = io.StringIO()
        rc = ui.main(["--hosts", "agy", "--out", str(d), "--plugin-root", str(plugin)], out=buf)
        assert rc == 0, buf.getvalue()
        assert "agy plugin tree written" in buf.getvalue() and "unmapped" in buf.getvalue()
    # hooks.json bakes its own dest dir; normalise it so the two trees compare on content.
    ta = {k: v.replace(a.resolve().as_posix().encode(), b"<DEST>") for k, v in _tree(a).items()}
    tb = {k: v.replace(b.resolve().as_posix().encode(), b"<DEST>") for k, v in _tree(b).items()}
    assert list(ta) == list(tb) and list(ta) == sorted(ta)
    assert ta == tb
    assert "hooks.json" in ta and "UNMAPPED.json" in ta
    assert any(k.startswith("skills/") and k.endswith("/SKILL.md") for k in ta)


def test_out_without_install_seeds_nothing_and_generator_failure_is_partial(plugin, tmp_path: Path) -> None:
    hooks = tmp_path / "agy-hooks.json"
    buf = io.StringIO()
    assert ui.main(["--hosts", "agy", "--out", str(tmp_path / "t"), "--plugin-root", str(plugin)],
                   out=buf, hooks_path=hooks) == 0
    assert not hooks.exists()
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("mine", encoding="utf-8")
    buf = io.StringIO()
    rc = ui.main(["--hosts", "agy", "--out", str(foreign), "--plugin-root", str(plugin)], out=buf)
    assert rc == 7 and "WARN: agy plugin tree not written" in buf.getvalue()
    assert "not installed: agy plugin tree" in buf.getvalue()
    assert (foreign / "keep.txt").exists()


def _door_hooks(plugin, commands) -> None:
    groups = [{"matcher": "Bash", "hooks": [{"type": "command", "shell": "bash", "timeout": 5, "command": c}]}
              for c in commands]
    (plugin / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": groups}}), encoding="utf-8")


def _load_shim(tree):
    ns = {"__name__": "agy_hook_run_shim"}
    exec(compile((tree / "hooks" / "agy-hook-run.py").read_text(encoding="utf-8"), "agy-hook-run.py", "exec"), ns)
    return ns["main"], ns


def test_agy_door_hook_commands_are_shell_neutral_and_keep_semantics(plugin, tmp_path: Path) -> None:
    cmds = [
        f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} hooks.preuse_bash_dispatch",
        f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} --advisory hooks.x_check 2>/dev/null{_PASS2}",
        f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} hooks.guard_turn_intent 2>/dev/null{_PASS2}",
    ]
    _door_hooks(plugin, cmds)
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    data = json.loads((out / "hooks.json").read_text(encoding="utf-8"))
    got = [h["command"] for g in data["pre-tool-use"]["PreToolUse"] for h in g["hooks"]]
    path = (out.resolve() / "hooks" / "agy-hook-run.py").as_posix()
    shim = f'{gen._agy_python()} ' + (f'"{path}"' if " " in path else path)
    guard = (out.resolve().parent / "unimatrix-host-guard.py").as_posix()
    guard = f'"{guard}"' if " " in guard else guard
    assert got == [
        f"{shim} --host-guard {guard} --host agy hooks.preuse_bash_dispatch",
        f"{shim} --quiet --pass-2 --advisory hooks.x_check",
        f"{shim} --quiet --pass-2 hooks.guard_turn_intent",
    ]
    for c in got:
        assert not re.search(r"^\s*\w+=|rc=\$\?|/dev/null|\$\{\w+:-|;|&&", c.replace("${PLUGIN_ROOT}", ""))
    assert all("shell" not in h for g in data["pre-tool-use"]["PreToolUse"] for h in g["hooks"])
    assert "${PLUGIN_ROOT}" not in (out / "hooks.json").read_text(encoding="utf-8")
    assert (out / "hooks" / "agy-hook-run.py").is_file()
    assert "hook-command" not in {u["kind"] for u in report["unmapped"]}


@pytest.mark.parametrize("exe", ["python", "python3"])
def test_no_pretooluse_command_bypasses_the_agy_adapter(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exe) -> None:
    monkeypatch.setattr(gen, "_agy_python", lambda: exe)
    foreign = {"type": "command", "command": "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/guard-recursive-grep-repo-root.py"}
    folded = {"type": "command", "command": "python3", "args": ["${CLAUDE_PLUGIN_ROOT}/hooks/scripts/preuse-write-dispatch.py"]}
    door = {"type": "command", "command": _door_cmd("preuse_write_dispatch")}
    groups = [{"matcher": "Bash", "hooks": [door, foreign]},
              {"matcher": "Write|Edit", "hooks": [folded]},
              {"matcher": "Write", "hooks": [door]}]
    (plugin / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": groups, "SessionStart": [{"hooks": [foreign]}]}}), encoding="utf-8")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    data = json.loads((out / "hooks.json").read_text(encoding="utf-8"))
    pre = data["pre-tool-use"]["PreToolUse"]
    assert [g["matcher"] for g in pre] == ["run_command|manage_task", "write_file"]
    handlers = [h["command"] for g in pre for h in g["hooks"]]
    assert len(handlers) == 2 and all(c.startswith(f"{exe} ") and "agy-hook-run.py" in c for c in handlers)
    assert not any("guard-recursive-grep" in c or "preuse-write-dispatch.py" in c for c in handlers)
    assert len([u for u in report["unmapped"] if u["kind"] == "hook-command"]) == 2
    assert any("args handler" in u["reason"] and "dropped" in u["reason"] for u in report["unmapped"])
    assert data["session-start"]["SessionStart"][0]["command"].endswith("guard-recursive-grep-repo-root.py")


def test_pretooluse_with_no_adapted_command_is_not_emitted(plugin, tmp_path: Path) -> None:
    _door_hooks(plugin, ["python3 ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/run.py"])
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    assert "pre-tool-use" not in json.loads((out / "hooks.json").read_text(encoding="utf-8"))
    assert not (out / "hooks" / "agy-hook-run.py").exists()


def test_unrecognised_bash_only_hook_command_is_reported_not_silently_shipped(plugin, tmp_path: Path) -> None:
    _door_hooks(plugin, ["FOO=1 some-tool 2>/dev/null"])
    report = gen.generate(plugin, tmp_path / "out", "agy")
    assert "hook-command" in {u["kind"] for u in report["unmapped"]}
    assert not (tmp_path / "out" / "hooks" / "agy-hook-run.py").exists()


def test_shim_sets_stdin_mode_resolves_settings_home_and_maps_exit(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _door_hooks(plugin, [f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} hooks.a"])
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    main, ns = _load_shim(out)
    calls = []

    class _R:
        def __init__(self, rc) -> None:
            self.returncode = rc

    rcs = iter([2, 2, 0, 5])

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        return _R(next(rcs))

    monkeypatch.setattr(ns["subprocess"], "run", fake_run)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"PAYLOAD")))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("COORDINATOR_DOOR_STDIN_MODE", raising=False)
    assert main(["--pass-2", "--advisory", "hooks.a"]) == 0
    assert main(["hooks.a"]) == 2
    assert main(["--quiet", "hooks.a"]) == 0
    assert main(["hooks.a"]) == 5
    cmd, kw = calls[0]
    assert Path(cmd[0]).parent == tmp_path / "home" / "bin" and Path(cmd[0]).stem == "hook-run"
    assert cmd[1:] == ["--advisory", "hooks.a"]
    assert kw["env"]["COORDINATOR_DOOR_STDIN_MODE"] == "hook"
    assert kw["stderr"] is None and calls[2][1]["stderr"] == ns["subprocess"].DEVNULL
    assert kw["input"] == b"PAYLOAD" and "stdin" not in kw
    assert kw["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
    assert kw["creationflags"] & 0x00000008 == 0  # never DETACHED_PROCESS
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME")
    monkeypatch.setattr(ns["Path"], "home", classmethod(lambda c: tmp_path / "h"))
    rcs = iter([0])
    main(["hooks.a"])
    assert Path(calls[-1][0][0]).parent == tmp_path / "h" / ".agent-coordinator-settings" / "bin"


def test_shim_hands_its_stdin_to_a_real_door_child_on_every_os(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    _door_hooks(plugin, [f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} hooks.a"])
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    main, ns = _load_shim(out)
    stub = tmp_path / "door_stub.py"
    stub.write_text("import os, sys\nsys.stdout.write(os.environ['COORDINATOR_DOOR_STDIN_MODE'] + ':' + sys.stdin.read())\n"
                    "sys.stderr.write('door stderr')\nsys.exit(1)\n", encoding="utf-8")
    real_run = subprocess.run

    def run_stub(cmd, **kw):
        return real_run([sys.executable, str(stub), *cmd[1:]], timeout=30, **kw)

    monkeypatch.setattr(ns["subprocess"], "run", run_stub)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"EVT")))
    assert main(["hooks.a"]) == 1
    cap = capfd.readouterr()
    assert cap.out == "hook:EVT" and cap.err == "door stderr"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"EVT")))
    assert main(["--quiet", "hooks.a"]) == 1
    cap = capfd.readouterr()
    assert cap.out == "hook:EVT" and cap.err == ""


def test_shim_passes_a_full_agy_pretooluse_payload_whole_on_every_os(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    # A real agy PreToolUse event is large and nested; a payload past the 64KiB pipe buffer is where an
    # inherited or half-forwarded stdin deadlocks, so this one is ~256KiB and must arrive byte-identical.
    _door_hooks(plugin, [f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} hooks.a"])
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    main, ns = _load_shim(out)
    stub = tmp_path / "door_echo.py"
    stub.write_text("import sys\nsys.stdout.write(sys.stdin.read())\n", encoding="utf-8")
    real_run = subprocess.run
    monkeypatch.setattr(ns["subprocess"], "run",
                        lambda cmd, **kw: real_run([sys.executable, str(stub), *cmd[1:]], timeout=30, **kw))
    payload = json.dumps({
        "hook_event_name": "PreToolUse", "conversationId": "0cf351a3-6538-4a9b-814c-52b1b75a596c",
        "cwd": "work/repo", "tool_name": "run_command",
        "tool_input": {"CommandLine": "coordinator-invoke --help", "Cwd": "work/repo", "Blocking": True},
        "transcript": [{"role": "user", "content": [{"type": "text", "text": "x" * 512, "meta": {"n": i}}]}
                       for i in range(500)],
    })
    assert len(payload) > 4 * 65536
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload.encode("utf-8")), encoding="utf-8"))
    assert main(["hooks.a"]) == 0
    assert json.loads(capfd.readouterr().out) == json.loads(payload)


_REAL_RUN = subprocess.run
AGY_EVENT = {
    "cwd": "work\\repo", "workspacePaths": ["work\\repo"], "hookEventName": "PreToolUse",
    "conversationId": "bdf34fcf-e5e4-4186-a45f-3eaac72afe97",
    "toolCall": {"name": "run_command", "args": {"CommandLine": "coordinator-invoke engine_ask.submit --repo X",
                                                 "Cwd": "work\\repo", "Blocking": True}},
}


def _agy_shim_run(plugin, tmp_path, monkeypatch, capfd, door_py, argv=("hooks.a",), event=AGY_EVENT):
    """Drive the generated shim with `event` against a stub door script; returns (rc, stdout, stderr, door stdin)."""
    _door_hooks(plugin, [f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} hooks.a"])
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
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


def test_shim_translates_real_agy_coordinator_invoke_payload_and_prints_explicit_allow(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    rc, out, err, door_in = _agy_shim_run(plugin, tmp_path, monkeypatch, capfd, "sys.stdout.write('{}')\n")
    assert rc == 0 and json.loads(out) == {"decision": "allow"} and err == ""
    assert door_in == {
        "hook_event_name": "PreToolUse", "session_id": AGY_EVENT["conversationId"], "cwd": "work\\repo",
        "tool_name": "Bash", "tool_input": {"command": "coordinator-invoke engine_ask.submit --repo X"},
    }


def test_shim_agy_cwd_falls_back_to_top_level_cwd_and_other_tools_keep_their_args(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    ev = {"cwd": "/w", "toolCall": {"name": "view_file", "args": {"AbsolutePath": "/w/a"}}}
    rc, out, _, door_in = _agy_shim_run(plugin, tmp_path, monkeypatch, capfd, "", event=ev)
    assert rc == 0 and json.loads(out) == {"decision": "allow"}
    assert door_in["cwd"] == "/w" and door_in["tool_name"] == "view_file" and door_in["tool_input"] == {"AbsolutePath": "/w/a"}
    assert door_in["hook_event_name"] == "PreToolUse"


@pytest.mark.parametrize("door_py,reason", [
    ("sys.stdout.write(json.dumps({'hookSpecificOutput': {'permissionDecision': 'deny', 'permissionDecisionReason': 'no rm'}}))", "no rm"),
    ("sys.stdout.write(json.dumps({'decision': 'block', 'reason': 'flat no'}))", "flat no"),
    ("sys.stdout.write(json.dumps({'decision': 'deny'}))", "denied by coordinator guard"),
    ("sys.stderr.write('stderr why'); sys.exit(2)", "stderr why"),
    ("sys.exit(2)", "denied by coordinator guard"),
])
def test_shim_agy_deny_always_carries_a_non_empty_reason(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], door_py, reason) -> None:
    rc, out, _, _ = _agy_shim_run(plugin, tmp_path, monkeypatch, capfd, "import json\n" + door_py + "\n")
    assert rc == 0 and json.loads(out) == {"decision": "deny", "reason": reason}


def test_shim_agy_ask_passes_through_and_door_failure_keeps_its_exit(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    rc, out, _, _ = _agy_shim_run(plugin, tmp_path, monkeypatch, capfd,
                                  "sys.stdout.write('{\"decision\": \"ask\", \"reason\": \"sure?\"}')\n")
    assert rc == 0 and json.loads(out) == {"decision": "ask", "reason": "sure?"}
    rc, out, err, _ = _agy_shim_run(plugin, tmp_path, monkeypatch, capfd, "sys.stderr.write('boom'); sys.exit(1)\n")
    assert rc == 1 and out == "" and err == "boom"


def test_shim_agy_pass_2_allows_a_door_exit_2_and_quiet_drops_stderr(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    rc, out, err, _ = _agy_shim_run(plugin, tmp_path, monkeypatch, capfd, "sys.stderr.write('x'); sys.exit(2)\n",
                                    argv=("--quiet", "--pass-2", "hooks.a"))
    assert rc == 0 and json.loads(out) == {"decision": "allow"} and err == ""


@pytest.mark.parametrize("event", [
    {"hookEventName": "PostToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}},
    {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}, "toolResult": {"exitCode": 0}},
])
def test_shim_posttooluse_reply_carries_no_decision_key(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], event) -> None:
    rc, out, _, door_in = _agy_shim_run(plugin, tmp_path, monkeypatch, capfd, "sys.stdout.write('{}')\n", event=event)
    assert rc == 0 and "decision" not in json.loads(out)
    assert door_in["hook_event_name"] == "PostToolUse"
    rc, out, _, _ = _agy_shim_run(plugin, tmp_path, monkeypatch, capfd, "sys.stderr.write('x'); sys.exit(2)\n", event=event)
    assert rc == 0 and json.loads(out) == {}


def test_shim_pretooluse_reply_still_carries_a_decision(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    rc, out, _, door_in = _agy_shim_run(plugin, tmp_path, monkeypatch, capfd, "sys.stdout.write('{}')\n")
    assert json.loads(out) == {"decision": "allow"} and door_in["hook_event_name"] == "PreToolUse"


def test_shim_keeps_a_claude_shaped_payload_and_its_empty_verdict_unchanged(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    ev = {"tool_name": "Bash", "tool_input": {"command": "coordinator-invoke x"}, "cwd": "work\\repo"}
    rc, out, _, door_in = _agy_shim_run(plugin, tmp_path, monkeypatch, capfd, "sys.stdout.write('{}')\n", event=ev)
    assert rc == 0 and out == "{}" and door_in == ev


def test_default_agy_pretooluse_routes_through_host_guard_and_keeps_bash_dispatch(plugin, tmp_path: Path) -> None:
    _door_hooks(plugin, [f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} hooks.preuse_bash_dispatch",
                         f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} hooks.guard_turn_intent 2>/dev/null{_PASS2}"])
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    first, other = [h["command"] for g in json.loads((out / "hooks.json").read_text(encoding="utf-8"))
                    ["pre-tool-use"]["PreToolUse"] for h in g["hooks"]]
    assert "unimatrix-host-guard.py" in first and "--host agy" in first
    assert first.endswith(" hooks.preuse_bash_dispatch")
    assert "host-guard" not in other


def _guard_stub(tmp_path, answer):
    stub = tmp_path / "unimatrix-host-guard.py"
    stub.write_text("import sys\nsys.stdin.read()\nsys.stdout.write(%r)\n" % json.dumps(answer), encoding="utf-8")
    return stub


def _guarded(plugin, tmp_path, monkeypatch, capfd, answer, engine: bool = True):
    """Run the generated shim in --host-guard mode against a stub guard; door stub answers an explicit allow."""
    root = tmp_path / "engine"
    (root / "coordinator_core").mkdir(parents=True, exist_ok=True)
    if engine:
        monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(root))
    else:
        monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
        monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "no-registry"))
    stub = _guard_stub(tmp_path, answer)
    return _agy_shim_run(plugin, tmp_path, monkeypatch, capfd, "sys.stdout.write('{}')\n",
                         argv=("--host-guard", str(stub), "--host", "agy", "hooks.a"))


def test_host_guard_deny_and_reasoned_ask_are_the_answer_and_skip_the_door(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    for answer in ({"decision": "deny", "reason": "no"}, {"decision": "ask", "reason": "nag"}):
        rc, out, _, door_in = _guarded(plugin, tmp_path, monkeypatch, capfd, answer)
        assert rc == 0 and json.loads(out) == answer and door_in is None


@pytest.mark.parametrize("answer", [{"decision": "ask"}, {"decision": "allow"}])
def test_host_guard_neutral_answer_falls_through_to_the_door(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], answer) -> None:
    rc, out, _, door_in = _guarded(plugin, tmp_path, monkeypatch, capfd, answer)
    assert rc == 0 and json.loads(out) == {"decision": "allow"} and door_in["tool_name"] == "Bash"


def test_host_guard_without_an_engine_root_falls_through_to_the_door(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    rc, out, _, door_in = _guarded(plugin, tmp_path, monkeypatch, capfd, {"decision": "deny", "reason": "no"}, engine=False)
    assert rc == 0 and json.loads(out) == {"decision": "allow"} and door_in["tool_name"] == "Bash"


@pytest.mark.parametrize("os_name,exe", [("nt", "python"), ("posix", "python3")])
def test_agy_launcher_interpreter_is_the_one_the_os_resolves(monkeypatch: pytest.MonkeyPatch, os_name, exe, tmp_path: Path) -> None:
    monkeypatch.setattr(gen.os, "name", os_name)
    cmd = gen._agy_hook_command(f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} hooks.a", tmp_path)
    assert cmd.startswith(exe + " ")
    door = {"command": "python3", "args": ["-c", "l", "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/door_launch.py", "hooks.a",
                                           "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/_hook_boot.py"]}
    script = {"command": "python3", "args": ["-c", "l", "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/g.py",
                                             "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/_hook_boot.py"]}
    assert gen._agy_door_launch_command(door, tmp_path, "Stop").startswith(exe + " ")
    assert gen._agy_script_command(script, tmp_path, "Stop").startswith(exe + " ")


@pytest.mark.parametrize("builder", ["_agy_hook_command", "_vibe_hook_command"])
def test_no_emitted_guard_command_holds_the_engine_root(builder: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = tmp_path / "engine"
    (engine / "coordinator_core").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(engine))
    cmd = getattr(gen, builder)(f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} hooks.preuse_bash_dispatch", tmp_path / "plugin")
    assert "--host-guard" in cmd and "--engine-root" not in cmd and str(engine) not in cmd


_LOADER = "import runpy, sys; sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')"
_JSON_PAYLOAD = '{"a": true, "b": false, "c": null}'


def test_a_command_with_args_that_is_not_a_bare_interpreter_is_left_alone() -> None:
    assert gen._fold_args("python3 -u", ["x.py"]) is None
    assert gen._fold_args("python3", None) is None
    assert gen._fold_args("python3", []) is None


@pytest.mark.parametrize("argv", [["-c", 'print("a b")', "C:\\dir\\", 'q"x', ""]])
def test_windows_cmdline_quoting_round_trips_through_the_runtime_parser(argv) -> None:
    cmd = gen._win_cmdline(["python", *argv])
    if gen.os.name != "nt":
        pytest.skip("CommandLineToArgvW is Windows-only")
    import ctypes
    n = ctypes.c_int()
    ctypes.windll.shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    ptr = ctypes.windll.shell32.CommandLineToArgvW(cmd, ctypes.byref(n))
    assert [ptr[i] for i in range(n.value)] == ["python", *argv]


_POINTER = re.compile(r"\n\n---\nThis skill continues in `\$\{PLUGIN_ROOT\}/skills/([^/]+)/(part-\d+\.md)`\. Read it before acting past this point\.\n$")


def _big_command(name: str, sections: int = 40) -> bytes:
    body = "".join(f"## Step {i}\n" + "".join(f"line {i}.{j} " + "é" * 24 + "\n" for j in range(40)) for i in range(sections))
    return f"---\ndescription: {name}\n---\n{body}".encode("utf-8")


def _skill_chain(out: Path, name: str) -> list:
    files, current = [], out / "skills" / name / "SKILL.md"
    while True:
        text = current.read_text(encoding="utf-8")
        files.append(text)
        match = _POINTER.search(text)
        if not match:
            return files
        assert match.group(1) == name
        current = out / "skills" / name / match.group(2)
        assert current.is_file()


def test_oversize_command_is_split_into_a_linked_chain_that_loses_nothing(plugin, tmp_path: Path) -> None:
    _include_core(plugin, "mise-en-place")
    source = _big_command("mise-en-place")
    (plugin / "commands" / "mise-en-place.md").write_bytes(source)
    cap = gen.load_table()["agy"]["max_text_bytes"]
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    assert not {u for u in _unmapped(report) if u[0] == "oversize"}
    chain = _skill_chain(out, "mise-en-place")
    assert len(chain) > 1 and all(len(t.encode("utf-8")) <= cap for t in chain)
    assert chain[0].startswith("---\nname: mise-en-place\ndescription: mise-en-place\n---\n")
    assert "".join(_POINTER.sub("", t) for t in chain).encode("utf-8") == source.replace(b"---\n", b"---\nname: mise-en-place\n", 1)
    assert sorted(p.name for p in (out / "skills" / "mise-en-place").iterdir()) == ["SKILL.md"] + [f"part-{i}.md" for i in range(2, len(chain) + 1)]


def test_oversize_command_regeneration_is_byte_identical(plugin, tmp_path: Path) -> None:
    _include_core(plugin, "install")
    (plugin / "commands" / "install.md").write_bytes(_big_command("install", 25))
    out = tmp_path / "a"
    gen.generate(plugin, out, "agy")
    first = {p.relative_to(out).as_posix(): p.read_bytes() for p in out.rglob("*") if p.is_file()}
    gen.generate(plugin, out, "agy")
    assert {p.relative_to(out).as_posix(): p.read_bytes() for p in out.rglob("*") if p.is_file()} == first
    assert any(name.startswith("skills/install/part-") for name in first)


def test_a_piece_never_exceeds_the_budget_after_a_heading_cut() -> None:
    text = "".join(["a" * 9 + "\n"] * 3 + ["# H\n", "d" * 39 + "\n", "e" * 69 + "\n", "f" * 5 + "\n"])
    pieces = gen._split_text(text, 100)
    assert "".join(pieces) == text
    assert all(len(p.encode("utf-8")) <= 100 for p in pieces)
    assert len(pieces) > 1


def test_a_hash_line_inside_a_code_fence_is_not_a_heading_cut() -> None:
    body = ["a" * 29 + "\n", "b" * 29 + "\n"]
    tail = ["# c\n", "d" * 39 + "\n"]
    fenced = "".join(body + ["```\n"] + tail)
    plain = "".join(body + ["\n"] + tail)
    assert not any(p.startswith("# c") for p in gen._split_text(fenced, 100))
    assert any(p.startswith("# c") for p in gen._split_text(plain, 100))
    assert "".join(gen._split_text(fenced, 100)) == fenced


def test_a_single_line_longer_than_the_cap_is_still_preserved(plugin, tmp_path: Path) -> None:
    _include_core(plugin, "wide")
    cap = gen.load_table()["agy"]["max_text_bytes"]
    body = "x" * (cap * 2 + 7)
    (plugin / "commands" / "wide.md").write_bytes(f"---\ndescription: w\n---\n{body}\n".encode())
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    chain = _skill_chain(out, "wide")
    assert all(len(t.encode("utf-8")) <= cap for t in chain)
    assert "".join(_POINTER.sub("", t) for t in chain).endswith(body + "\n")


def test_a_split_part_that_collides_with_a_skill_file_is_reported_not_overwritten(plugin, tmp_path: Path) -> None:
    _include_core(plugin, "real-name")
    (plugin / "commands" / "real-name.md").write_bytes(_big_command("real-name", 20))
    (plugin / "skills" / "real-dir" / "part-2.md").write_bytes(b"mine\n")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    assert (out / "skills" / "real-name" / "part-2.md").read_bytes().startswith(b"## Step")
    assert ("skill-file", "skills/real-dir/part-2.md") in _unmapped(report)
    assert ("skill", "skills/real-dir/SKILL.md") in _unmapped(report)


def test_command_and_skill_with_one_name_report_the_collision_and_keep_one_copy(plugin, tmp_path: Path) -> None:
    _include_core(plugin, "real-name")
    (plugin / "commands" / "real-name.md").write_bytes(b"---\ndescription: cmd\n---\ncommand body\n")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    assert ("skill", "skills/real-dir/SKILL.md") in _unmapped(report)
    assert (out / "skills" / "real-name" / "SKILL.md").read_text(encoding="utf-8").endswith("command body\n")


def test_other_hosts_also_split_an_oversize_command(plugin, tmp_path: Path) -> None:
    cap = gen.load_table()["vibe"]["max_text_bytes"]
    (plugin / "commands" / "huge.md").write_bytes(b"---\ndescription: h\n---\n" + b"x" * (cap + 1))
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "vibe")
    assert ("oversize", "commands/huge.md") not in _unmapped(report)
    assert (out / "skills" / "huge" / "SKILL.md").is_file()


def _nt_shim(plugin, tmp_path, monkeypatch, files, run):
    """Generated agy shim with os.name simulated as nt over a settings home holding `files` in bin/."""
    import types
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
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


_SCRIPTS = "${CLAUDE_PLUGIN_ROOT}/hooks/scripts"
_BOOT = f"{_SCRIPTS}/_hook_boot.py"
_EVENTS = ("PreToolUse", "PostToolUse", "SessionStart", "Stop")


def _door_handler(*ops, flags=()) -> dict:
    return {"type": "command", "command": "python3", "timeout": 5,
            "args": ["-c", _LOADER, f"{_SCRIPTS}/door_launch.py", *flags, *ops, _BOOT]}


def _script_handler(name) -> dict:
    return {"type": "command", "command": "python3", "timeout": 5, "args": ["-c", _LOADER, f"{_SCRIPTS}/{name}", _BOOT]}


def _args_hooks(plugin) -> dict:
    hooks = {"hooks": {
        "PreToolUse": [
            {"matcher": "Bash", "hooks": [_door_handler("hooks.preuse_bash_dispatch"), _script_handler("guard-a.py")]},
            {"matcher": "Write|Edit", "hooks": [_door_handler("hooks.preuse_write_dispatch")]}],
        "PostToolUse": [{"matcher": "Bash", "hooks": [_door_handler("hooks.post_check", flags=("--quiet", "--pass-2"))]}],
        "SessionStart": [{"hooks": [_script_handler("assert-em-role.py"), _script_handler("session-ctx.py")]}],
        "Stop": [{"hooks": [_script_handler("stop-guard.py")]}],
    }}
    (plugin / "hooks" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    return hooks


def _event_commands(out) -> dict:
    named = json.loads((out / "hooks.json").read_text(encoding="utf-8"))
    found = {}
    for body in named.values():
        for event, entries in body.items():
            found[event] = [h["command"] for e in entries for h in (e["hooks"] if "hooks" in e else [e])]
    return found


def test_python_args_handlers_of_all_four_events_route_through_the_shim(plugin, tmp_path: Path) -> None:
    _args_hooks(plugin)
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    found = _event_commands(out)
    assert set(found) == set(_EVENTS)
    assert {e: len(c) for e, c in found.items()} == {"PreToolUse": 3, "PostToolUse": 1, "SessionStart": 2, "Stop": 1}
    for event, commands in found.items():
        for c in commands:
            assert "hooks/agy-hook-run.py" in c and f"--event {event}" in c, c
            assert "door_launch" not in c and "_hook_boot" not in c and " -c " not in c and "${" not in c, c
    assert (out / "hooks" / "agy-hook-run.py").is_file()
    assert "--host-guard" in found["PreToolUse"][0] and "--host-guard" not in found["PreToolUse"][1]
    assert found["PreToolUse"][1].endswith(f"--script {out.resolve().as_posix()}/hooks/scripts/guard-a.py")
    assert found["PostToolUse"][0].endswith("--quiet --pass-2 hooks.post_check")
    assert [c.rsplit("/", 1)[-1] for c in found["SessionStart"]] == ["assert-em-role.py", "session-ctx.py"]
    assert not [u for u in report["unmapped"] if u["kind"] == "hook-command"]


def test_an_args_handler_neither_launcher_matches_is_reported_and_never_folded(plugin, tmp_path: Path) -> None:
    odd = {"type": "command", "command": "python3", "args": ["${CLAUDE_PLUGIN_ROOT}/hooks/scripts/odd.py"]}
    hooks = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [_door_handler("hooks.a"), odd]}],
                       "Stop": [{"hooks": [odd]}]}}
    (plugin / "hooks" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    out = tmp_path / "out"
    report = gen.generate(plugin, out, "agy")
    found = _event_commands(out)
    assert len(found["PreToolUse"]) == 1 and "Stop" not in found
    text = (out / "hooks.json").read_text(encoding="utf-8")
    assert "odd.py" not in text and '"args"' not in text
    drops = [u for u in report["unmapped"] if u["kind"] == "hook-command" and "odd.py" in u["reason"]]
    assert sorted(u["reason"].split(":")[0] for u in drops) == ["PreToolUse", "Stop"]


def test_generate_bytes_are_identical_under_nt_and_posix(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import types
    _args_hooks(plugin)
    monkeypatch.setattr(gen, "_agy_python", lambda: "python3")
    trees = []
    for name in ("nt", "posix"):
        monkeypatch.setattr(gen, "os", types.SimpleNamespace(**{**vars(os), "name": name}))
        out = tmp_path / "out"
        gen.generate(plugin, out, "agy")
        trees.append(_tree(out))
    assert trees[0] == trees[1]
    assert "hooks.json" in trees[0] and "hooks/agy-hook-run.py" in trees[0]


def test_hooks_json_holds_no_home_path_literal(plugin, tmp_path: Path) -> None:
    _args_hooks(plugin)
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    text = (out / "hooks.json").read_text(encoding="utf-8")
    body = text.replace(out.resolve().as_posix(), "<OUT>")
    for literal in (Path.home().as_posix(), str(Path.home())):
        assert literal not in body, literal
    assert not re.search(r"(?i)\b[a-z]:[/\\]+users\b|/users/|/home/", body)


_EM = "11111111-1111-4111-8111-111111111111"
_SUB = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def agy_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A settings home vendoring `_unimatrix` and an agy conversation store: _EM is a top-level session, _SUB a child."""
    import sqlite3
    home = tmp_path / "home"
    shutil.copytree(_BIN / "_unimatrix", home / "unimatrix" / "_unimatrix", ignore=shutil.ignore_patterns("__pycache__"))
    convs = tmp_path / "convs"
    convs.mkdir()
    for conv, blob in ((_EM, b"plain"), (_SUB, b"x parent_cascade_id y")):
        con = sqlite3.connect(str(convs / f"{conv}.db"))
        con.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
        con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (blob,))
        con.commit()
        con.close()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(convs))
    for var in ("COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE", "ANTIGRAVITY_CONVERSATION_ID"):
        monkeypatch.delenv(var, raising=False)
    saved_path, saved_mods = list(sys.path), {k: v for k, v in sys.modules.items() if k.split(".")[0] == "_unimatrix"}
    for k in saved_mods:
        del sys.modules[k]
    yield home
    sys.path[:] = saved_path
    for k in [k for k in sys.modules if k.split(".")[0] == "_unimatrix"]:
        del sys.modules[k]
    sys.modules.update(saved_mods)


def _shim_main(plugin, tmp_path):
    _door_hooks(plugin, [f"COORDINATOR_DOOR_STDIN_MODE=hook {_DOOR} hooks.a"])
    gen.generate(plugin, tmp_path / "out", "agy")
    return _load_shim(tmp_path / "out")[0]


def _script(tmp_path, name, body) -> Path:
    path = tmp_path / "scripts" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("import json, os, sys\nraw = sys.stdin.read()\n"
                    f"open({str(tmp_path / (name + '.seen'))!r}, 'w').write(json.dumps({{'stdin': json.loads(raw), 'cwd': os.getcwd()}}))\n"
                    + body, encoding="utf-8")
    return path


def _event_run(main, monkeypatch, capfd, argv, event):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(event).encode("utf-8"))))
    rc = main(argv)
    cap = capfd.readouterr()
    return rc, cap.out, cap.err


def _seen(tmp_path, name):
    seen = tmp_path / (name + ".seen")
    return json.loads(seen.read_text(encoding="utf-8")) if seen.exists() else None


def test_em_only_sessionstart_script_injects_for_an_em_and_is_skipped_for_a_subagent(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], agy_home: Path) -> None:
    main = _shim_main(plugin, tmp_path)
    script = _script(tmp_path, "assert-em-role.py", "sys.stdout.write('You are the EM. Dispatch, do not code.')\n")
    work = tmp_path / "work"
    work.mkdir()
    argv = ["--event", "SessionStart", "--script", str(script)]
    rc, out, _ = _event_run(main, monkeypatch, capfd, argv, {"conversationId": _EM, "workspacePaths": [str(work)]})
    assert rc == 0
    assert json.loads(out) == {"injectSteps": [{"systemMessage": {"systemMessage": "You are the EM. Dispatch, do not code."}}]}
    seen = _seen(tmp_path, "assert-em-role.py")
    assert seen["stdin"]["session_id"] == _EM and seen["stdin"]["hook_event_name"] == "SessionStart"
    assert seen["stdin"]["cwd"] == str(work) and os.path.realpath(seen["cwd"]) == os.path.realpath(work)
    (tmp_path / "assert-em-role.py.seen").unlink()
    rc, out, _ = _event_run(main, monkeypatch, capfd, argv, {"conversationId": _SUB, "workspacePaths": [str(work)]})
    assert rc == 0 and json.loads(out) == {} and "You are the EM" not in out
    assert _seen(tmp_path, "assert-em-role.py") is None


def test_a_non_em_only_sessionstart_script_still_runs_for_a_subagent(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], agy_home: Path) -> None:
    main = _shim_main(plugin, tmp_path)
    script = _script(tmp_path, "session-ctx.py",
                     "sys.stdout.write(json.dumps({'hookSpecificOutput': {'additionalContext': 'ctx'}, 'systemMessage': 'sys'}))\n")
    rc, out, _ = _event_run(main, monkeypatch, capfd, ["--event", "SessionStart", "--script", str(script)],
                            {"conversationId": _SUB, "workspacePaths": [str(tmp_path)]})
    assert rc == 0
    assert json.loads(out) == {"injectSteps": [{"systemMessage": {"systemMessage": "ctx\n\nsys"}}]}
    assert _seen(tmp_path, "session-ctx.py") is not None


def test_em_only_script_is_skipped_loudly_when_the_session_cannot_be_classified(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], agy_home: Path) -> None:
    main = _shim_main(plugin, tmp_path)
    shutil.rmtree(agy_home / "unimatrix" / "_unimatrix")
    monkeypatch.setitem(sys.modules, "_unimatrix", None)
    script = _script(tmp_path, "assert-em-role.py", "sys.stdout.write('You are the EM.')\n")
    rc, out, err = _event_run(main, monkeypatch, capfd, ["--event", "SessionStart", "--script", str(script)],
                              {"conversationId": _EM, "workspacePaths": [str(tmp_path)]})
    assert rc == 0 and json.loads(out) == {} and "assert-em-role.py" in err and "cannot classify" in err
    assert _seen(tmp_path, "assert-em-role.py") is None


def test_sessionstart_script_with_no_output_injects_nothing(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], agy_home: Path) -> None:
    main = _shim_main(plugin, tmp_path)
    script = _script(tmp_path, "session-ctx.py", "")
    rc, out, _ = _event_run(main, monkeypatch, capfd, ["--event", "SessionStart", "--script", str(script)],
                            {"conversationId": _EM, "workspacePaths": [str(tmp_path)]})
    assert rc == 0 and json.loads(out) == {}


_BLOCK = "sys.stdout.write(json.dumps({'decision': 'block', 'reason': 'finish the checklist'}))\n"


def test_stop_block_becomes_continue_and_an_active_continuation_ends_it(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], agy_home: Path) -> None:
    main = _shim_main(plugin, tmp_path)
    script = _script(tmp_path, "stop-guard.py", _BLOCK)
    argv = ["--event", "Stop", "--script", str(script)]
    base = {"conversationId": _EM, "workspacePaths": [str(tmp_path)]}
    rc, out, _ = _event_run(main, monkeypatch, capfd, argv, base)
    assert rc == 0 and json.loads(out) == {"decision": "continue", "reason": "finish the checklist"}
    assert _seen(tmp_path, "stop-guard.py")["stdin"]["hook_event_name"] == "Stop"
    rc, out, _ = _event_run(main, monkeypatch, capfd, argv, {**base, "continuationActive": True})
    assert rc == 0 and json.loads(out) == {}
    assert _seen(tmp_path, "stop-guard.py")["stdin"]["stop_hook_active"] is True
    quiet = _script(tmp_path, "stop-quiet.py", "")
    rc, out, _ = _event_run(main, monkeypatch, capfd, ["--event", "Stop", "--script", str(quiet)], base)
    assert rc == 0 and json.loads(out) == {}


def test_stop_script_exit_2_blocks_with_its_stderr_reason(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], agy_home: Path) -> None:
    main = _shim_main(plugin, tmp_path)
    script = _script(tmp_path, "stop-guard.py", "sys.stderr.write('unpushed work'); sys.exit(2)\n")
    rc, out, _ = _event_run(main, monkeypatch, capfd, ["--event", "Stop", "--script", str(script)],
                            {"conversationId": _EM, "workspacePaths": [str(tmp_path)]})
    assert rc == 0 and json.loads(out) == {"decision": "continue", "reason": "unpushed work"}


def test_posttooluse_script_reply_is_empty_json_with_advisory_on_stderr(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], agy_home: Path) -> None:
    main = _shim_main(plugin, tmp_path)
    script = _script(tmp_path, "post-check.py", "sys.stdout.write(json.dumps({'hookSpecificOutput': {'additionalContext': 'heads up'}}))\n")
    event = {"conversationId": _EM, "workspacePaths": [str(tmp_path)],
             "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}, "toolResult": {"exitCode": 0}}
    rc, out, err = _event_run(main, monkeypatch, capfd, ["--event", "PostToolUse", "--script", str(script)], event)
    assert rc == 0 and json.loads(out) == {} and "heads up" in err
    seen = _seen(tmp_path, "post-check.py")["stdin"]
    assert seen["hook_event_name"] == "PostToolUse" and seen["tool_name"] == "Bash" and seen["tool_response"] == {"exitCode": 0}


def test_event_stdout_is_valid_json_even_when_the_script_fails_with_prose(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], agy_home: Path) -> None:
    main = _shim_main(plugin, tmp_path)
    script = _script(tmp_path, "stop-guard.py", "sys.stdout.write('Traceback: boom'); sys.exit(1)\n")
    rc, out, _ = _event_run(main, monkeypatch, capfd, ["--event", "Stop", "--script", str(script)],
                            {"conversationId": _EM, "workspacePaths": [str(tmp_path)]})
    assert rc == 1 and json.loads(out) == {}


def test_pretooluse_script_keeps_an_explicit_agy_decision(plugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], agy_home: Path) -> None:
    main = _shim_main(plugin, tmp_path)
    script = _script(tmp_path, "guard-a.py", "sys.stderr.write('no rm'); sys.exit(2)\n")
    event = {"conversationId": _EM, "workspacePaths": [str(tmp_path)],
             "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf x"}}}
    rc, out, _ = _event_run(main, monkeypatch, capfd, ["--event", "PreToolUse", "--script", str(script)], event)
    assert rc == 0 and json.loads(out) == {"decision": "deny", "reason": "no rm"}
    assert _seen(tmp_path, "guard-a.py")["stdin"]["tool_input"] == {"command": "rm -rf x"}


def test_no_projected_file_keeps_an_unexpanded_plugin_root_token(plugin, tmp_path: Path) -> None:
    _include_core(plugin, "tok", "big-tok")
    token = b"see ${CLAUDE_PLUGIN_ROOT}/x and $CLAUDE_PLUGIN_ROOT/y\n"
    (plugin / "commands" / "tok.md").write_bytes(b"---\ndescription: T\n---\n" + token)
    (plugin / "commands" / "big-tok.md").write_bytes(_big_command("big-tok") + token)
    (plugin / "commands" / "manual.md").write_bytes(b"---\ndisable-model-invocation: true\n---\n" + token)
    (plugin / "skills" / "real-dir" / "SKILL.md").write_bytes(b"---\nname: real-name\ndescription: R\n---\n" + token)
    (plugin / "skills" / "real-dir" / "ref.md").write_bytes(token)
    out = tmp_path / "out"
    gen.generate(plugin, out, "agy")
    leaks = [p.relative_to(out).as_posix() for p in out.rglob("*")
             if p.is_file() and b"CLAUDE_PLUGIN_ROOT" in p.read_bytes()]
    assert leaks == []
    assert b"${PLUGIN_ROOT}/x" in (out / "skills" / "tok" / "SKILL.md").read_bytes()


def test_zero_mcp_agy_agent_gets_inherit_mcp_false_and_mcp_agent_omits_it(plugin, tmp_path: Path) -> None:
    (plugin / "agents").mkdir(exist_ok=True)
    (plugin / "agents" / "lean.md").write_text(
        "---\nname: lean\ndescription: L\nmodel: haiku\ntools: [Read, Bash]\n---\nBody\n",
        encoding="utf-8",
    )
    (plugin / "agents" / "rag.md").write_text(
        "---\nname: rag\ndescription: R\nmodel: sonnet\ntools: [Read, mcp__project-rag__project_symbol]\n---\nBody\n",
        encoding="utf-8",
    )
    out = tmp_path / "out-mcp"
    gen.generate(plugin, out, "agy")
    lean_text = (out / "agents" / "lean.md").read_text(encoding="utf-8")
    rag_text = (out / "agents" / "rag.md").read_text(encoding="utf-8")
    assert "inheritMcp: false" in lean_text
    assert "inheritMcp: false" not in rag_text


def test_native_hook_run_command_entries_translate_to_agy_shim(plugin, tmp_path: Path, monkeypatch) -> None:
    hooks = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash|Edit",
                    "hooks": [
                        {"type": "command", "command": "hook-run", "args": ["--stdin-hook", "--advisory", "hooks.flag_em_poll_in_flight"]},
                        {"type": "command", "command": "hook-run", "args": ["--stdin-hook", "--when-applies=g1", "--", "python3", "-c", "pass"]},
                    ],
                }
            ]
        }
    }
    (plugin / "hooks" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    out = tmp_path / "out-hr"
    report = gen.generate(plugin, out, "agy")
    assert [u for u in report["unmapped"] if u["kind"] == "hook-command"] == []
    generated = json.loads((out / "hooks.json").read_text(encoding="utf-8"))
    cmds = [h["command"] for g in generated["pre-tool-use"]["PreToolUse"] for h in g["hooks"]]
    assert len(cmds) == 2
    assert any("hooks.flag_em_poll_in_flight" in c for c in cmds)
    assert any(f"-- --when-applies=g1 -- {gen._agy_python()} -c pass" in c for c in cmds)

    monkeypatch.setattr(gen.os, "name", "nt")
    win_handler = {"type": "command", "command": "hook-run", "args": ["--stdin-hook", "--when-applies=g1", "--", "python3", "-c", "pass"]}
    assert "-- --when-applies=g1 -- python -c pass" in gen._agy_hook_run_command(win_handler, out, "PreToolUse")
    assert "-- --when-applies=g1 -- python -c pass" in gen._vibe_hook_run_command(win_handler, out)
