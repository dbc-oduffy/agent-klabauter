from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.codex_status.model import empty, ingest, summary
from coordinator_core.codex_status.collect import advance, discover
from coordinator_core.codex_status.render import render, registered_alias
from coordinator_core.usage.price_table import estimate_usd, RATE_PROVENANCE

ROOT = "01a1b63c-040a-76f2-a9b9-929d9a0d0098"
CHILD = "01a1b63c-040a-76f2-a9b9-929d9a0d0099"


def metadata(sid, parent=None):
    return {"type": "session_meta", "payload": {"id": sid, "parent_thread_id": parent}}


def context(turn, model="gpt-6.1-sol"):
    return {"type": "turn_context", "payload": {"turn_id": turn, "model": model, "effort": "medium"}}


def usage(inp, cached, output, turn_total=None):
    count = {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": output, "total_tokens": inp + output}
    return {"type": "event_msg", "payload": {"type": "token_count", "info": {
        "last_token_usage": count, "total_token_usage": turn_total or count, "model_context_window": 475000}}}


def write(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_copied_fork_history_is_charged_once_and_explicit_children_count(tmp_path):
    parent = tmp_path / "root.jsonl"
    child = tmp_path / "child.jsonl"
    prefix = [metadata(ROOT), context("root-turn"), usage(1000, 500, 100)]
    write(parent, prefix)
    write(child, [metadata(CHILD, ROOT), *prefix, context("child-turn"), usage(200, 100, 20)])
    state = empty(ROOT)
    advance(state, [parent, child])
    value = summary(state)
    assert value["usd"] == pytest.approx(.00246)
    assert value["threads"] == 2
    assert value["priced_events"] == 2
    advance(state, [parent, child])
    assert summary(state)["usd"] == pytest.approx(.00246)


def test_native_and_rollout_notifications_deduplicate_without_double_reasoning():
    state, source = empty(ROOT), {}
    for event in [metadata(ROOT), context("turn"), usage(1000, 500, 100)]:
        ingest(state, event, source)
    ingest(state, {"method": "thread/tokenUsage/updated", "params": {"threadId": ROOT, "turnId": "turn", "tokenUsage": {
        "last": {"inputTokens": 1000, "cachedInputTokens": 500, "outputTokens": 100, "reasoningOutputTokens": 80, "totalTokens": 1100},
        "total": {"inputTokens": 1000, "cachedInputTokens": 500, "outputTokens": 100, "totalTokens": 1100}, "modelContextWindow": 475000}}}, {})
    assert summary(state)["priced_events"] == 1
    assert summary(state)["usd"] == pytest.approx(.00205)


def test_compaction_preserves_lifetime_spend_and_clears_stale_context():
    state, source = empty(ROOT), {}
    for event in [metadata(ROOT), context("turn"), usage(300000, 100000, 10000)]:
        ingest(state, event, source)
    value = summary(state)
    assert value["usd"] == pytest.approx(.97)
    assert value["remaining_percent"] == pytest.approx(100 * (1 - 310000 / 475000))
    ingest(state, {"type": "compacted", "payload": {}}, source)
    assert summary(state)["remaining_percent"] is None
    assert summary(state)["usd"] == pytest.approx(.97)


def test_workflow_canonical_usage_and_unpriced_models_remain_visible():
    state = empty(ROOT)
    record = {"type": "coordinator_usage", "payload": {"session_id": CHILD, "parent_session_id": ROOT,
        "request_id": "actual-request", "provider": "codex", "model": "gpt-6.1-sol",
        "usage_format": "coordinator-canonical-v1", "usage": {"input_tokens": 500, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 0, "output_tokens": 100}}}
    ingest(state, record, {})
    ingest(state, record, {})
    assert summary(state)["usd"] == pytest.approx(.00205)
    record["payload"].update(request_id="unpriced", model="unknown-provider-model")
    ingest(state, record, {})
    value = summary(state)
    assert value["unpriced_events"] == 1
    line = render(value)
    assert "~$0.00" in line.split(" · ") and "coverage incomplete" not in line


def test_partial_json_lines_and_bounded_progress(tmp_path):
    path = tmp_path / "root.jsonl"
    write(path, [metadata(ROOT), context("turn")])
    partial = json.dumps(usage(1000, 500, 100))
    with path.open("a") as handle:
        handle.write(partial[:20])
    state = empty(ROOT)
    advance(state, [path], byte_budget=2048)
    assert not state["backlog_complete"]
    assert summary(state)["priced_events"] == 0
    with path.open("a") as handle:
        handle.write(partial[20:] + "\n")
    advance(state, [path], byte_budget=2048)
    assert summary(state)["priced_events"] == 1
    assert state["backlog_complete"]


def test_unknown_route_and_prices_never_render_confident_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    peers = tmp_path / "unimatrix" / "peers.json"
    peers.parent.mkdir()
    (peers.parent / "router").mkdir()
    (peers.parent / "router" / "footer-routes.json").write_text(json.dumps({"codex": {ROOT: "actual-route"}}))
    assert registered_alias(ROOT) == "actual-route"
    assert registered_alias(CHILD) is None
    text = render(summary(empty(ROOT)))
    assert text.split(" · ")[:5] == ["model not yet observed", "unknown", "unknown", "unknown", "wf idle"]
    assert "0.00" not in text
    assert "route?" not in text and "context?" not in text and "~$?" not in text
    assert render({"remaining_percent": 80, "alias": "a"}).count("unknown") >= 2 and "ctx" not in render({"remaining_percent": 80})
    assert "40% ctx" in render({"context_percent": 40, "context_percent_basis": "compaction"})
    assert "40% win" in render({"context_percent": 40, "context_percent_basis": "window"})
    assert "ctx left" not in render({"context_percent": 40})


def test_discovery_joins_parent_identity_not_same_repository(tmp_path):
    write(tmp_path / "rollout-root.jsonl", [metadata(ROOT)])
    write(tmp_path / "rollout-child.jsonl", [metadata(CHILD, ROOT)])
    write(tmp_path / "rollout-neighbor.jsonl", [metadata("different-thread")])
    paths, complete = discover(tmp_path, ROOT)
    assert complete
    assert {p.name for p in paths} == {"rollout-root.jsonl", "rollout-child.jsonl"}


def test_current_first_party_prices_include_cache_long_context_and_speed():
    assert estimate_usd("gpt-6.1-sol", {"input_tokens": 1000, "cache_read_input_tokens": 1000}) == pytest.approx(.0021)
    assert estimate_usd("gpt-6.1-sol", {"input_tokens": 300000, "output_tokens": 10000}, "fast") == pytest.approx(2.7)
    assert estimate_usd("gpt-6-astra-law", {"input_tokens": 1000}) is None
    assert estimate_usd("gpt-6.1-sol", {"input_tokens": 1000}, "unknown-tier") is None
    assert RATE_PROVENANCE["gpt-6.1-sol"]["verified_at"] == "2026-11-07"
    assert RATE_PROVENANCE["gpt-6.1-sol"]["effective_from"] is None


def test_installed_snapshot_door_has_schema_and_retains_observation_time(tmp_path, monkeypatch):
    from coordinator_core.ops.codex_status import snapshot as operation
    from coordinator_core.contract.op_contract import build_contract
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    path = tmp_path / "root.jsonl"
    observed = usage(1000, 500, 100)
    observed["timestamp"] = "2026-11-07T13:39:09Z"
    write(path, [metadata(ROOT), context("turn"), observed])
    result = operation({"session_id": ROOT, "rollouts": [str(path)]})
    assert result["usd"] == pytest.approx(.00205)
    assert result["backlog_complete"]
    assert result["captured_at"] == 1794058749
    assert build_contract("codex_status.snapshot").params_schema["properties"]["byte_budget"]["maximum"] == 4194304
    again = operation({"session_id": ROOT, "rollouts": [str(path)]})
    assert again["usd"] == result["usd"] and again["priced_events"] == 1


def test_rotating_source_preserves_old_spend_and_consumes_new_usage(tmp_path):
    path = tmp_path / "root.jsonl"
    write(path, [metadata(ROOT), context("first"), usage(1000, 500, 100), {"type": "response_item", "payload": "x" * 512}])
    state = empty(ROOT)
    advance(state, [path])
    write(path, [metadata(ROOT), context("second"), usage(200, 100, 20)])
    advance(state, [path])
    assert summary(state)["usd"] == pytest.approx(.00246)
    assert state["backlog_complete"]
    assert any("rotated or truncated" in message for message in state["warnings"])


def test_unknown_model_only_never_renders_zero_priced_usage():
    state, source = empty(ROOT), {}
    for event in [metadata(ROOT), context("turn", "unknown-model"), usage(1000, 500, 100)]:
        ingest(state, event, source)
    value = summary(state)
    assert value["unpriced_events"] == 1 and value["priced_events"] == 0
    shown = render(value)
    assert shown.split(" · ")[:4] == ["unknown-model", "medium", "unknown", "unknown"]
    assert "~$" not in shown


def test_canonical_native_overlap_needs_an_actual_request_join():
    state, source = empty(ROOT), {}
    for event in [metadata(ROOT), context("turn"), usage(1000, 500, 100)]:
        ingest(state, event, source)
    record = {"type": "coordinator_usage", "payload": {"session_id": ROOT, "request_id": "execution-id",
        "provider": "codex", "model": "gpt-6.1-sol", "usage_format": "coordinator-canonical-v1",
        "usage": {"input_tokens": 500, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 0, "output_tokens": 100}}}
    ingest(state, record, {})
    assert summary(state)["usd"] == pytest.approx(.00205)  # Never add potentially overlapping recorders.
    assert any("overlap" in warning for warning in summary(state)["warnings"])
    joined = empty(ROOT)
    owner = {}
    for event in [metadata(ROOT), context("turn"), usage(1000, 500, 100)]:
        ingest(joined, event, owner)
    record["payload"].update(native_turn_id="turn", native_total_usage={"input_tokens": 1000,
        "cached_input_tokens": 500, "output_tokens": 100, "total_tokens": 1100})
    ingest(joined, record, {})
    assert summary(joined)["priced_events"] == 1
    assert not any("overlap" in warning for warning in summary(joined)["warnings"])


def test_historical_rollout_prices_its_model_without_overwriting_fresh_native_display():
    state = empty(ROOT)
    ingest(state, {"timestamp": "2026-11-07T22:00:00Z", "method": "thread/started", "params": {"thread": {
        "id": ROOT, "model": "gpt-6-astra", "reasoningEffort": "high"}}}, {})
    raw = usage(1000, 500, 100)["payload"]["info"]
    ingest(state, {"timestamp": "2026-11-07T22:01:00Z", "method": "thread/tokenUsage/updated", "params": {
        "threadId": ROOT, "turnId": "new", "tokenUsage": {**raw, "model_context_window": 100000}}}, {})
    source = {}
    old_context = context("old")
    old_context["timestamp"] = "2026-11-07T13:00:00Z"
    old_usage = usage(1000, 500, 100)
    old_usage["timestamp"] = "2026-11-07T13:01:00Z"
    for event in (metadata(ROOT), old_context, old_usage):
        ingest(state, event, source)
    value = summary(state)
    assert value["usd"] == pytest.approx(.0105 + .00205)
    assert value["model"] == "gpt-6-astra" and value["effort"] == "high"
    assert value["remaining_percent"] == pytest.approx(98.9)
    assert set(value["rate_provenance"]) == {"gpt-6-astra", "gpt-6.1-sol"}


def test_canonical_alias_preference_still_requires_actual_transport_projection(tmp_path, monkeypatch):
    from coordinator_core.session import host_session_registry
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    peers = tmp_path / "unimatrix" / "peers.json"
    peers.parent.mkdir()
    peers.write_text(json.dumps({"peers": [{"name": name, "vendor": "codex", "target": ROOT}
                                           for name in ("legacy-route", "canonical-route")]}))
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid: {"session_id": sid, "address_version": 1, "name": "canonical-route"})
    assert registered_alias(ROOT) is None
    (peers.parent / "router").mkdir()
    route_file = peers.parent / "router" / "footer-routes.json"
    route_file.write_text(json.dumps({"codex": {ROOT: "canonical-route"}}))
    assert registered_alias(ROOT) == "canonical-route"
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid: {"session_id": sid, "address_version": 1, "name": "not-projected"})
    assert registered_alias(ROOT) == "canonical-route"
    route_file.write_text("{}")
    assert registered_alias(ROOT) is None


