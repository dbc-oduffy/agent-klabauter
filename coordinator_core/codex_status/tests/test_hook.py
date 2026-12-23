from __future__ import annotations

import contextlib
import json
import time
from pathlib import Path

from coordinator_core.codex_status import hook
from coordinator_core.tui_status.fields import PARTIAL_MARK, _columns
import pytest

# Patch the registry used by the publisher in the clean mirror or shared checkout.
TITLE_REGISTRY = getattr(hook, "external_registry", None) or hook.host_session_registry

SID = "01a1b63c-040a-76f2-a9b9-929d9a0d0098"


@pytest.fixture(autouse=True)
def isolated_native_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setattr(hook, "current_workflow", lambda sid: None)


def value():
    return {"session_id": SID, "alias": "actual-route", "usd": 1.23, "priced_events": 3,
            "backlog_complete": True, "coverage": {"subagents": True, "workflows": True},
            "warnings": [], "unpriced_events": 0}


def test_metadata_title_write_requires_loaded_namespace_and_preserved_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    class Connection:
        def request(self, method, params, deadline):
            calls.append((method, params))
            if method == "thread/loaded/list":
                return {"data": [SID]}
            if method == "thread/read":
                return {"thread": {"id": SID, "cwd": str(tmp_path), "name": "Original assigned work"}}
            return {}
    monkeypatch.setattr(hook.codex_app_server, "_connect", lambda *a, **kw: contextlib.nullcontext(Connection()))
    monkeypatch.setattr(hook.CodexAdapter, "proxy_argv", lambda self: ["native", "app-server", "proxy"])
    def preserve(sid, title):
        calls.append(("preserve", title))
        return {"session_id": sid, "original_task_title": title}
    monkeypatch.setattr(TITLE_REGISTRY, "preserve_task_title", preserve)
    result = hook.apply_title(value(), str(tmp_path))
    title = "actual-route · model not yet observed · unknown · unknown · ~$1.23 · wf idle"
    assert result == {"updated": True, "title": title}
    assert [call[0] for call in calls] == ["thread/loaded/list", "thread/read", "preserve", "thread/name/set"]
    assert calls[-1][1] == {"threadId": SID, "name": title}


V4_SID = "345d8052-8f72-4f5b-8b78-308b0a58be24"
V7_THREAD = "01a2159e-c31d-7c41-9af9-b219f2226404"


def _connection(calls, loaded, tmp_path, *, name="Original"):
    class Connection:
        def request(self, method, params, deadline):
            calls.append((method, params))
            if method == "thread/loaded/list":
                return {"data": loaded}
            if method == "thread/read":
                return {"thread": {"id": params["threadId"], "cwd": str(tmp_path), "name": name}}
            return {}
    return Connection()


def _patch_app_server(monkeypatch, connection):
    monkeypatch.setattr(hook.codex_app_server, "_connect", lambda *a, **kw: contextlib.nullcontext(connection))
    monkeypatch.setattr(hook.CodexAdapter, "proxy_argv", lambda self: ["native"])
    monkeypatch.setattr(TITLE_REGISTRY, "preserve_task_title",
                        lambda sid, title: {"session_id": sid, "original_task_title": title})


def test_rollout_thread_id_reads_session_meta_then_filename(tmp_path: Path) -> None:
    rollout = tmp_path / f"rollout-2026-11-26T02-10-55-{V7_THREAD}.jsonl"
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": V7_THREAD}}) + "\n", encoding="utf-8")
    assert hook.rollout_thread_id(str(rollout)) == V7_THREAD
    rollout.write_text("not json\n", encoding="utf-8")
    assert hook.rollout_thread_id(str(rollout)) == V7_THREAD
    assert hook.rollout_thread_id("relative.jsonl") is None
    assert hook.rollout_thread_id(None) is None


def test_v4_session_id_titles_the_thread_its_rollout_carries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    _patch_app_server(monkeypatch, _connection(calls, [V7_THREAD], tmp_path))
    preserved = []
    monkeypatch.setattr(TITLE_REGISTRY, "preserve_task_title",
                        lambda sid, title: preserved.append(sid) or {"session_id": sid, "original_task_title": title})
    result = hook.apply_title({**value(), "session_id": V4_SID, "thread_id": V7_THREAD}, str(tmp_path))
    assert result["updated"] is True
    assert [c[0] for c in calls] == ["thread/loaded/list", "thread/read", "thread/name/set"]
    assert calls[-1][1]["threadId"] == V7_THREAD
    assert preserved == [V4_SID]


@pytest.mark.parametrize("second_page, expected", [([SID], SID), ([], V7_THREAD)])
def test_paginated_title_lookup_prefers_session_id(tmp_path, monkeypatch, second_page, expected):
    calls = []
    metadata = _connection(calls, [], tmp_path)
    pages = []
    class Connection:
        def request(self, method, params, deadline):
            if method != "thread/loaded/list":
                return metadata.request(method, params, deadline)
            pages.append((params.get("cursor"), deadline))
            if "cursor" not in params:
                return {"data": [V7_THREAD], "nextCursor": "next"}
            return {"data": second_page}
    _patch_app_server(monkeypatch, Connection())
    result = hook.apply_title({**value(), "thread_id": V7_THREAD}, str(tmp_path))
    assert result["updated"]
    assert [cursor for cursor, _ in pages] == [None, "next"]
    assert pages[0][1] == pages[1][1]
    assert calls[-1][1]["threadId"] == expected


def test_repeated_cursor_refuses_partial_namespace(monkeypatch, tmp_path):
    methods = []
    class Connection:
        def request(self, method, params, deadline):
            methods.append(method)
            assert len(methods) <= 2
            return {"data": [V7_THREAD], "nextCursor": "loop"}
    _patch_app_server(monkeypatch, Connection())
    result = hook.apply_title({**value(), "thread_id": V7_THREAD}, str(tmp_path))
    assert result["updated"] is False
    assert methods == ["thread/loaded/list", "thread/loaded/list"]


