"""dispatch.run_rag_use `ue_uncited_edits`: UE code edits with no backed example-retrieval-repo citation, per agent."""

from __future__ import annotations

import json
import os
import time

import pytest

from coordinator_core.ops.dispatch_emit import rag_use
from coordinator_core.ops.dispatch_emit import run_rag_use_op as op
from coordinator_core.ops.dispatch_emit import ue_edit_citations

SESSION = "sess-uncited"
RUN_ID = "ask-20261130T120000-aaaaaa"
RAG = "mcp__project-rag__project_symbol"
CITE = "[rag: project_symbol AMyActor]"


def _assistant(*blocks):
    return json.dumps({"message": {"role": "assistant", "content": list(blocks)}})


def _use(uid, tool, /, **inp):
    return {"type": "tool_use", "id": uid, "name": tool, "input": inp}


def _text(text):
    return {"type": "text", "text": text}


def _result(uid, error=False, content="ok"):
    return json.dumps({"message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": uid, "is_error": error, "content": content}]}})


@pytest.fixture
def env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    state = {"ue": True, "example-game-repo": True}
    monkeypatch.setattr(rag_use, "rag_tier", lambda _root, **_kw: "ue" if state["ue"] else "rag")
    monkeypatch.setattr(rag_use, "is_ue_repo", lambda _root: state["ue"])
    monkeypatch.setattr(rag_use, "example_game_repo_installed", lambda _root, **_kw: state["example-game-repo"])
    monkeypatch.setattr("coordinator_core.bash_guards._rag_serving.serving_state", lambda _cwd=None: True)
    plugin = tmp_path / "plugin"
    roles = plugin / rag_use.GATED_ROLES_RELPATH
    roles.parent.mkdir(parents=True)
    roles.write_text(json.dumps({"gated": ["*scout*"], "exempt": ["*executor*"]}), encoding="utf-8")
    wf = tmp_path / "projects" / "slug" / SESSION / "subagents" / "workflows" / "wf_one"
    wf.mkdir(parents=True)
    agents: list[tuple[str, str]] = []

    def add(agent_id, label, lines, agent_type="coordinator:executor"):
        agents.append((agent_id, label))
        (wf / "journal.jsonl").write_text(
            "\n".join(json.dumps({"type": "started", "agentId": a, "label": l}) for a, l in agents) + "\n",
            encoding="utf-8")
        body = [f"scratch/warp/{RUN_ID}"] + list(lines)
        (wf / f"agent-{agent_id}.jsonl").write_text("\n".join(body) + "\n", encoding="utf-8")
        (wf / f"agent-{agent_id}.meta.json").write_text(json.dumps({"agentType": agent_type}), encoding="utf-8")

    def call(**over):
        params = {"repo_root": str(repo), "run_id": RUN_ID, "session_id": SESSION, "plugin_root": str(plugin)}
        params.update(over)
        return op._handler(params)

    call.add, call.state, call.repo, call.wf = add, state, repo, wf
    return call


def _rows(out):
    return {(r["path"], r["agent_id"]): r["reason"] for r in out["ue_uncited_edits"]}


def _edit(path="Source/Foo/MyActor.cpp", uid="e1", error=False):
    return [_assistant(_use(uid, "Edit", file_path=path, old_string="a", new_string="b")), _result(uid, error)]


def _rag(uid="r1", error=False):
    return [_assistant(_use(uid, "mcp__project-rag__project_symbol", name="AMyActor")), _result(uid, error)]


def test_cited_edit_is_not_listed(env):
    env.add("a1", "work", _rag() + _edit() + [_assistant(_text(f"Changed Source/Foo/MyActor.cpp {CITE}"))])
    out = env()
    assert out["ue_uncited_edits"] == []