def _snapshot_with_config(tmp_path, monkeypatch, config):
    from coordinator_core.codex_status.__main__ import snapshot
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    (tmp_path / "codex").mkdir()
    if config is not None:
        (tmp_path / "codex" / "config.toml").write_text(config, encoding="utf-8")
    path = tmp_path / "root.jsonl"
    write(path, [metadata(ROOT), context("turn"), usage(1000, 500, 100)])
    return snapshot({"session_id": ROOT, "rollouts": [str(path)]})


def test_snapshot_renders_used_toward_compaction_from_configured_auto_compact_limit(tmp_path, monkeypatch):
    value = _snapshot_with_config(tmp_path, monkeypatch, "model_auto_compact_token_limit = 380000\n")
    assert value["context_percent_basis"] == "compaction"
    assert value["context_percent"] == pytest.approx((100 - value["remaining_percent"]) / (100 * 380000 / value["context_window"]) * 100)
    assert "380000" in value["context_basis"]
    assert " ctx · " in value["text"] and "ctx left" not in value["text"]


def test_snapshot_at_three_quarters_of_the_limit_renders_75_ctx(tmp_path, monkeypatch):
    from coordinator_core.codex_status.__main__ import snapshot
    _snapshot_with_config(tmp_path, monkeypatch, "model_auto_compact_token_limit = 800\n")
    path = tmp_path / "root.jsonl"
    observed = usage(500, 0, 100)
    observed["payload"]["info"]["model_context_window"] = 1000
    write(path, [metadata(ROOT), context("turn"), observed])
    value = snapshot({"session_id": ROOT, "rollouts": [str(path)]})
    assert value["auto_compact_token_limit"] == 800
    assert value["context_percent"] == pytest.approx(75)
    assert "75% ctx" in value["text"]


@pytest.mark.parametrize("config", [None, "model = 'x'\n", "model_auto_compact_token_limit = 0\n",
                                    "model_auto_compact_token_limit = 'big'\n", "= not toml ["])
