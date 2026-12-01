"""mistral (vibe) adapter: namespaced tool mapping, subagent marker, deny shape, advisory stash and the pre_agent drain."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from coordinator_core.host_hooks import mistral_adapter, tool_policy
from coordinator_core.host_hooks.contract import Adapter, neutral_fallback
from coordinator_core.host_hooks.mistral_adapter import SERVED_EVENTS, MistralAdapter
from coordinator_core.warm import hook_http

_BIN = Path(__file__).resolve().parents[3] / "coordinator" / "bin"


@pytest.fixture(autouse=True)
def settings_home(tmp_path, monkeypatch):
    home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def _payload(name, args, **extra):
    return {"hook_event_name": "pre_tool", "tool_name": name, "tool_input": args, "session_id": "v-1",
            "cwd": "/work/repo", "parent_session_id": None, **extra}


def test_conforms_to_adapter_protocol_and_serves_what_the_engine_serves() -> None:
    assert isinstance(MistralAdapter(), Adapter)
    assert SERVED_EVENTS == hook_http.SERVED_EVENTS


def test_neutral_fallback_is_the_empty_object() -> None:
    assert neutral_fallback("mistral") == {}


def test_bash_maps_to_bash_and_pre_tool_is_a_pretooluse() -> None:
    ev = MistralAdapter().adapt_event(_payload("file_system.bash", {"command": "git push", "timeout": 5}))
    assert (ev.host, ev.event, ev.tool_name, ev.tool_input["command"]) == ("mistral", "PreToolUse", "Bash", "git push")


def test_write_file_and_edit_map_with_their_edit_args() -> None:
    adapter = MistralAdapter()
    write = adapter.adapt_event(_payload("file_system.write_file", {"file_path": "/a/b.py", "content": "x"}))
    assert (write.tool_name, write.tool_input["file_path"], write.tool_input["content"]) == ("Write", "/a/b.py", "x")
    edit = adapter.adapt_event(_payload("file_system.edit", {"file_path": "/a/b.py", "old_string": "o", "new_string": "n"}))
    assert edit.tool_name == "Edit"
    assert (edit.tool_input["file_path"], edit.tool_input["old_string"], edit.tool_input["new_string"]) == ("/a/b.py", "o", "n")


def test_unknown_tool_keeps_its_namespaced_name_so_the_spawn_steer_still_matches() -> None:
    ev = MistralAdapter().adapt_event(_payload("agents.spawn", {"message": "m"}))
    assert (ev.tool_name, ev.tool_input) == ("agents.spawn", {"message": "m"})
    assert ev.tool_name in tool_policy._NATIVE_SPAWN_TOOLS


def test_child_session_is_marked_a_subagent_and_a_parent_is_not() -> None:
    adapter = MistralAdapter()
    child = adapter.engine_event(adapter.adapt_event(_payload("file_system.bash", {"command": "ls"},
                                                              session_id="child-1", parent_session_id="v-1")))
    assert child["agent_id"] == "child-1"
    assert "agent_id" not in adapter.engine_event(adapter.adapt_event(_payload("file_system.bash", {"command": "ls"})))


def test_engine_event_stamps_the_mistral_host() -> None:
    adapter = MistralAdapter()
    event = adapter.engine_event(adapter.adapt_event(_payload("file_system.bash", {"command": "ls"})))
    assert (event["host"], event["tool_name"], event["hook_event_name"]) == ("mistral", "Bash", "PreToolUse")


def test_unserved_event_has_no_engine_event_and_renders_neutral() -> None:
    adapter = MistralAdapter()
    ev = adapter.adapt_event({**_payload("file_system.bash", {"command": "ls"}), "hook_event_name": "post_tool"})
    assert adapter.engine_event(ev) is None
    assert adapter.render(ev, {"permissionDecision": "deny"}) == {}


def test_deny_is_the_top_level_decision_shape() -> None:
    adapter = MistralAdapter()
    ev = adapter.adapt_event(_payload("file_system.bash", {"command": "ls"}))
    out = adapter.render(ev, {"permissionDecision": "deny", "permissionDecisionReason": "no"})
    assert out == {"decision": "deny", "reason": "no"}


def test_advisory_is_an_allow_that_is_stashed_for_the_next_pre_agent(settings_home) -> None:
    adapter = MistralAdapter()
    ev = adapter.adapt_event(_payload("file_system.bash", {"command": "ls"}))
    out = adapter.render(ev, {"additionalContext": "use the engine"})
    assert out == {"decision": "allow", "reason": "use the engine"}
    stash = sorted((settings_home / "unimatrix" / "vibe-advisories" / "v-1").glob("*.txt"))
    assert [p.read_text(encoding="utf-8") for p in stash] == ["use the engine"]


def test_no_advisory_stashes_nothing_and_answers_neutral(settings_home) -> None:
    adapter = MistralAdapter()
    ev = adapter.adapt_event(_payload("file_system.bash", {"command": "ls"}))
    assert adapter.render(ev, {}) == {}
    assert not (settings_home / "unimatrix" / "vibe-advisories").exists()


def test_stash_refuses_a_traversal_session_and_caps_the_backlog(settings_home) -> None:
    assert mistral_adapter.stash_advisory("../x", "t") is False
    for _ in range(mistral_adapter._STASH_CAP):
        assert mistral_adapter.stash_advisory("v-cap", "t") is True
    assert mistral_adapter.stash_advisory("v-cap", "t") is False


def test_foreign_repo_write_yields_an_advisory_and_no_deny(monkeypatch) -> None:
    from coordinator_core.write_guards import engine

    monkeypatch.setattr(engine, "evaluate", lambda event, **kw: {"hookSpecificOutput": {
        "additionalContext": "foreign repo: PM assent first"}})
    adapter = MistralAdapter()
    ev = adapter.adapt_event(_payload("file_system.write_file", {"file_path": "/other/a.py", "content": "x"}))
    verdict = tool_policy.evaluate(adapter.engine_event(ev))
    out = adapter.render(ev, verdict)
    assert out["decision"] == "allow" and "PM assent" in out["reason"]


def _drain_module():
    spec = importlib.util.spec_from_file_location("unimatrix_vibe_preagent_drain", _BIN / "unimatrix-vibe-hook-preagent-drain.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_pre_agent_drain_delivers_the_stashed_advisory_once() -> None:
    adapter = MistralAdapter()
    ev = adapter.adapt_event(_payload("file_system.bash", {"command": "ls"}))
    adapter.render(ev, {"additionalContext": "use the engine"})
    drain = _drain_module()
    body = json.dumps({"session_id": "v-1"}).encode()
    first = json.loads(drain.drain_for_payload(body))
    assert first["decision"] == "allow"
    assert "use the engine" in first["hook_specific_output"]["additional_context"]
    assert drain.drain_for_payload(body) is None


def test_pre_agent_drain_with_no_stash_and_no_spool_prints_nothing() -> None:
    assert _drain_module().drain_for_payload(json.dumps({"session_id": "v-none"}).encode()) is None