def test_uncited_edit_is_listed_with_its_reason_and_agent(env):
    env.add("a1", "work", _rag() + _edit() + [_assistant(_text("Changed Source/Foo/MyActor.cpp"))])
    env.add("a2", "work2", _edit(), agent_type="coordinator:tuner")
    out = env()
    assert out["ue_uncited_edits"] == [
        {"path": "Source/Foo/MyActor.cpp", "agent_id": "a1", "agent_type": "coordinator:executor",
         "label": "work", "reason": "no_citation"},
        {"path": "Source/Foo/MyActor.cpp", "agent_id": "a2", "agent_type": "coordinator:tuner",
         "label": "work2", "reason": "no_example_retrieval_repo_call"},
    ]


def test_backslash_and_absolute_paths_are_made_repo_relative(env):
    absolute = str(env.repo / "Source" / "Foo" / "MyActor.cpp").replace("\\", "/")
    env.add("a1", "work", _edit(path="Source\\Foo\\MyActor.cpp") + _edit(path=absolute, uid="e2"))
    env.add("a2", "work2", _edit(path="/elsewhere/Source/Other.cpp"))
    out = env()
    assert _rows(out) == {("Source/Foo/MyActor.cpp", "a1"): "no_example_retrieval_repo_call"}


def test_non_ue_path_is_not_an_edit(env):
    env.add("a1", "work", _edit(path="docs/readme.md"))
    assert env()["ue_uncited_edits"] == []


def test_bash_heredoc_redirect_is_an_edit(env):
    cmd = "cat > Source/Foo/MyActor.cpp <<'EOF'\nint x;\nEOF"
    env.add("a1", "work", [_assistant(_use("b1", "Bash", command=cmd)), _result("b1")])
    assert _rows(env()) == {("Source/Foo/MyActor.cpp", "a1"): "no_example_retrieval_repo_call"}


@pytest.mark.parametrize("cmd", [
    "sed -i 's/a/b/' Source/Foo/MyActor.cpp",
    "echo x | tee -a Source/Foo/MyActor.cpp",
    "python3 -c \"open('Source/Foo/MyActor.cpp','w').write('x')\"",
])
def test_other_bash_write_shapes_are_edits(env, cmd):
    env.add("a1", "work", [_assistant(_use("b1", "Bash", command=cmd)), _result("b1")])
    assert _rows(env()) == {("Source/Foo/MyActor.cpp", "a1"): "no_example_retrieval_repo_call"}


@pytest.mark.parametrize("cmd", [
    "grep -n AMyActor Source/Foo/MyActor.cpp",
    "cat Source/Foo/MyActor.cpp",
    "git diff -- Source/Foo/MyActor.cpp",
    "grep -n AMyActor Source/Foo/MyActor.cpp > /tmp/out.txt",
    "grep -n x Source/Foo/MyActor.cpp 2>&1",
])
def test_bash_reads_are_not_edits(env, cmd):
    env.add("a1", "work", [_assistant(_use("b1", "Bash", command=cmd)), _result("b1")])
    assert env()["ue_uncited_edits"] == []


def test_failed_edit_is_not_an_edit(env):
    env.add("a1", "work", _edit(error=True))
    assert env()["ue_uncited_edits"] == []


def test_all_failed_rag_calls_are_listed_and_add_no_halt(env):
    env.add("a1", "work", _rag(error=True) + _edit() + [_assistant(_text(f"Source/Foo/MyActor.cpp {CITE}"))])
    out = env()
    assert _rows(out) == {("Source/Foo/MyActor.cpp", "a1"): "example_retrieval_repo_failed"}
    env.state["example-game-repo"] = False
    without = env()
    assert "ue_uncited_edits" not in without
    assert out.get("halted_by") == without.get("halted_by")


def test_fake_citation_is_unbacked(env):
    env.add("a1", "work", _rag() + _edit() + [_assistant(_text("Source/Foo/MyActor.cpp [rag: project_symbol UNeverQueried]"))])
    assert _rows(env()) == {("Source/Foo/MyActor.cpp", "a1"): "unbacked_citation"}


def test_live_citation_does_not_count(env):
    env.add("a1", "work", _rag() + _edit() + [_assistant(_text("Source/Foo/MyActor.cpp [live: project_symbol AMyActor]"))])
    assert _rows(env()) == {("Source/Foo/MyActor.cpp", "a1"): "no_citation"}