def test_snapshot_without_a_usable_limit_renders_window_percent(tmp_path, monkeypatch, config):
    value = _snapshot_with_config(tmp_path, monkeypatch, config)
    assert value["context_percent_basis"] == "window" and "configured" not in value["context_basis"]
    assert value["context_percent"] == pytest.approx(100 - value["remaining_percent"])
    assert " win · " in value["text"] and " ctx" not in value["text"]


def test_snapshot_uses_selected_profile_limit(tmp_path, monkeypatch):
    value = _snapshot_with_config(tmp_path, monkeypatch,
        "profile = 'work'\nmodel_auto_compact_token_limit = 100000\n"
        "[profiles.work]\nmodel_auto_compact_token_limit = 380000\n")
    assert value["auto_compact_token_limit"] == 380000


@pytest.mark.parametrize("global_scope,profile_scope,observed_scope,known", [
    ("total", None, None, True),
    ("body_after_prefix", None, None, False),
    ("total", "body_after_prefix", None, False),
    ("body_after_prefix", "total", None, True),
    ("total", "total", "body_after_prefix", False),
    ("body_after_prefix", "body_after_prefix", "total", True),
])
def test_footer_uses_matching_compaction_scope(tmp_path, monkeypatch, global_scope, profile_scope,
                                              observed_scope, known):
    from coordinator_core.codex_status.__main__ import snapshot
    config = (f'profile = "work"\nmodel_auto_compact_token_limit = 380000\n'
              f'model_auto_compact_token_limit_scope = "{global_scope}"\n[profiles.work]\n')
    if profile_scope:
        config += f'model_auto_compact_token_limit_scope = "{profile_scope}"\n'
    value = _snapshot_with_config(tmp_path, monkeypatch, config)
    if observed_scope:
        turn = context("scoped")
        turn["payload"]["model_auto_compact_token_limit_scope"] = observed_scope
        path = tmp_path / "root.jsonl"
        with path.open("a") as out:
            for event in (turn, usage(1000, 500, 100)):
                out.write(json.dumps(event) + "\n")
        value = snapshot({"session_id": ROOT, "rollouts": [str(path)]})
    assert (value["context_percent_basis"] == "compaction") is known
    assert (" ctx" if known else " win") in value["text"]


def test_observed_session_limit_overrides_ambient_config(tmp_path, monkeypatch):
    from coordinator_core.codex_status.__main__ import snapshot
    _snapshot_with_config(tmp_path, monkeypatch, "model_auto_compact_token_limit = 100000\n")
    path = tmp_path / "root.jsonl"
    current = context("observed")
    current["payload"]["model_auto_compact_token_limit"] = 380000
    with path.open('a') as out:
        out.write(''.join(json.dumps(e) + '\n' for e in [current, usage(1000, 500, 100)]))
    value = snapshot({"session_id": ROOT, "rollouts": [str(path)]})
    assert value["auto_compact_token_limit"] == 380000
    assert value["context_percent_basis"] == "compaction"
    assert "observed" in value["context_basis"]


def test_configured_limit_without_usage_stays_unknown(tmp_path, monkeypatch):
    from coordinator_core.codex_status.__main__ import snapshot
    _snapshot_with_config(tmp_path, monkeypatch, "model_auto_compact_token_limit = 380000\n")
    other = "01a1b63c-040a-76f2-a9b9-929d9a0d0100"
    value = snapshot({"session_id": other})
    assert "context_percent" not in value and "ctx" not in value["text"] and "win" not in value["text"]


@pytest.mark.parametrize('version,expected', [('0.171.0', True), ('other', False)])
def test_inherited_model_limit_requires_matching_runtime_version(tmp_path, monkeypatch, version, expected):
    from coordinator_core.codex_status.__main__ import snapshot
    _snapshot_with_config(tmp_path, monkeypatch, "model = 'gpt-6.1-sol'\n")
    catalog = {'client_version': version, 'models': [
        {'slug': 'gpt-6.1-sol', 'auto_compact_token_limit': 380000}]}
    (tmp_path / 'codex' / 'models_cache.json').write_text(json.dumps(catalog))
    path = tmp_path / 'runtime.jsonl'
    meta = metadata(ROOT)
    meta['payload']['cli_version'] = '0.171.0'
    write(path, [meta, context('runtime'), usage(1000, 500, 100)])
    value = snapshot({'session_id': ROOT, 'rollouts': [str(path)]})
    assert (value['context_percent_basis'] == 'compaction') == expected
    if expected:
        assert 'runtime model default' in value['context_basis']


@pytest.mark.parametrize('configured,raw,expected', [(None, 272000, 244800),
    (200000, 272000, 200000), (300000, 272000, 244800), (None, 100000, 90000)])
def test_runtime_raw_window_compaction_and_overrides(tmp_path, monkeypatch, configured, raw, expected):
    from coordinator_core.codex_status.__main__ import snapshot
    _snapshot_with_config(tmp_path, monkeypatch, 'model = "gpt-6-luna"\n')
    catalog = {'client_version': '0.171.0', 'models': [{'slug': 'gpt-6.2-astra',
        'context_window': 272000, 'effective_context_window_percent': 95}]}
    (tmp_path / 'codex' / 'models_cache.json').write_text(json.dumps(catalog))
    meta = metadata(ROOT)
    meta['payload']['cli_version'] = '0.171.0'
    turn = context('astra', 'gpt-6.2-astra')
    turn['payload']['model_context_window'] = raw
    if configured is not None:
        turn['payload']['model_auto_compact_token_limit'] = configured
    observed = usage(1000, 500, 100)
    observed['payload']['info']['model_context_window'] = raw * 95 // 100
    path = tmp_path / 'astra.jsonl'
    write(path, [meta, turn, observed])
    result = snapshot({'session_id': ROOT, 'rollouts': [str(path)]})
    assert result['auto_compact_token_limit'] == expected
    assert result['context_percent'] == pytest.approx(100 * 1100 / expected)
    assert result['model'] == 'gpt-6.2-astra'


@pytest.mark.parametrize('version,model', [('0.172.0', 'gpt-6.2-astra'), ('0.171.0', 'absent')])
def test_raw_window_fallback_requires_version_and_observed_model(tmp_path, monkeypatch, version, model):
    from coordinator_core.codex_status.__main__ import _auto_compact_limit
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    (tmp_path / 'models_cache.json').write_text(json.dumps({'client_version': version,
        'models': [{'slug': 'gpt-6.2-astra', 'context_window': 272000,
                    'effective_context_window_percent': 95}]}))
    assert _auto_compact_limit({'model': model, 'cli_version': version}) == (None, None)