def test_v4_session_id_with_unloaded_rollout_thread_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    _patch_app_server(monkeypatch, _connection(calls, ["some-other-thread"], tmp_path))
    result = hook.apply_title({**value(), "session_id": V4_SID, "thread_id": V7_THREAD}, str(tmp_path))
    assert result["updated"] is False
    assert [c[0] for c in calls] == ["thread/loaded/list"]


def test_handle_resolves_thread_id_from_the_payload_transcript(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    rollout = tmp_path / f"rollout-2026-11-26T02-10-55-{V7_THREAD}.jsonl"
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": V7_THREAD}}) + "\n", encoding="utf-8")
    monkeypatch.setattr(hook, "snapshot", lambda p: {**value(), "session_id": V4_SID, "cache_path": str(tmp_path / "c.json")})
    seen = []
    monkeypatch.setattr(hook, "apply_title", lambda v, cwd: seen.append(v.get("thread_id")) or {"updated": False, "reason": "x"})
    hook.handle({"session_id": V4_SID, "cwd": str(tmp_path), "transcript_path": str(rollout)}, "Stop")
    assert seen == [V7_THREAD]


def test_other_namespace_never_renames_or_starts_a_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    class Connection:
        def request(self, method, params, deadline) -> dict[str, list[str]]:
            calls.append(method)
            return {"data": ["some-other-thread"]}
    monkeypatch.setattr(hook.codex_app_server, "_connect", lambda *a, **kw: contextlib.nullcontext(Connection()))
    monkeypatch.setattr(hook.CodexAdapter, "proxy_argv", lambda self: ["native"])
    monkeypatch.setattr(TITLE_REGISTRY, "preserve_task_title", lambda *a: {})
    assert hook.apply_title(value(), str(tmp_path))["updated"] is False
    assert calls == ["thread/loaded/list"]


def test_unregistered_alias_still_attempts_the_title_write_with_the_label(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    cache = tmp_path / "cache.json"
    snap = {**value(), "alias": None, "cache_path": str(cache)}
    monkeypatch.setattr(hook, "snapshot", lambda p: snap)
    seen = []
    def attempt(v, cwd):
        seen.append(hook.status_title(v))
        return {"updated": False, "reason": "thread is not in this loaded app-server namespace"}
    monkeypatch.setattr(hook, "apply_title", attempt)
    result = hook.handle({"session_id": SID, "cwd": str(tmp_path)}, "Stop")
    assert result["reason"] != "no exact registered route alias"
    assert len(seen) == 1 and seen[0].startswith("model not yet observed · unknown · ")


def test_unobserved_alias_and_model_slots_read_unknown_like_every_host() -> None:
    from coordinator_core.codex_status.render import render
    bare = {"coverage": {}, "backlog_complete": True}
    slots = render(bare).split(" · ")
    assert slots[:3] == ["model not yet observed", "unknown", "unknown"]
    known = render({**bare, "alias": "actual-route", "model": "gpt-6.2-sol", "effort": "low"}).split(" · ")
    assert known[:3] == ["actual-route", "gpt-6.2-sol", "low"]


def test_status_event_is_fail_open_and_never_ends_a_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*a, **kw):
        raise OSError("temporarily unavailable")
    monkeypatch.setattr(hook, "snapshot", broken)
    assert hook.handle({"session_id": SID, "cwd": str(tmp_path)}, "SubagentStop")["updated"] is False
    assert hook.handle({"session_id": SID, "cwd": str(tmp_path)}, "SessionEnd")["reason"] == "not a status refresh event"


def test_subagent_stop_binds_actual_child_metadata_and_preserves_fork_dedup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_status.__main__ import snapshot
    child = "01a1b63c-040a-76f2-a9b9-929d9a0d0099"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    def meta(sid):
        return {"type": "session_meta", "payload": {"id": sid}}
    def context(turn):
        return {"type": "turn_context", "payload": {"turn_id": turn, "model": "gpt-6.1-sol", "effort": "low"}}
    def usage(inp, out):
        count = {"input_tokens": inp, "cached_input_tokens": 0, "output_tokens": out, "total_tokens": inp + out}
        return {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "last_token_usage": count, "total_token_usage": count, "model_context_window": 475000}}}
    prefix = [meta(SID), context("root-turn"), usage(1000, 100)]
    parent_path, child_path = tmp_path / "parent.jsonl", tmp_path / "child.jsonl"
    parent_path.write_text("".join(json.dumps(row) + "\n" for row in prefix))
    # The first real child metadata has no parent; copied parent metadata must
    # never replace the actual child UUID or be billed a second time.
    child_path.write_text("".join(json.dumps(row) + "\n" for row in [meta(child), *prefix, context("child-turn"), usage(200, 20)]))
    before = snapshot({"session_id": SID, "rollouts": [str(parent_path)]})
    payload = {"session_id": SID, "cwd": str(tmp_path), "agent_id": "not-a-session-identity",
               "transcript_path": str(parent_path), "agent_transcript_path": str(child_path)}
    first = hook.handle(payload, "SubagentStop")["snapshot"]
    second = hook.handle(payload, "SubagentStop")["snapshot"]
    assert before["usd"] == .003
    assert first["usd"] == second["usd"] == .0036
    assert first["threads"] == 2 and first["priced_events"] == 2
    assert first["subagent_stop_ownership"]["child_session_id"] == child
    assert first["subagent_stop_ownership"]["parent_session_id"] == SID


def test_subagent_stop_never_substitutes_parent_uuid_for_child(tmp_path: Path) -> None:
    import pytest
    from coordinator_core.codex_status.collect import bind_subagent_stop
    from coordinator_core.codex_status.model import empty
    path = tmp_path / "wrong-child.jsonl"
    path.write_text(json.dumps({"type": "session_meta", "payload": {"id": SID}}) + "\n")
    state = empty(SID)
    with pytest.raises(ValueError, match="parent, not a child"):
        bind_subagent_stop(state, SID, path)
    assert state["files"] == {} and state["threads"] == {}