def test_citation_only_in_the_brief_or_a_tool_result_does_not_count(env):
    brief = json.dumps({"message": {"role": "user", "content": [_text(f"cite like Source/Foo/MyActor.cpp {CITE}")]}})
    echoed = _result("r1", content=f"Source/Foo/MyActor.cpp {CITE}")
    env.add("a1", "work", [brief] + [_assistant(_use("r1", "mcp__project-rag__project_symbol", name="AMyActor")), echoed]
            + _edit())
    assert _rows(env()) == {("Source/Foo/MyActor.cpp", "a1"): "no_citation"}


def test_basename_cites_only_when_unique_and_report_file_or_structured_output_count(env):
    two = _edit() + _edit(path="Source/Bar/Other.cpp", uid="e2")
    env.add("a1", "work", _rag() + two + [_assistant(_text(f"MyActor.cpp {CITE}"))])
    assert _rows(env()) == {("Source/Bar/Other.cpp", "a1"): "no_citation"}
    both = _edit(path="Source/A/Same.cpp") + _edit(path="Source/B/Same.cpp", uid="e2")
    env.add("a2", "work2", _rag() + both + [_assistant(_text(f"Same.cpp {CITE}"))])
    assert {p for (p, a) in _rows(env()) if a == "a2"} == {"Source/A/Same.cpp", "Source/B/Same.cpp"}
    report = _assistant(_use("w1", "Write", file_path="notes/report.md", content=f"Source/Foo/MyActor.cpp {CITE}"))
    env.add("a3", "work3", _rag() + _edit() + [report])
    structured = _assistant(_use("s1", "StructuredOutput", summary=f"Source/Foo/MyActor.cpp {CITE}"))
    env.add("a4", "work4", _rag() + _edit() + [structured])
    out = _rows(env())
    assert ("Source/Foo/MyActor.cpp", "a3") not in out and ("Source/Foo/MyActor.cpp", "a4") not in out


def test_a_path_edited_by_several_agents_is_judged_per_agent(env):
    env.add("a1", "w1", _rag() + _edit() + [_assistant(_text(f"Source/Foo/MyActor.cpp {CITE}"))])
    env.add("a2", "w2", _rag() + _edit() + [_assistant(_text("Source/Foo/MyActor.cpp"))])
    assert _rows(env()) == {("Source/Foo/MyActor.cpp", "a2"): "no_citation"}


def test_non_ue_repo_and_no_example_game_repo_omit_the_key(env):
    env.add("a1", "work", _edit())
    env.state["example-game-repo"] = False
    assert "ue_uncited_edits" not in env()
    env.state.update(example_game_repo=True, ue=False)
    assert "ue_uncited_edits" not in env()


def test_reply_lists_on_halted_and_unhalted_alike_and_is_never_inside_rag_use(env, monkeypatch):
    env.add("a1", "scout", _edit(), agent_type="coordinator:scout")
    out = env()
    assert "halted_by" not in out and "ue_uncited_edits" in out and "ue_uncited_edits" not in out["rag_use"]
    monkeypatch.setattr("coordinator_core.bash_guards._rag_serving.serving_state", lambda _cwd=None: False)
    halted = env()
    assert halted["halted_by"] and "ue_uncited_edits" in halted and "ue_uncited_edits" not in halted["rag_use"]


def test_unresolved_or_unreadable_transcript_is_listed_never_silent(env):
    env.add("a1", "work", _edit())
    env.add("a2", "ghost", _edit())
    os.remove(env.wf / "agent-a2.jsonl")
    out = env()
    assert _rows(out)[("", "a2")] == "transcript_unreadable"
    assert ue_edit_citations.uncited_edits(env.wf / "agent-a2.jsonl", env.repo) == [
        {"path": "", "reason": "transcript_unreadable"}]