@pytest.mark.parametrize('catalog', [None, '{invalid', '{}'])
@pytest.mark.parametrize('version,model,configured,expected', [
    ('0.171.0', 'gpt-6.2-astra', None, 244800),
    ('0.171.0', 'gpt-6.2-astra', 200000, 200000),
    ('0.171.0', 'gpt-6.2-astra', 300000, 244800),
    ('0.172.0', 'gpt-6.2-astra', None, None),
    ('0.171.0', None, None, None),
    ('0.171.0', 'unknown', None, None),
])
def test_observed_raw_window_resolves_without_catalog(tmp_path, monkeypatch, catalog, version, model, configured, expected):
    from coordinator_core.codex_status.__main__ import snapshot
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(tmp_path / 'settings'))
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    home = tmp_path / 'codex'
    home.mkdir()
    if catalog is not None:
        (home / 'models_cache.json').write_text(catalog)
    meta = metadata(ROOT)
    meta['payload']['cli_version'] = version
    turn = context('observed-raw', model)
    turn['payload']['model_context_window'] = 272000
    if configured is not None:
        turn['payload']['model_auto_compact_token_limit'] = configured
    observed = usage(1000, 500, 100)
    observed['payload']['info']['model_context_window'] = 258400
    path = tmp_path / 'raw.jsonl'
    write(path, [meta, turn, observed])
    value = snapshot({'session_id': ROOT, 'rollouts': [str(path)]})
    assert value.get('auto_compact_token_limit') == expected
    if expected is not None:
        assert value['context_percent'] == pytest.approx(100 * 1100 / expected)
        assert value['context_percent_basis'] == 'compaction'
        assert 'observed raw context window' in value['context_basis']
    else:
        assert value['context_percent_basis'] == 'window'