def _sol_rollout(path: Path, model: str) -> None:
    count = {"input_tokens": 1000, "cached_input_tokens": 500, "output_tokens": 100, "total_tokens": 1100}
    rows = [{"type": "session_meta", "payload": {"id": SID}},
            {"type": "turn_context", "payload": {"turn_id": "sol-turn", "model": model, "effort": "low"}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {
                "last_token_usage": count, "total_token_usage": count, "model_context_window": 475000}}}]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def test_gpt_62_sol_cached_input_prices_through_the_hook_while_coverage_is_incomplete(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_status.render import render
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    rollout = tmp_path / "rollout.jsonl"
    _sol_rollout(rollout, "gpt-6.2-sol")
    value = hook.handle({"session_id": SID, "cwd": str(tmp_path), "transcript_path": str(rollout)}, "Stop")["snapshot"]
    assert value["priced_events"] == 1 and value["unpriced_events"] == 0
    assert value["usd"] == pytest.approx(0.00205)  # 500 uncached @2 + 500 cached @0.10 + 100 out @10, per 1M
    assert hook.render({**value, "alias": "actual-route"}) == f"actual-route · gpt-6.2-sol · low · ▱▱▱▱▱ 0% win · ~$0.00{PARTIAL_MARK} · wf idle"
    title = hook.status_title({**value, "alias": "actual-route"})
    assert _columns(title) <= hook.NATIVE_TITLE_COLUMNS
    alias, model, effort, context, cost, *_ = title.split(" · ")
    assert (alias, model, effort) == ("actual-route", "gpt-6.2-sol", "low")
    assert context.split()[-2:] == ["0%", "win"]
    assert cost == "~$0.00"
    assert "$" in value["text"] and value["text"] == render(value)
    assert value["coverage"] == {"subagents": False, "workflows": False}


def test_status_title_is_the_render_line_with_model_effort_and_gauge_slots() -> None:
    value = {"alias": "actual-route", "model": "gpt-6.2-sol", "effort": "high", "context_percent": 42.0,
             "usd": 1.5, "priced_events": 1, "backlog_complete": True, "coverage": {"subagents": True, "workflows": True}}
    title = hook.status_title(value)
    assert title == hook.render(value)
    assert title.startswith("actual-route · gpt-6.2-sol · high · ") and "42" in title and "~$1.50" in title and title.endswith("wf idle")
    assert hook.status_title({k: v for k, v in value.items() if k != "context_percent"}).count("unknown") == 1
    assert hook.status_title({**value, "alias": None}).startswith("gpt-6.2-sol · high · ▰▰▱▱▱ 42% ctx · ")


@pytest.mark.parametrize(("alias", "context", "usd", "holder", "task"), [
    ("agent-klabauter-codex-machine-a-186", 26.56, 22.2259, False, "Original assigned work"),
    ("player-preview-codex-machine-a-188", 28.47, 3.3332, True,
     "please pick up the work from player-preview-codex-machine-a-1…"),
])
@pytest.mark.parametrize("show_workflow", [False, True])
def test_stop_publishes_observed_model_effort_and_partial_usage(
    tmp_path, monkeypatch, alias, context, usd, holder, task, show_workflow,
):
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    snapshot = {**value(), "alias": alias, "model": "gpt-6.2-sol", "effort": "medium",
                "context_percent": context, "context_percent_basis": "window", "usd": usd,
                "priced_events": 1, "backlog_complete": True, "coverage": {"subagents": False},
                "cache_path": str(tmp_path / "cache.json")}
    calls = []
    _patch_app_server(monkeypatch, _connection(calls, [SID], tmp_path, name=task))
    def preserve(sid, title):
        calls.append(("preserve", (sid, title)))
        return {"session_id": sid, "original_task_title": title}
    monkeypatch.setattr(TITLE_REGISTRY, "preserve_task_title", preserve)
    monkeypatch.setattr(hook, "snapshot", lambda params: dict(snapshot))
    monkeypatch.setattr(hook, "is_box_holder", lambda sid: holder)
    monkeypatch.setattr(hook, "current_workflow", lambda sid: {
        "run_id": "ask-20261214T011932-123abc", "stage": "C3",
    })
    badge = f"{hook.COMPASS} " if holder else ""
    identity = f"{badge}{alias} · gpt-6.2-sol · medium"
    observed_context = f"{context:.0f}% win"
    partial_cost = f"~${usd:.2f}"
    workflow = "wf ask-123abc C3"
    wide = _columns(f"{identity} · {observed_context} · {partial_cost} · {workflow}")
    monkeypatch.setattr(hook, "NATIVE_TITLE_COLUMNS", wide if show_workflow else wide - 1)

    result = hook.handle({"session_id": SID, "cwd": str(tmp_path)}, "Stop")
    assert result["updated"] is True
    title = result["title"]
    assert calls[-2] == ("preserve", (SID, task))
    assert calls[-1] == ("thread/name/set", {"threadId": SID, "name": title})
    assert title.startswith(f"{identity} · ")
    # One column short of everything: context goes first, the workflow label stays.
    assert (observed_context in title) == show_workflow
    assert partial_cost in title.split(" · ")
    assert workflow in title
    assert _columns(title) <= hook.NATIVE_TITLE_COLUMNS
    receipt = json.loads((settings / "state" / "codex-status" / f"{SID}.last-refresh.json").read_text())
    assert (receipt["event"], receipt["updated"], receipt["title"]) == ("Stop", True, title)

    absent = hook.status_title({**snapshot, "context_percent": None, "priced_events": 0})
    assert "unknown · unknown" in absent and "~$" not in absent


@pytest.mark.parametrize("partial", [False, True])
def test_native_title_keeps_telemetry_when_workflow_label_does_not_fit(monkeypatch, partial):
    snapshot = {
        **value(), "alias": "player-preview-codex-machine-a-188", "model": "gpt-6.2-sol",
        "effort": "medium", "context_percent": 28.47, "context_percent_basis": "window",
        "usd": 3.3332, "group_em_holder": True, "coverage": {"subagents": not partial},
        "workflow": {"run_id": "ask-20261214T011932-123abc", "stage": "C3"},
    }
    required = f"{hook.COMPASS} player-preview-codex-machine-a-188 · gpt-6.2-sol · medium · 28% win · ~$3.33"
    with_label = f"{required} · wf ask-123abc C3"
    monkeypatch.setattr(hook, "NATIVE_TITLE_COLUMNS", _columns(with_label) - 1)
    # A shared render that still shows the workflow label keeps it and gives up context instead.
    shortened = f"{required.replace(' · 28% win', '')} · wf ask-123abc C3"
    assert hook.status_title(snapshot) == shortened

    monkeypatch.setattr(hook, "NATIVE_TITLE_COLUMNS", _columns(with_label))
    assert hook.status_title(snapshot) == with_label


def test_unpreserved_task_prevents_title_write(tmp_path, monkeypatch):
    calls = []
    _patch_app_server(monkeypatch, _connection(calls, [SID], tmp_path))
    monkeypatch.setattr(TITLE_REGISTRY, "preserve_task_title", lambda sid, title: None)
    assert hook.apply_title(value(), str(tmp_path)) == {
        "updated": False, "reason": "original task title was not durably preserved",
    }
    assert [method for method, _ in calls] == ["thread/loaded/list", "thread/read"]


def test_previously_unpriced_gpt_62_sol_events_reprice_on_the_next_refresh(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_status import model as status_model
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    rollout = tmp_path / "rollout.jsonl"
    _sol_rollout(rollout, "gpt-6.2-sol")
    payload = {"session_id": SID, "cwd": str(tmp_path), "transcript_path": str(rollout)}
    priced = status_model.estimate_usd
    monkeypatch.setattr(status_model, "estimate_usd", lambda *a, **kw: None)  # the table before the rate existed
    before = hook.handle(payload, "Stop")["snapshot"]
    assert before["priced_events"] == 0 and before["unpriced_events"] == 1
    assert hook.render({**before, "alias": "actual-route"}) == "actual-route · gpt-6.2-sol · low · ▱▱▱▱▱ 0% win · unknown · wf idle"
    monkeypatch.setattr(status_model, "estimate_usd", priced)
    after = hook.handle(payload, "Stop")["snapshot"]
    assert after["priced_events"] == 1 and after["unpriced_events"] == 0
    assert after["usd"] == pytest.approx(0.00205)
    assert hook.render({**after, "alias": "actual-route"}) == f"actual-route · gpt-6.2-sol · low · ▱▱▱▱▱ 0% win · ~$0.00{PARTIAL_MARK} · wf idle"
    assert "~$" in after["text"] and not after["text"].endswith("unknown")


def test_detached_entry_reads_the_stdin_payload_and_runs_the_refresh(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    import io
    seen = []
    payload = {"session_id": SID, "cwd": "C:/x"}
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(hook, "handle", lambda p, event: seen.append((p, event)) or {"updated": True})
    assert hook.main(["--event", "PostCompact"]) == 0
    assert seen == [(payload, "PostCompact")] and capsys.readouterr().out.strip() == "{}"


def test_cold_proxy_handshake_is_not_cut_off_at_200ms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cold proxy needs ~0.6s to upgrade; the 0.2s bound made every refresh fail unseen. Fakes _connect: does not cover the interactive-TUI namespace return."""
    from coordinator_core.agent_pipe.codex_app_server import AppServerUnreachable
    class Connection:
        def request(self, method, params, deadline):
            if method == "thread/loaded/list":
                return {"data": [SID]}
            if method == "thread/read":
                return {"thread": {"id": SID, "cwd": str(tmp_path), "name": "Original"}}
            return {}
    def connect(argv, *, experimental=False, timeout=15.0):
        if timeout < 0.6:
            raise AppServerUnreachable(-1, "no upgrade reply from the app-server")
        return contextlib.nullcontext(Connection())
    monkeypatch.setattr(hook.codex_app_server, "_connect", connect)
    monkeypatch.setattr(hook.CodexAdapter, "proxy_argv", lambda self: ["native"])
    monkeypatch.setattr(TITLE_REGISTRY, "preserve_task_title",
                        lambda sid, title: {"session_id": sid, "original_task_title": title})
    assert hook.apply_title(value(), str(tmp_path))["updated"] is True


def test_refresh_outcome_reason_is_persisted_never_swallowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    snap = {**value(), "cache_path": str(tmp_path / "cache.json")}
    monkeypatch.setattr(hook, "snapshot", lambda p: snap)
    def refuse(v, cwd):
        raise RuntimeError("no upgrade reply from the app-server")
    monkeypatch.setattr(hook, "apply_title", refuse)
    result = hook.handle({"session_id": SID, "cwd": str(tmp_path)}, "Stop")
    assert result["updated"] is False
    logged = json.loads((tmp_path / "settings" / "state" / "codex-status" / f"{SID}.last-refresh.json").read_text())
    assert logged["updated"] is False and logged["event"] == "Stop"
    assert logged["reason"] == "RuntimeError: no upgrade reply from the app-server"
    monkeypatch.setattr(hook, "apply_title", lambda v, cwd: {"updated": False, "reason": "thread is not in this loaded app-server namespace"})
    hook.handle({"session_id": SID, "cwd": str(tmp_path)}, "Stop")
    logged = json.loads((tmp_path / "settings" / "state" / "codex-status" / f"{SID}.last-refresh.json").read_text())
    assert logged["reason"] == "thread is not in this loaded app-server namespace"


def test_workflow_progress_receipt_survives_stop_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    directory = tmp_path / "state" / "codex-status"
    outcome = {"updated": True, "title": "owner · wf run-a Review"}
    hook.record_result(SID, hook.WORKFLOW_PROGRESS, outcome)
    hook.record_result(SID, "Stop", {"updated": False, "reason": "unchanged"})

    latest = json.loads((directory / f"{SID}.last-refresh.json").read_text(encoding="utf-8"))
    progress = json.loads((directory / f"{SID}.last-workflow-progress.json").read_text(encoding="utf-8"))
    assert latest["event"] == "Stop" and latest["reason"] == "unchanged"
    assert progress["event"] == hook.WORKFLOW_PROGRESS
    assert progress["updated"] is True and progress["title"] == outcome["title"]


def _footer_config(tmp_path: Path, items: object) -> None:
    home = tmp_path / "codex-home"
    home.mkdir(exist_ok=True)
    (home / "config.toml").write_text(f"[tui]\nstatus_line = {json.dumps(items)}\n", encoding="utf-8")


def _handled_title(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **snap) -> str:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    base = {**value(), "model": "gpt-6.2-sol", "effort": "high", "cache_path": str(tmp_path / "cache.json"), **snap}
    monkeypatch.setattr(hook, "snapshot", lambda p: dict(base))
    seen = []
    monkeypatch.setattr(hook, "apply_title", lambda v, cwd: seen.append(hook.status_title(v)) or {"updated": False, "reason": "x"})
    hook.handle({"session_id": SID, "cwd": str(tmp_path)}, "Stop")
    return seen[0]


def test_failed_footer_read_never_rewrites_the_personal_config(tmp_path, monkeypatch) -> None:
    _footer_config(tmp_path, ["thread-name", "git-branch"])
    config = tmp_path / "codex-home" / "config.toml"
    before = config.read_bytes()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(hook, "snapshot", lambda p: {**value(), "cache_path": str(tmp_path / "c.json")})
    monkeypatch.setattr(hook, "apply_title", lambda v, cwd: (_ for _ in ()).throw(RuntimeError("Status line failed")))
    result = hook.handle({"session_id": SID, "cwd": str(tmp_path)}, "Stop")
    assert result["updated"] is False and "RuntimeError" in result["reason"]
    assert config.read_bytes() == before


def test_current_session_workflow_is_shown_with_alias_and_coverage_mark(tmp_path, monkeypatch) -> None:
    run = {"run_id": "ask-20261203T232242-f5e729", "stage": "review", "terminal_outcome": None, "fire_id": "f", "exit_code": None}
    monkeypatch.setattr(hook, "current_workflow", lambda sid: run if sid == SID else None)
    title = _handled_title(tmp_path, monkeypatch, coverage={"subagents": False, "workflows": True})
    assert title.startswith("actual-route · ") and "~$1.23" in title.split(" · ")
    assert title.endswith(" · wf ask-f5e729 review")
    monkeypatch.setattr(hook, "current_workflow", lambda sid: {**run, "terminal_outcome": "failed", "exit_code": 1})
    assert " · wf ask-f5e729 failed exit 1" in _handled_title(tmp_path, monkeypatch)
    monkeypatch.setattr(hook, "current_workflow", lambda sid: None)
    assert "wf 97e4" not in _handled_title(tmp_path, monkeypatch)


def test_failed_workflow_read_leaves_the_title_without_a_workflow_slot(tmp_path, monkeypatch) -> None:
    from coordinator_core.tui_status import session_status
    monkeypatch.undo()
    def broken(self, session_id):
        raise RuntimeError("store unreadable")
    monkeypatch.setattr(session_status.SessionStatusStore, "read", broken)
    assert hook.current_workflow(SID) is None


def test_alias_rebinds_on_the_first_event_after_registration_following_new(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    rows = []
    from coordinator_core.codex_status import __main__ as status_main
    monkeypatch.setattr(status_main, "registered_alias", lambda sid: rows[0] if rows else None)
    rollout = tmp_path / "rollout.jsonl"
    _sol_rollout(rollout, "gpt-6.2-sol")
    seen = []
    monkeypatch.setattr(hook, "apply_title", lambda v, cwd: seen.append(hook.status_title(v)) or {"updated": False, "reason": "x"})
    payload = {"session_id": SID, "cwd": str(tmp_path), "transcript_path": str(rollout)}
    hook.handle(payload, "SessionStart")
    rows.append("coordinator-content-repo-codex-machine-a-3043")
    hook.handle(payload, "Stop")
    assert "▱▱▱▱▱ 0% win" in seen[0] and not seen[0].startswith("coordinator-content-repo") and seen[1].startswith("coordinator-content-repo-codex-machine-a-3043 · ")


def test_failed_title_refresh_is_silent_on_stderr_and_recorded(tmp_path, monkeypatch, capsys) -> None:
    import io
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps({"session_id": SID, "cwd": str(tmp_path)})))
    monkeypatch.setattr(hook, "snapshot", lambda p: {**value(), "cache_path": str(tmp_path / "c.json")})
    monkeypatch.setattr(hook, "apply_title", lambda v, cwd: {"updated": False, "reason": "thread is not in this loaded app-server namespace"})
    assert hook.main(["--event", "Stop"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "{}" and captured.err == ""
    assert (tmp_path / "settings" / "state" / "codex-status" / f"{SID}.last-refresh.json").is_file()


def _holder(monkeypatch, record):
    from coordinator_core.group_em import nomination
    def read(*a, **kw):
        if isinstance(record, Exception):
            raise record
        return record
    monkeypatch.setattr(nomination, "box_holder", read)


def test_verified_live_box_holder_title_starts_with_the_compass_and_others_never(tmp_path, monkeypatch) -> None:
    _holder(monkeypatch, {"session_id": SID, "live": True, "peer_name": "group-em-x"})
    assert _handled_title(tmp_path, monkeypatch).startswith(f"{hook.COMPASS} actual-route · ")
    _holder(monkeypatch, {"session_id": "11111111-2222-4333-8444-555555555555", "live": True, "peer_name": "actual-route"})
    assert hook.COMPASS not in _handled_title(tmp_path, monkeypatch)
    _holder(monkeypatch, {"session_id": SID, "live": False})
    assert hook.COMPASS not in _handled_title(tmp_path, monkeypatch)


def test_displacement_pending_and_unreadable_records_return_the_ordinary_title(tmp_path, monkeypatch) -> None:
    _holder(monkeypatch, {"session_id": SID, "live": True})
    assert _handled_title(tmp_path, monkeypatch).startswith(hook.COMPASS)
    _holder(monkeypatch, None)
    assert _handled_title(tmp_path, monkeypatch).startswith("actual-route · ")
    _holder(monkeypatch, OSError("unreadable"))
    assert _handled_title(tmp_path, monkeypatch).startswith("actual-route · ")
    _holder(monkeypatch, {"session_id": "not-a-uuid", "live": True})
    assert hook.COMPASS not in _handled_title(tmp_path, monkeypatch)


def test_session_with_no_nomination_record_is_not_the_box_holder(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    assert hook.is_box_holder(SID) is False


def test_preserve_never_stores_the_compass_as_the_original_task_title(tmp_path, monkeypatch) -> None:
    calls = []
    connection = _connection(calls, [SID], tmp_path)
    original = connection.request
    def request(method, params, deadline):
        if method == "thread/read":
            return {"thread": {"id": SID, "cwd": str(tmp_path), "name": f"{hook.COMPASS} Original assigned work"}}
        return original(method, params, deadline)
    connection.request = request
    _patch_app_server(monkeypatch, connection)
    stored = []
    monkeypatch.setattr(TITLE_REGISTRY, "preserve_task_title",
                        lambda sid, title: stored.append(title) or {"session_id": sid, "original_task_title": title})
    result = hook.apply_title({**value(), "group_em_holder": True}, str(tmp_path))
    assert stored == ["Original assigned work"]
    assert result["updated"] is True and result["title"].startswith(f"{hook.COMPASS} actual-route")
    assert hook.strip_compass(hook.COMPASS) is None


def _argv_probe(monkeypatch, tmp_path):
    seen: list = []
    monkeypatch.setattr(hook.codex_app_server, "_connect",
                        lambda argv, **kw: seen.append(list(argv)) or contextlib.nullcontext(_connection([], [SID], tmp_path)))
    monkeypatch.setattr(hook.CodexAdapter, "proxy_argv", lambda self: ["native", "app-server", "proxy"])
    monkeypatch.setattr(TITLE_REGISTRY, "preserve_task_title",
                        lambda sid, title: {"session_id": sid, "original_task_title": title})
    return seen


def _live_record(tmp_path, monkeypatch, sid):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    sock = tmp_path / "s"
    sock.write_text("")
    monkeypatch.setattr(hook.session_server, "host_alive", lambda pid, start: True)
    hook.session_server.write_record(sid, str(sock), 4242, "start")
    return str(sock)


def test_a_session_record_points_the_proxy_at_its_private_socket(tmp_path, monkeypatch) -> None:
    seen = _argv_probe(monkeypatch, tmp_path)
    sock = _live_record(tmp_path, monkeypatch, SID)
    assert hook.apply_title(value(), str(tmp_path))["updated"] is True
    assert seen == [["native", "app-server", "proxy", "--sock", sock]]


def test_a_record_under_the_rollout_thread_id_also_selects_the_socket(tmp_path, monkeypatch) -> None:
    seen = _argv_probe(monkeypatch, tmp_path)
    sock = _live_record(tmp_path, monkeypatch, V7_THREAD)
    hook.apply_title({**value(), "thread_id": V7_THREAD}, str(tmp_path))
    assert seen == [["native", "app-server", "proxy", "--sock", sock]]


def test_no_record_or_a_dead_host_keeps_the_default_proxy_argv(tmp_path, monkeypatch) -> None:
    seen = _argv_probe(monkeypatch, tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    hook.apply_title(value(), str(tmp_path))
    _live_record(tmp_path, monkeypatch, SID)
    monkeypatch.setattr(hook.session_server, "host_alive", lambda pid, start: False)
    hook.apply_title(value(), str(tmp_path))
    assert seen == [["native", "app-server", "proxy"]] * 2


def _stage_event(**over):
    return {"event": "stage", "lookup": "ok", "run_id": "97e4fae3aabbccdd", "fire_id": "f1", "stage": "review",
            "terminal_outcome": None, "exit_code": None, "freshness": "live", "next_action": "wait", **over}


def _transition(tmp_path, monkeypatch, thread_cwd, calls, **env):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(hook, "snapshot", lambda p: {**value(), "cache_path": str(tmp_path / "c.json")})
    monkeypatch.setattr(hook, "is_box_holder", lambda sid: False)
    _patch_app_server(monkeypatch, _connection(calls, [SID], thread_cwd))
    return hook.refresh_for_transition(_stage_event(), str(tmp_path), {"CODEX_SESSION_ID": SID, **env})


def test_run_transition_titles_the_calling_thread_with_the_event_run(tmp_path, monkeypatch) -> None:
    calls = []
    result = _transition(tmp_path, monkeypatch, tmp_path, calls)
    assert result["updated"] is True and " · wf 97e4fae3aabbccdd review" in result["title"] and "->" not in result["title"]
    assert calls[-1] == ("thread/name/set", {"threadId": SID, "name": result["title"]})
    assert (tmp_path / "settings" / "state" / "codex-status" / f"{SID}.last-refresh.json").is_file()


def test_run_transition_refuses_a_thread_whose_cwd_differs(tmp_path, monkeypatch) -> None:
    calls = []
    other = tmp_path / "elsewhere"
    other.mkdir()
    result = _transition(tmp_path, monkeypatch, other, calls)
    assert result["updated"] is False and "did not match" in result["reason"]
    assert "thread/name/set" not in [c[0] for c in calls]


def test_run_transition_without_a_codex_thread_or_run_refreshes_nothing(tmp_path, monkeypatch) -> None:
    assert hook.refresh_for_transition(_stage_event(), str(tmp_path), {})["updated"] is False
    assert hook.refresh_for_transition(_stage_event(run_id=None), str(tmp_path), {"CODEX_SESSION_ID": SID})["updated"] is False
    assert hook.refresh_for_transition(_stage_event(), str(tmp_path), {"CODEX_SESSION_ID": "nope"})["updated"] is False


def test_failed_title_write_leaves_the_wait_output_intact(tmp_path, monkeypatch, capsys) -> None:
    from coordinator_core.invoke import __main__ as invoke_main
    from coordinator_core.tui_status.session_status import SessionStatusStore

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CODEX_SESSION_ID", SID)
    event = _stage_event()
    monkeypatch.setattr(SessionStatusStore, "bound_run",
                        lambda _self, _sid, _cwd: (None, event["run_id"], event["fire_id"]), raising=False)
    attempts = []

    def boom(event, cwd):
        attempts.append(1)
        raise RuntimeError("app-server down")
    monkeypatch.setattr(hook, "refresh_on_change", boom)
    invoke_main._stage_line_and_title(str(tmp_path))(_stage_event())
    captured = capsys.readouterr()
    out = captured.err.strip().splitlines()
    assert attempts == [1]
    assert captured.out == "" and len(out) == 1 and json.loads(out[0])["event"] == "stage"


def test_outside_codex_the_stage_line_is_written_with_no_title_refresh(tmp_path, monkeypatch, capsys) -> None:
    from coordinator_core.invoke import __main__ as invoke_main

    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    monkeypatch.setattr(hook, "refresh_on_change", lambda *a: pytest.fail("refreshed outside Codex"))
    invoke_main._stage_line_and_title(str(tmp_path))(_stage_event())
    captured = capsys.readouterr()
    assert captured.out == "" and json.loads(captured.err.strip())["event"] == "stage"


def _status_harness(tmp_path, monkeypatch, stages):
    import subprocess

    from coordinator_core.ops.workflow_fire import fire, notify, run_feed

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CODEX_SESSION_ID", SID)
    monkeypatch.setattr(hook, "snapshot", lambda p: {**value(), "cache_path": str(tmp_path / "c.json")})
    monkeypatch.setattr(hook, "is_box_holder", lambda sid: False)
    calls = []
    _patch_app_server(monkeypatch, _connection(calls, [SID], tmp_path))
    record = {"fire_id": "f1", "run_id": "97e4fae3aabbccdd", "repo_root": str(tmp_path), "state": "running"}
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: tmp_path / "registry")
    monkeypatch.setattr(fire, "_read_record", lambda path: dict(record))
    monkeypatch.setattr(notify, "refresh_record", lambda path, rec, **kw: rec)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("title refresh spawned a process"))
    views = iter(stages)
    monkeypatch.setattr(run_feed, "run_view", lambda root, rec: {**_stage_event(stage=next(views)), "event": None})
    return fire, calls


def test_fire_status_refreshes_the_title_once_per_stage_transition_with_no_lifecycle_hook(tmp_path, monkeypatch) -> None:
    fire, calls = _status_harness(tmp_path, monkeypatch, ["review", "review", "landed"])
    fire.fire_status("f1", str(tmp_path))
    fire.fire_status("f1", str(tmp_path))
    fire.fire_status("f1", str(tmp_path))
    writes = [c for c in calls if c[0] == "thread/name/set"]
    assert len(writes) == 2
    assert "wf 97e4fae3aabbccdd review" in writes[0][1]["name"] and "landed" in writes[1][1]["name"]


def test_fire_status_outside_codex_or_on_a_failing_title_still_returns_the_record(tmp_path, monkeypatch) -> None:
    fire, calls = _status_harness(tmp_path, monkeypatch, ["review", "landed"])
    monkeypatch.delenv("CODEX_SESSION_ID")
    assert fire.fire_status("f1", str(tmp_path))["fire_id"] == "f1" and calls == []
    monkeypatch.setenv("CODEX_SESSION_ID", SID)
    monkeypatch.setattr(hook, "refresh_for_transition", lambda *a: (_ for _ in ()).throw(RuntimeError("down")))
    assert fire.fire_status("f1", str(tmp_path))["fire_id"] == "f1"


def test_a_failing_title_refresh_is_not_retried_on_every_poll(tmp_path, monkeypatch) -> None:
    fire, calls = _status_harness(tmp_path, monkeypatch, ["review"] * 4)
    attempts = []

    def failing(*args):
        attempts.append(1)
        return {"updated": False, "reason": "ConnectionError: down"}

    monkeypatch.setattr(hook, "refresh_for_transition", failing)
    for _ in range(3):
        fire.fire_status("f1", str(tmp_path))
    assert len(attempts) == 1
    real = time.time()
    monkeypatch.setattr(hook.time, "time", lambda: real + hook._RETRY_BACKOFF_SECONDS + 1)
    fire.fire_status("f1", str(tmp_path))
    assert len(attempts) == 2


def test_a_second_runs_transition_keeps_the_first_runs_last_seen_key(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CODEX_SESSION_ID", SID)
    attempts = []
    monkeypatch.setattr(hook, "refresh_for_transition", lambda *a: attempts.append(1) or {"updated": True})
    for run in ("aaaa", "bbbb", "aaaa", "bbbb"):
        hook.refresh_on_change({"run_id": run, "stage": "review"}, str(tmp_path))
    assert len(attempts) == 2


def test_fire_status_reports_the_journal_phase_when_the_stored_stage_is_absent(tmp_path, monkeypatch) -> None:
    fire, calls = _status_harness(tmp_path, monkeypatch, [None, None])
    journal = tmp_path / "registry" / "headless" / "f1" / "journal.jsonl"
    journal.parent.mkdir(parents=True)
    journal.write_text(json.dumps({"type": "agent", "label": "review:r1"}) + "\n", encoding="utf-8")
    monkeypatch.delenv("CODEX_SESSION_ID")
    assert fire.fire_status("f1", str(tmp_path))["stage"] == "review" and calls == []
    monkeypatch.setenv("CODEX_SESSION_ID", SID)
    journal.write_text("", encoding="utf-8")
    assert fire.fire_status("f1", str(tmp_path))["stage"] is None


@pytest.mark.parametrize("loaded", [[SID], ["other-thread"]])
def test_windows_title_uses_directory_daemon_and_confirms_owner(tmp_path, monkeypatch, loaded):
    calls = []
    connection = _connection(calls, loaded, tmp_path)
    _patch_app_server(monkeypatch, connection)
    monkeypatch.setattr(hook.session_server, "read_record", lambda sid: None)
    monkeypatch.setattr(hook.session_server, "read_directory_port", lambda cwd: 32768 if cwd == str(tmp_path) else None)

    def connect(port, *, timeout):
        assert port == 32768
        assert timeout <= 0.2
        return contextlib.nullcontext(connection)

    monkeypatch.setattr(hook.codex_app_server, "connect_loopback", connect)
    monkeypatch.setattr(hook.CodexAdapter, "proxy_argv", lambda self: pytest.fail("unexpected proxy spawn"))
    result = hook.apply_title(value(), str(tmp_path))
    assert result["updated"] is (SID in loaded)
    assert ("thread/name/set" in [method for method, _ in calls]) is (SID in loaded)


def test_workflow_refresh_uses_existing_unix_socket_or_skips_without_a_proxy(tmp_path, monkeypatch):
    calls = []
    connection = _connection(calls, [SID], tmp_path)
    _patch_app_server(monkeypatch, connection)
    monkeypatch.setattr(hook.CodexAdapter, "proxy_argv", lambda self: pytest.fail("started a proxy"))
    sock = "existing-socket"
    monkeypatch.setattr(hook.session_server, "read_record", lambda sid: {"sock":sock})
    monkeypatch.setattr(hook.session_server, "read_directory_port", lambda cwd: None)

    def connect(path, *, timeout):
        assert path == sock and timeout <= 0.2
        return contextlib.nullcontext(connection)

    monkeypatch.setattr(hook.codex_app_server, "connect_unix", connect)
    assert hook.apply_title(value(), str(tmp_path), existing_server_only=True)["updated"]
    monkeypatch.setattr(hook.session_server, "read_record", lambda sid: None)
    assert hook.apply_title(value(), str(tmp_path), existing_server_only=True) == {
        "updated": False, "reason": "no existing Codex status endpoint"
    }


def test_a_relocated_socket_is_dialled_directly_and_never_through_the_default_proxy(tmp_path, monkeypatch):
    connection = _connection([], [SID], tmp_path)
    _patch_app_server(monkeypatch, connection)
    monkeypatch.setattr(hook.CodexAdapter, "proxy_argv", lambda self: pytest.fail("started a proxy"))
    monkeypatch.setattr(hook.session_server, "read_record", lambda sid: {"sock": "listener", "relocated": True})
    dialled = []
    monkeypatch.setattr(hook.codex_app_server, "connect_unix",
                        lambda path, *, timeout: dialled.append(path) or contextlib.nullcontext(connection))
    assert hook.apply_title(value(), str(tmp_path))["updated"] and dialled == ["listener"]


def test_workflow_event_updates_title_from_cache_without_collecting_usage(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(hook, "cached_snapshot", lambda sid: value())
    monkeypatch.setattr(hook, "snapshot", lambda params: pytest.fail("rescanned transcripts during workflow progress"))
    monkeypatch.setattr(hook, "is_box_holder", lambda sid: pytest.fail("read nominations for ordinary workflow progress"))
    monkeypatch.setattr(hook, "current_workflow", lambda sid: {"run_id":"run-a", "stage":"Review"})
    monkeypatch.setattr(hook, "record_result", lambda *args: None)

    def apply(snapshot, cwd, *, existing_server_only):
        assert existing_server_only and cwd == str(tmp_path)
        seen.append(hook.status_title(snapshot))
        return {"updated": True}

    monkeypatch.setattr(hook, "apply_title", apply)
    assert hook.handle({"session_id":SID, "cwd":str(tmp_path)}, hook.WORKFLOW_PROGRESS)["updated"]
    assert "wf run-a Review" in seen[0]


def _astra_rollout(tmp_path: Path, thread: str, *, parent: str | None = None) -> Path:
    from coordinator_core.codex_status.tests.test_status import metadata, context, usage, write
    path = tmp_path / f"rollout-2026-12-19T01-00-00-{thread}.jsonl"
    write(path, [metadata(thread, parent), context("t1", "gpt-6.3-astra"), usage(200_000, 100_000, 10_000)])
    return path


def _stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str = "Stop", **extra) -> dict:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(hook, "apply_title", lambda v, cwd, **kw: {"updated": False, "reason": "x"})
    return hook.handle({"session_id": V4_SID, "cwd": str(tmp_path), **extra}, event)["snapshot"]


def test_stop_whose_session_id_differs_from_its_transcript_thread_prices_that_transcript(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rollout = _astra_rollout(tmp_path, V7_THREAD)
    shown = _stop(tmp_path, monkeypatch, transcript_path=str(rollout))
    # 100k uncached input at $8, 100k cached at $0.40 and 10k output at $40 per 1M tokens.
    assert shown["usd"] == pytest.approx(100_000 * 8 / 1e6 + 100_000 * 0.4 / 1e6 + 10_000 * 40 / 1e6)
    assert shown["priced_events"] == 1 and shown["model"] == "gpt-6.3-astra" and shown["effort"] == "medium"
    assert shown["context_percent"] is not None and "missing_inputs" not in shown
    assert shown["thread_id"] == V7_THREAD
    later = _stop(tmp_path, monkeypatch, hook.WORKFLOW_PROGRESS)
    assert later["usd"] == shown["usd"] and later["context_percent"] == shown["context_percent"]
    assert later["model"] == "gpt-6.3-astra"
    plain = _stop(tmp_path, monkeypatch)
    assert plain["usd"] == shown["usd"] and "missing_inputs" not in plain


def test_a_subagent_transcript_is_never_the_sessions_own_usage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    child = _astra_rollout(tmp_path, V7_THREAD, parent="01a1b63c-040a-76f2-a9b9-929d9a0d0001")
    for key in ("transcript_path", "agent_transcript_path"):
        (tmp_path / key).mkdir()
        shown = _stop(tmp_path / key, monkeypatch, **{key: str(child)})
        assert shown["priced_events"] == 0 and shown["usd"] == 0.0
        assert any(V7_THREAD in reason for reason in shown["missing_inputs"])