def test_native_codex_stdout_transcript_resolves_and_is_not_unreadable(env):
    env.add("a0", "anchor", [])
    env.add("a1", "work", _edit())
    os.remove(env.wf / "agent-a1.jsonl")
    codex = env.wf / "agents" / "a1" / "stdout.jsonl"
    codex.parent.mkdir(parents=True)
    codex.write_text(json.dumps({"type": "thread.started", "thread_id": "t"}) + "\n", encoding="utf-8")
    assert ("", "a1") not in _rows(env())
    os.remove(codex)
    assert _rows(env())[("", "a1")] == "transcript_unreadable"


def test_empty_transcript_and_relay_agents_make_no_row(env):
    env.add("a1", "work", [])
    (env.wf / "agent-a1.jsonl").write_text("", encoding="utf-8")
    env.add("a2", "relay", _edit(), agent_type="coordinator:op-relay")
    env.add("a3", "keep", _edit())
    assert _rows(env()) == {("Source/Foo/MyActor.cpp", "a3"): "no_example_retrieval_repo_call"}


def test_a_transcript_with_no_edit_and_no_ue_path_is_never_parsed(env, monkeypatch):
    lines = [_assistant(_use(f"u{i}", "Read", file_path="docs/a.md")) for i in range(50)]
    env.add("a1", "work", lines)
    calls = []
    real = json.loads
    monkeypatch.setattr(ue_edit_citations.json, "loads", lambda s, *a, **k: calls.append(s) or real(s, *a, **k))
    assert ue_edit_citations.uncited_edits(env.wf / "agent-a1.jsonl", env.repo) == []
    assert calls == []


def test_large_transcripts_across_thirty_agents_stay_under_200ms(env):
    filler = [_assistant(_use(f"u{i}", "Read", file_path=f"docs/f{i}.md")) for i in range(4000)]
    filler += [_assistant(_text("thinking " * 40)) for _ in range(2000)]
    for n in range(30):
        env.add(f"a{n}", f"w{n}", filler + _rag(f"r{n}") + _edit(uid=f"e{n}") + [_assistant(_text("done"))])
    start = time.process_time()
    rows = op._uncited_rows([env.wf], None, str(env.repo))
    elapsed = time.process_time() - start
    assert len(rows) == 30 and {r["reason"] for r in rows} == {"no_citation"}
    assert elapsed < 0.2, elapsed


def _install_plugin(home, name):
    root = home / "plugins" / "cache" / name
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    manifest = home / "plugins" / "installed_plugins.json"
    manifest.write_text(json.dumps({"plugins": {f"{name}@m": [{"installPath": str(root)}]}}), encoding="utf-8")
    return manifest


def test_installed_plugin_names_scan_once_then_rescan_on_manifest_change(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import plugin_review_overlay as pro

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv(pro.PLUGIN_ROOTS_ENV, raising=False)
    rag_use._PLUGIN_CACHE.clear()
    manifest = _install_plugin(tmp_path, "holodeck-control")
    calls = []
    real = pro.installed_plugin_roots
    monkeypatch.setattr(pro, "installed_plugin_roots", lambda *a, **k: calls.append(1) or real(*a, **k))

    assert "holodeck-control" in rag_use._installed_plugin_names()
    assert "holodeck-control" in rag_use._installed_plugin_names()
    assert len(calls) == 1

    _install_plugin(tmp_path, "other-plugin")
    os.utime(manifest, ns=(1, manifest.stat().st_mtime_ns + 10_000_000))
    names = rag_use._installed_plugin_names()
    assert "other-plugin" in names and "holodeck-control" not in names
    assert len(calls) == 2


@pytest.mark.parametrize("tool,reason", [
    ("mcp__reference-library__symbol", None), ("mcp__this-repo__symbol", None),
    ("mcp__github__symbol", "no_example_retrieval_repo_call"),
])
def test_a_split_server_call_backs_its_citation(env, tool, reason):
    call = [_assistant(_use("r1", tool, name="AMyActor", source="unreal")), _result("r1")]
    env.add("a1", "work", call + _edit() + [_assistant(_text("Changed Source/Foo/MyActor.cpp [rag: symbol AMyActor]"))])
    assert _rows(env()) == ({("Source/Foo/MyActor.cpp", "a1"): reason} if reason else {})