@pytest.mark.parametrize("response,events,expected", [
    ("resp_prewarm", 2, .000976),
    ("resp_generation", 1, .000888),
    ("broker:1", 2, .000888),
])
@pytest.mark.parametrize("journal_first", [True, False])
def test_provider_response_overlap(response, events, expected, journal_first):
    snapshot = usage(101, 0, 2)
    identity = {"type": "token_usage_record", "payload": {
        "thread_id": ROOT, "turn_id": "turn", "response_id": "resp_generation",
        "thread_token_usage": snapshot["payload"]["info"]["total_token_usage"],
    }}
    journal = {"type": "coordinator_usage", "payload": {
        "session_id": ROOT, "request_id": response, "provider": "codex",
        "model": "gpt-6.2-astra", "usage_format": "coordinator-canonical-v1",
        "usage": {"input_tokens": 11, "output_tokens": 0,
                  "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
    }}
    state, source = empty(ROOT), {}
    rollout = [metadata(ROOT), context("turn", "gpt-6.2-astra"), snapshot, identity]
    for event in ([journal] + rollout if journal_first else rollout + [journal]):
        ingest(state, event, source)
    result = summary(state)
    assert result["usd"] == pytest.approx(expected)
    assert result["priced_events"] == events
    assert any("overlap" in warning for warning in result["warnings"]) == (response == "broker:1")


def test_render_omits_only_the_fields_the_native_footer_shows_and_marks_the_workflow():
    base = {"alias": "a", "model": "m", "effort": "e", "usd": 1.0, "priced_events": 1, "backlog_complete": True,
            "coverage": {"subagents": True}}
    assert render(base).split(" · ") == ["a", "m", "e", "unknown", "~$1.00", "wf idle"]
    run = {"run_id": "0123456789", "stage": "build", "terminal_outcome": None}
    from coordinator_core.codex_status.hook import status_title

    title = status_title({**base, "context_percent": 60, "workflow": run})
    assert title.split(" · ") == ["a", "m", "e", "▰▰▰▱▱ 60% ctx", "~$1.00", "wf 0123456789 build"]
    assert render(base).startswith("a · m · e · ")
    assert len(title.splitlines()) == 1
    assert "wf 0123456789 halted" in render({**base, "workflow": {**run, "terminal_outcome": "halted"}})
    assert "wf " not in render({**base, "workflow": {"stage": "build"}})


RUN = {"run_id": "run-2026-12-03-abcdef", "stage": "review", "terminal_outcome": None,
       "next_action": "coordinator-invoke workflow.fire_wait '{\"fire_id\":\"f1\"}'", "freshness": "live"}


def test_footer_renders_next_action_stale_and_terminal_outcome():
    from coordinator_core.tui_status.fields import footer

    assert footer(RUN) == f"wf run-2026-12-03-abcdef review -> {RUN['next_action']}"
    assert footer(RUN, compact=True) == "wf review"
    assert footer({**RUN, "freshness": "stale"}) == "wf run-2026-12-03-abcdef review -> stale"
    assert footer({**RUN, "next_action": None}) == "wf run-2026-12-03-abcdef review"
    assert footer({"run_id": "r", "stage": "build"}) == "wf r build"
    done = {**RUN, "stage": "landed", "terminal_outcome": "landed", "freshness": "terminal"}
    assert footer(done) == "wf run-2026-12-03-abcdef landed"
    failed = {**done, "terminal_outcome": "failed", "exit_code": 1}
    assert footer(failed) == "wf run-2026-12-03-abcdef failed exit 1"
    assert footer(RUN, tail=False) == "wf run-2026-12-03-abcdef review"


def test_title_keeps_run_id_and_stage_when_the_tail_does_not_fit(monkeypatch):
    from coordinator_core.codex_status.hook import status_title

    value = {"alias": "a", "context_percent": 60, "usd": 1.0, "priced_events": 1,
             "backlog_complete": True, "coverage": {"subagents": True}, "workflow": RUN}
    base = "a · ▰▰▰▱▱ 60% ctx · ~$1.00"
    for columns in ("300", "10"):
        monkeypatch.setenv("COLUMNS", columns)
        shown = status_title(value)
        assert shown.startswith("a · ") and shown.endswith(" · ▰▰▰▱▱ 60% ctx · ~$1.00 · wf run-2026…abcdef review")
        assert render(value).endswith(
            f" · ▰▰▰▱▱ 60% ctx · ~$1.00 · wf run-2026-12-03-abcdef review -> {RUN['next_action']}")


REAL_IDS = ("ask-20261203T212859-001d69", "ask-20261203T161019-08a3dc")
NATIVE_TITLE_COLUMNS = 80  # The tracked hook's status_title budget.


def test_run_label_keeps_the_distinguishing_tail_for_the_two_real_run_ids(monkeypatch):
    from coordinator_core.codex_status.hook import status_title
    from coordinator_core.tui_status.fields import footer, run_label

    assert [run_label(r) for r in REAL_IDS] == ["ask-001d69", "ask-08a3dc"]
    assert run_label("r1") == "r1"
    shown = set()
    for run_id in REAL_IDS:
        run = {"run_id": run_id, "stage": "halted", "terminal_outcome": "failed", "freshness": "terminal"}
        assert footer(run, compact=True, label=True) == f"wf {run_label(run_id)} failed"
        assert footer(run, compact=True) == "wf failed"
        value = {"alias": "a", "context_percent": 60, "usd": 1.0, "priced_events": 1,
                 "backlog_complete": True, "coverage": {"subagents": True}, "workflow": run}
        title = status_title({**value, "model": "gpt-6.1-sol", "effort": "high"})
        assert title == f"a · gpt-6.1-sol · high · ▰▰▰▱▱ 60% ctx · ~$1.00 · wf {run_label(run_id)} failed"
        assert len(title.split(" · ")[5]) <= 80 - len("a · gpt-6.1-sol · high · ▰▰▰▱▱ 60% ctx · ~$1.00 · ")
        shown.add(title)
    assert len(shown) == 2


@pytest.mark.parametrize("columns", (80, 120))
def test_title_replay_keeps_the_run_tail_and_outcome_under_the_native_crop(columns):
    from coordinator_core.codex_status.hook import status_title

    run = {"run_id": "ask-20261203T212859-001d69", "stage": "halted", "terminal_outcome": "failed",
           "freshness": "terminal", "next_action": "workflow.fire_wait"}
    value = {"alias": "unimatrix-one-codex-session", "context_percent": 42, "usd": 1.5, "priced_events": 1,
             "backlog_complete": True, "coverage": {"subagents": True}, "workflow": run,
             "model": "gpt-6.1-sol", "effort": "high"}
    cropped = status_title(value)[:columns]
    assert "ask-001d69" in cropped and "failed" in cropped
    assert "ask-20261203T212859" not in cropped
    assert "ask-20261203T212859-001d69" in render(value)


@pytest.mark.parametrize("columns", (80, 120))
def test_concurrent_asks_stay_distinct_with_the_model_on_the_line_at_80_and_120(columns):
    from coordinator_core.codex_status.hook import status_title

    runs = [{"run_id": f"ask-20261204T104052-3df0f{n}", "stage": "review", "terminal_outcome": None,
             "freshness": "live", "next_action": "workflow.fire_wait"} for n in (2, 3)]
    rows = [status_title({"alias": "desktop-codex-fixture-local-0032", "context_percent": 42, "usd": 1.5,
                          "priced_events": 1, "backlog_complete": True, "coverage": {"subagents": True},
                          "workflow": run, "model": "gpt-6.2-sol", "effort": "medium",
                          "native_footer_items": ["thread-name", "model-with-reasoning"]})[:columns]
            for run in runs]
    assert rows[0] != rows[1]
    assert all("review" in row and f"ask-3df0f{n}" in row for row, n in zip(rows, (2, 3)))


@pytest.mark.parametrize(("alias", "context_pct", "usd", "context", "cost", "holder"), [
    ("agent-klabauter-codex-machine-a-186", 26.56, 22.2259, "27% win", "~$22.23", False),
    ("player-preview-codex-machine-a-188", 28.47, 3.3332, "28% win", "~$3.33", True),
])
def test_native_label_keeps_recorded_identity_and_partial_usage(alias, context_pct, usd, context, cost, holder):
    value = {"alias": alias, "model": "gpt-6.2-sol", "effort": "medium",
             "context_percent": context_pct, "context_percent_basis": "window", "usd": usd,
             "priced_events": 1, "backlog_complete": True, "coverage": {"subagents": False},
             "group_em_holder": holder}

    assert render(value, label=True, columns=NATIVE_TITLE_COLUMNS) == (
        f"{alias} · gpt-6.2-sol · medium · {context} · {cost}"
    )
    assert f"{cost} · wf idle" in render(value)
    absent = render({**value, "context_percent": None, "priced_events": 0},
                    label=True, columns=NATIVE_TITLE_COLUMNS)
    assert "unknown · unknown" in absent and "~$" not in absent


@pytest.mark.parametrize("alias", (
    "sample-app-git-codex-machine-a-184", "sample-long-repo-nam-codex-machine-a-238",
    "sample-plugin-addon-codex-gipsy-40", "n" * 78))
@pytest.mark.parametrize("context_pct", (None, 61.0))
@pytest.mark.parametrize("run", (None, {"run_id": "ask-20261214T011932-123abc", "stage": "review"}))
def test_native_title_never_shortens_the_session_name(alias, context_pct, run):
    from coordinator_core.tui_status.fields import _columns

    title = render({"alias": alias, "model": "gpt-6.2-sol", "effort": "medium", "context_percent": context_pct,
                    "context_percent_basis": "window", "usd": 123.93, "priced_events": 1, "backlog_complete": True,
                    "coverage": {"subagents": False}, "workflow": run},
                   label=True, columns=NATIVE_TITLE_COLUMNS)
    assert title.split(" · ")[0] == alias
    assert _columns(title) <= NATIVE_TITLE_COLUMNS
    if len(alias) < 50:
        assert title.startswith(f"{alias} · gpt-6.2-sol · medium")


def test_reference_model_equals_the_shared_reference():
    from coordinator_core.codex_status.render import reference_model
    from coordinator_core.tui_status.model import REFERENCE

    assert reference_model() == REFERENCE


def test_session_status_carries_next_action_and_freshness_and_reads_old_rows(tmp_path):
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun
    from coordinator_core.tui_status import session_status as status

    owner = status.SessionOwner(ROOT, "gen-1")
    store = status.SessionStatusStore(tmp_path, resolve_owner=lambda sid: owner)
    run = SessionRun("r1", "review", next_action="do-it", freshness="stale")
    store.publish(owner, run=run)
    assert store.read(ROOT).run == run
    path = store._path(owner)
    row = json.loads(path.read_bytes())
    for key in ("next_action", "freshness"):
        del row["run"][key]
    path.write_bytes(json.dumps(row).encode())
    old = store.read(ROOT).run
    assert (old.next_action, old.freshness, old.stage) == (None, None, "review")


def test_native_title_places_the_workflow_token_ahead_of_model_and_effort_without_a_width_read(monkeypatch):
    from coordinator_core.codex_status.hook import status_title

    monkeypatch.setenv("COLUMNS", "20")
    value = {"alias": "codex-short", "context_percent": 60, "remaining_percent": 68,
             "auto_compact_token_limit": 800, "context_window": 1000, "usd": 1.0, "priced_events": 1,
             "backlog_complete": True, "model": "gpt-long-model-name", "effort": "high",
             "workflow": {"run_id": "r1", "stage": "build"}}
    assert status_title(value) == "codex-short · gpt-long-model-name · high · ▰▰▰▱▱ 60% ctx · ~$1.00 · wf r1 build"


def test_snapshot_reads_back_the_owned_fire_through_current_workflow(tmp_path, monkeypatch):
    from coordinator_core.codex_status import hook

    run = {"run_id": "ask-20261204T004806-7acd3b", "stage": "review", "terminal_outcome": None,
           "fire_id": "f-77", "exit_code": None, "next_action": "wait", "freshness": "live"}
    seen = []
    monkeypatch.setattr(hook, "current_workflow", lambda sid: seen.append(sid) or run)
    value = _snapshot_with_config(tmp_path, monkeypatch, None)
    assert seen == [ROOT] and value["workflow"] == run
    assert value["cache_path"].startswith(str(tmp_path / "settings"))
    token = f"wf {run['run_id']} review -> wait"
    parts = value["text"].split(" · ")
    assert parts.index(token) == 4 and parts[0] == "gpt-6.1-sol"
    monkeypatch.setattr(hook, "current_workflow", lambda sid: None)
    (tmp_path / "second").mkdir()
    bare = _snapshot_with_config(tmp_path / "second", monkeypatch, None)
    assert bare["workflow"] is None and "wf idle" in bare["text"] and "wf ask" not in bare["text"]


def test_snapshot_tail_is_stale_for_a_stale_run_and_absent_for_a_terminal_one(tmp_path, monkeypatch):
    from coordinator_core.codex_status import hook

    base = {"run_id": "ask-20261204T004806-7acd3b", "stage": "review", "terminal_outcome": None,
            "fire_id": "f-77", "exit_code": None, "next_action": "wait", "freshness": "live"}
    for index, (override, expected) in enumerate((
            ({"freshness": "stale"}, "wf ask-20261204T004806-7acd3b review -> stale"),
            ({"terminal_outcome": "failed", "freshness": "terminal", "exit_code": 1},
             "wf ask-20261204T004806-7acd3b failed exit 1"))):
        run = {**base, **override}
        monkeypatch.setattr(hook, "current_workflow", lambda sid, run=run: run)
        root = tmp_path / str(index)
        root.mkdir()
        assert expected in _snapshot_with_config(root, monkeypatch, None)["text"].split(" · ")


def _fire_with_prior_stage(tmp_path, monkeypatch, prior_fire_id):
    from coordinator_core.ops.workflow_fire import fire

    registry = tmp_path / "fires"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: registry)
    monkeypatch.setattr(fire, "_refresh_record_state", lambda record, *a: record)
    record = {"fire_id": "f-new", "run_id": "r1", "state": "running", "backend": "codex"}
    (registry / "f-new.json").write_text(json.dumps(record), encoding="utf-8")
    stage_dir = tmp_path / "state" / "warp" / "r1"
    stage_dir.mkdir(parents=True)
    body = {"session_id": "s", "started_at": "2020-01-01T00:00:00Z", "stage": "halted",
            "last_activity_at": "2020-01-01T00:00:00Z", "steps_planned": None}
    if prior_fire_id:
        body["fire_id"] = prior_fire_id
    (stage_dir / "run-stage.json").write_text(json.dumps(body), encoding="utf-8")


@pytest.mark.parametrize("prior_fire_id", ("f-old", None))
def test_snapshot_tail_for_a_newer_fire_renders_a_wait_tail_not_a_prior_terminal_outcome(tmp_path, monkeypatch, prior_fire_id):
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun
    from coordinator_core.tui_status.fields import footer
    from coordinator_core.tui_status.session_status import _with_run_view

    _fire_with_prior_stage(tmp_path, monkeypatch, prior_fire_id)
    run = _with_run_view(tmp_path, SessionRun("r1", "running", fire_id="f-new"))
    rendered = footer({"run_id": run.run_id, "stage": run.stage, "terminal_outcome": None,
                       "next_action": run.next_action, "freshness": run.freshness})
    assert run.freshness == "live"
    assert " -> " in rendered and "workflow.fire_wait" in rendered and "halted" not in rendered
    assert "workflow.fire_status" not in rendered


def _published_run_store(tmp_path, monkeypatch, run):
    from coordinator_core.tui_status import session_status as ss

    owner = ss.SessionOwner(ROOT, "gen-1", None, tmp_path)
    store = ss.SessionStatusStore(tmp_path / "published", resolve_owner=lambda sid: owner if sid == ROOT else None)
    store.publish(owner, run=run)
    monkeypatch.setattr(ss, "SessionStatusStore", lambda: store)


def test_current_workflow_fills_the_tail_from_the_runs_own_fire_record(tmp_path, monkeypatch):
    from coordinator_core.codex_status import hook
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun

    _fire_with_prior_stage(tmp_path, monkeypatch, "f-old")
    _published_run_store(tmp_path, monkeypatch, SessionRun("r1", "running", fire_id="f-new"))
    workflow = hook.current_workflow(ROOT)
    assert workflow["run_id"] == "r1" and workflow["fire_id"] == "f-new"
    assert workflow["freshness"] == "live" and workflow["next_action"] and "halted" not in workflow["next_action"]
    (tmp_path / "snap").mkdir()
    value = _snapshot_with_config(tmp_path / "snap", monkeypatch, None)
    tokens = value["text"].split(" · ")
    assert any(part.startswith("wf r1 ") and " -> " in part for part in tokens)


def test_current_workflow_keeps_no_tail_for_a_run_without_a_fire_binding(tmp_path, monkeypatch):
    from coordinator_core.codex_status import hook
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun

    _fire_with_prior_stage(tmp_path, monkeypatch, "f-old")
    _published_run_store(tmp_path, monkeypatch, SessionRun("r1", "running"))
    workflow = hook.current_workflow(ROOT)
    assert workflow["run_id"] == "r1" and workflow["next_action"] is None and workflow["freshness"] is None


def test_same_date_asks_differ_within_eighty_columns():
    ids = ("ask-20261204T004806-7acd3b", "ask-20261204T004806-7acd3c")
    lines = [render({"alias": "peer", "context_percent": 60, "usd": 1.0, "priced_events": 1,
                     "backlog_complete": True, "coverage": {"subagents": True},
                     "model": "gpt-6.1-sol", "effort": "high",
                     "workflow": {"run_id": rid, "stage": "review", "terminal_outcome": "clean"}}) for rid in ids]
    assert lines[0] != lines[1]
    assert all(len(line.split(" · ", 3)[3].split(" · ")[0]) < 40 for line in lines)
    assert all(line.index(rid) < 80 for line, rid in zip(lines, ids))


def test_refresh_on_change_returns_the_title_result_when_the_state_lock_times_out(monkeypatch, tmp_path):
    from coordinator_core.codex_status import hook
    from coordinator_core.group_em.atomic_record import LockTimeout

    def timed_out(*args, **kwargs):
        raise LockTimeout("busy")

    monkeypatch.setattr(hook, "settings_home", lambda: tmp_path)
    monkeypatch.setattr(hook, "refresh_for_transition", lambda *a, **k: {"updated": True})
    monkeypatch.setattr(hook, "holder_lock", timed_out)
    event = {"run_id": "r1", "stage": "running"}
    env = {"CODEX_SESSION_ID": "00000000-0000-0000-0000-000000000001"}
    assert hook.refresh_on_change(event, str(tmp_path), env) == {"updated": True}


def test_codex_render_styled_is_the_claude_design_bytes(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    from coordinator_core.codex_status.render import to_model
    from coordinator_core.tui_status.model import render as shared
    value = {"alias": "unimatrix-one", "context_percent": 95, "priced_events": 1, "usd": 1.5,
             "backlog_complete": True, "coverage": {"s": True}, "workflow": None, "model": "m", "effort": "high"}
    styled = render(value, styled=True, columns=120)
    assert styled == shared(to_model(value), family="claude", columns=120, styled=True)
    assert "\x1b[" in styled
    assert "\x1b[" not in render(value)


def test_codex_production_render_of_the_reference_snapshot_is_byte_identical_to_claude():
    from coordinator_core.tui_status.model import REFERENCE, render as shared
    value = {"alias": REFERENCE.name, "context_percent": REFERENCE.context_pct,
             "context_percent_basis": REFERENCE.context_basis, "usd": REFERENCE.usd, "priced_events": 1,
             "backlog_complete": True, "coverage": {"s": True}, "workflow": dict(REFERENCE.run),
             "model": REFERENCE.model, "effort": REFERENCE.effort, "extras": REFERENCE.extras}
    for columns in (None, 80, 120):
        assert render(value, styled=True, columns=columns) == shared(
            REFERENCE, family="claude", columns=columns, styled=True)
    changed = render(dict(value, model="other"), styled=True)
    assert changed != shared(REFERENCE, family="claude", styled=True)


def test_cli_prints_the_styled_line_and_keeps_the_json_text_plain(monkeypatch, capsys):
    import json as _json
    from coordinator_core.codex_status import __main__ as status_main
    from coordinator_core.codex_status.render import render as codex_render
    value = {"text": "plain"}
    monkeypatch.setattr(status_main, "snapshot", lambda params: dict(value))
    assert status_main.main([]) == 0
    assert capsys.readouterr().out.rstrip("\n") == codex_render(value, styled=True)
    assert status_main.main(["--json"]) == 0
    assert _json.loads(capsys.readouterr().out)["text"] == "plain"


def _effort_snapshot(tmp_path, monkeypatch, *, config=None, catalog_default="medium", catalog_version="0.174.0",
                     payload=None, extra=()):
    from coordinator_core.codex_status.__main__ import snapshot
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    (tmp_path / "codex").mkdir(exist_ok=True)
    if config is not None:
        (tmp_path / "codex" / "config.toml").write_text(config, encoding="utf-8")
    if catalog_default is not None:
        (tmp_path / "codex" / "models_cache.json").write_text(json.dumps({"client_version": catalog_version, "models": [
            {"slug": "gpt-6.1-sol", "default_reasoning_level": catalog_default}]}))
    meta = metadata(ROOT)
    meta["payload"]["cli_version"] = "0.174.0"
    turn = {"type": "turn_context", "payload": {"turn_id": "t", "model": "gpt-6.1-sol", **(payload or {})}}
    path = tmp_path / "root.jsonl"
    write(path, [meta, turn, usage(1000, 500, 100), *extra])
    return snapshot({"session_id": ROOT, "rollouts": [str(path)]})


def test_rollout_omits_effort_and_config_sets_it(tmp_path, monkeypatch):
    value = _effort_snapshot(tmp_path, monkeypatch, config='model_reasoning_effort = "high"\n')
    assert value["effort"] == "high" and "high" in value["text"]


def test_profile_effort_beats_top_level_config(tmp_path, monkeypatch):
    value = _effort_snapshot(tmp_path, monkeypatch, config=(
        'profile = "work"\nmodel_reasoning_effort = "low"\n[profiles.work]\nmodel_reasoning_effort = "xhigh"\n'))
    assert value["effort"] == "xhigh"


@pytest.mark.parametrize("legacy", ["", '[profiles.work]\nmodel_reasoning_effort = "medium"\n'])
def test_profile_v2_file_effort_beats_base_and_legacy_profile(tmp_path, monkeypatch, legacy):
    (tmp_path / "codex").mkdir()
    (tmp_path / "codex" / "work.config.toml").write_text('model_reasoning_effort = "high"\n', encoding="utf-8")
    value = _effort_snapshot(tmp_path, monkeypatch, config=f'profile = "work"\nmodel_reasoning_effort = "low"\n{legacy}')
    assert value["effort"] == "high"


def test_profile_v2_file_without_effort_falls_to_base_config(tmp_path, monkeypatch):
    (tmp_path / "codex").mkdir()
    (tmp_path / "codex" / "work.config.toml").write_text('model = "x"\n', encoding="utf-8")
    value = _effort_snapshot(tmp_path, monkeypatch, config='profile = "work"\nmodel_reasoning_effort = "low"\n')
    assert value["effort"] == "low"


@pytest.mark.parametrize("profile", ["work", "../work"])
def test_unresolvable_profile_leaves_effort_unknown(tmp_path, monkeypatch, profile):
    value = _effort_snapshot(tmp_path, monkeypatch, config=f'profile = "{profile}"\nmodel_reasoning_effort = "low"\n')
    assert value["effort"] is None


def test_profile_v2_file_resolves_without_a_base_config(tmp_path, monkeypatch):
    (tmp_path / "codex").mkdir()
    (tmp_path / "codex" / "work.config.toml").write_text('model_reasoning_effort = "high"\n', encoding="utf-8")
    from coordinator_core.codex_status.__main__ import _configured_effort
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    assert _configured_effort({"profile": "work", "cli_version": "0.174.0", "model": "gpt-6.1-sol"}) == "high"


@pytest.mark.parametrize("bad", ["work.config.toml", "config.toml"])
def test_malformed_config_leaves_effort_unknown(tmp_path, monkeypatch, bad):
    (tmp_path / "codex").mkdir()
    (tmp_path / "codex" / bad).write_text("model_reasoning_effort = \n", encoding="utf-8")
    config = None if bad == "config.toml" else 'profile = "work"\n'
    if config is None:
        value = _effort_snapshot(tmp_path, monkeypatch)
    else:
        value = _effort_snapshot(tmp_path, monkeypatch, config=config)
    assert value["effort"] is None


def test_per_session_effort_beats_config_and_model_default(tmp_path, monkeypatch):
    value = _effort_snapshot(tmp_path, monkeypatch, config='model_reasoning_effort = "high"\n',
                             payload={"effort": "low"})
    assert value["effort"] == "low"


def test_collaboration_mode_effort_beats_config_and_model_default(tmp_path, monkeypatch):
    mode = {"collaboration_mode": {"settings": {"reasoning_effort": "max"}}}
    value = _effort_snapshot(tmp_path, monkeypatch, config='model_reasoning_effort = "high"\n', payload=mode)
    assert value["effort"] == "max"


def test_nothing_set_resolves_the_model_default(tmp_path, monkeypatch):
    value = _effort_snapshot(tmp_path, monkeypatch, payload={"collaboration_mode": {"settings": {"reasoning_effort": None}}})
    assert value["effort"] == "medium"


@pytest.mark.parametrize("catalog_default,catalog_version", [(None, "0.174.0"), ("medium", "0.100.0")])
def test_no_matching_catalog_leaves_effort_unknown(tmp_path, monkeypatch, catalog_default, catalog_version):
    value = _effort_snapshot(tmp_path, monkeypatch, catalog_default=catalog_default, catalog_version=catalog_version)
    assert value["effort"] is None and "unknown" in value["text"].lower()


def test_subagent_activity_effort_never_sets_the_session_effort(tmp_path, monkeypatch):
    child = {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "SubAgentActivity", "reasoning_effort": "ultra"}}}
    value = _effort_snapshot(tmp_path, monkeypatch, extra=[child])
    assert value["effort"] == "medium"


def test_oversized_config_is_ignored_and_falls_to_the_model_default(tmp_path, monkeypatch):
    padding = "# " + "x" * (256 * 1024) + "\n"
    value = _effort_snapshot(tmp_path, monkeypatch, config=padding + 'model_reasoning_effort = "high"\n')
    assert value["effort"] == "medium"


def test_alias_registered_under_a_rollout_thread_id_resolves(tmp_path, monkeypatch):
    from coordinator_core.codex_status.__main__ import _snapshot_value
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    (tmp_path / "unimatrix" / "router").mkdir(parents=True)
    (tmp_path / "unimatrix" / "router" / "footer-routes.json").write_text(json.dumps({"codex": {ROOT: "thread-route"}}))
    other = "01a1b63c-040a-76f2-a9b9-929d9a0d0001"
    state = empty(other)
    ingest(state, metadata(ROOT), {})
    state["root"] = other
    assert registered_alias(other) is None
    assert registered_alias(other, ROOT) == "thread-route"
    assert _snapshot_value(state, other, tmp_path / "cache.json")["alias"] == "thread-route"
    assert _snapshot_value(empty(other), other, tmp_path / "cache.json")["alias"] is None


def test_model_falls_back_to_codex_config_when_rollout_has_none(tmp_path, monkeypatch):
    from coordinator_core.codex_status.__main__ import _snapshot_value
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    (tmp_path / "codex").mkdir()
    cache = tmp_path / "c.json"
    assert _snapshot_value(empty(ROOT), ROOT, cache)["model"] is None
    assert "model not yet observed" in _snapshot_value(empty(ROOT), ROOT, cache)["text"]
    (tmp_path / "codex" / "config.toml").write_text('model = "gpt-top"\n[profiles.work]\nmodel = "gpt-profile"\n', encoding="utf-8")
    value = _snapshot_value(empty(ROOT), ROOT, cache)
    assert value["model"] == "gpt-top" and "gpt-top" in value["text"]
    (tmp_path / "codex" / "config.toml").write_text('profile = "work"\nmodel = "gpt-top"\n[profiles.work]\nmodel = "gpt-profile"\n', encoding="utf-8")
    assert _snapshot_value(empty(ROOT), ROOT, cache)["model"] == "gpt-profile"


def test_observed_rollout_model_beats_the_config_model(tmp_path, monkeypatch):
    value = _effort_snapshot(tmp_path, monkeypatch, config='model = "gpt-config"\n')
    assert value["model"] == "gpt-6.1-sol"


def test_native_title_drops_context_before_a_long_name_model_or_effort():
    from coordinator_core.codex_status.hook import status_title

    alias = "claude-unreal-holode-codex-machine-a-238"
    value = {"alias": alias, "model": "gpt-6.3-astra", "effort": "high",
             "context_percent": 14, "context_percent_basis": "window", "usd": 37.82,
             "priced_events": 1, "backlog_complete": True, "coverage": {"subagents": False}}
    title = status_title(value)
    assert title == f"{alias} · gpt-6.3-astra · high · ~$37.82" and len(title) <= NATIVE_TITLE_COLUMNS
    short = status_title({**value, "alias": "codex-238"})
    assert short == "codex-238 · gpt-6.3-astra · high · ▰▱▱▱▱ 14% win · ~$37.82 · wf idle"


def _astra_env(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "state-home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    (tmp_path / "codex-home").mkdir(exist_ok=True)


def test_astra_usage_renders_the_recorded_tokens_times_the_table_rates(tmp_path, monkeypatch):
    from coordinator_core.codex_status.__main__ import snapshot
    _astra_env(tmp_path, monkeypatch)
    rollout = tmp_path / f"rollout-x-{ROOT}.jsonl"
    # Short prompt, Standard: 100k uncached input $8, 100k cached input $0.40, 10k output $40 per 1M tokens.
    write(rollout, [metadata(ROOT), context("t1", "gpt-6.3-astra"), usage(200_000, 100_000, 10_000)])
    value = snapshot({"session_id": ROOT, "rollouts": [str(rollout)]})
    assert value["usd"] == pytest.approx(0.8 + 0.04 + 0.4)
    assert value["text"].count("~$1.24") == 1
    assert "missing_inputs" not in value


def test_unlisted_model_id_names_itself_and_is_not_priced_as_a_neighbour(tmp_path, monkeypatch):
    from coordinator_core.codex_status.__main__ import snapshot
    _astra_env(tmp_path, monkeypatch)
    rollout = tmp_path / f"rollout-x-{ROOT}.jsonl"
    write(rollout, [metadata(ROOT), context("t1", "gpt-6.9-astra"), usage(1000, 0, 100)])
    value = snapshot({"session_id": ROOT, "rollouts": [str(rollout)]})
    assert value["priced_events"] == 0 and value["unpriced_events"] == 1
    assert value["missing_inputs"] == ["usage read but model id gpt-6.9-astra has no price in the price table"]


def test_rollout_without_a_usage_row_says_so(tmp_path, monkeypatch):
    from coordinator_core.codex_status.__main__ import snapshot
    _astra_env(tmp_path, monkeypatch)
    rollout = tmp_path / f"rollout-x-{ROOT}.jsonl"
    write(rollout, [metadata(ROOT), context("t1", "gpt-6.3-astra")])
    value = snapshot({"session_id": ROOT, "rollouts": [str(rollout)]})
    assert value["missing_inputs"] == [f"rollout read but it has no usage row yet (thread {ROOT})"]


def test_missing_rollout_names_the_sessions_directory_searched(tmp_path, monkeypatch):
    from coordinator_core.codex_status.__main__ import snapshot
    _astra_env(tmp_path, monkeypatch)
    value = snapshot({"session_id": ROOT})
    [reason] = value["missing_inputs"]
    assert reason.startswith(f"no rollout found for thread {ROOT}")
    assert str(tmp_path / "codex-home" / "sessions") in reason


def test_unrelated_rollout_stays_uncharged_and_names_its_thread(tmp_path, monkeypatch):
    from coordinator_core.codex_status.__main__ import snapshot
    _astra_env(tmp_path, monkeypatch)
    rollout = tmp_path / f"rollout-x-{CHILD}.jsonl"
    write(rollout, [metadata(CHILD), context("t1", "gpt-6.3-astra"), usage(1000, 0, 100)])
    value = snapshot({"session_id": ROOT, "rollouts": [str(rollout)]})
    assert value["priced_events"] == 0 and value["usd"] == 0.0
    assert any(f"usage found only under thread {CHILD}" in reason for reason in value["missing_inputs"])


def test_cli_prints_each_missing_input_after_the_line_and_json_carries_them(tmp_path, monkeypatch, capsys):
    from coordinator_core.codex_status import __main__ as status_main
    _astra_env(tmp_path, monkeypatch)
    assert status_main.main(["--session-id", ROOT]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and lines[1].startswith("missing: no rollout found for thread ")
    assert status_main.main(["--session-id", ROOT, "--json"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1 and json.loads(out[0])["missing_inputs"]


def test_rewind_for_repricing_and_workflow_coverage_retain_full_seen_history(tmp_path, monkeypatch):
    from coordinator_core.codex_status import model as cs_model

    rollout = tmp_path / "rollout.jsonl"
    rows = [metadata(ROOT), context("t-known", "gpt-6.1-sol"), usage(1000, 500, 100)]
    rows += [context("t-pending", "future-gpt-model"), usage(200, 100, 20, turn_total={"input_tokens": 1200, "cached_input_tokens": 600, "output_tokens": 120, "total_tokens": 1320})]
    write(rollout, rows)

    state = empty(ROOT)
    advance(state, [rollout])
    before = summary(state)
    assert before["priced_events"] == 1 and before["unpriced_events"] == 1
    first_usd = before["usd"]

    orig_family = cs_model.model_family
    orig_estimate = cs_model.estimate_usd
    monkeypatch.setattr(cs_model, "model_family", lambda m: "gpt-6.1-sol" if m == "future-gpt-model" else orig_family(m))
    monkeypatch.setattr(cs_model, "estimate_usd", lambda m, u, s=None: orig_estimate("gpt-6.1-sol" if m == "future-gpt-model" else m, u, s))

    advance(state, [rollout])
    after = summary(state)
    assert after["priced_events"] == 2 and after["unpriced_events"] == 0
    assert after["usd"] == pytest.approx(first_usd * 1.2)
