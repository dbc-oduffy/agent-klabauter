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
    assert "coverage incomplete" in render(value)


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
    peers.write_text(json.dumps({"peers": [{"name": "actual-route", "vendor": "codex", "target": ROOT}]}))
    assert registered_alias(ROOT) == "actual-route"
    assert registered_alias(CHILD) is None
    text = render(summary(empty(ROOT)))
    assert text.split(" · ")[:2] == ["unregistered", "model not yet observed"] and text.endswith("unknown") and "0.00" not in text
    assert "route?" not in text and "context?" not in text and "~$?" not in text
    assert render({"remaining_percent": 80, "alias": "a"}).count("unknown") >= 2 and "ctx" not in render({"remaining_percent": 80})
    assert "ctx" in render({"before_compact_percent": 40})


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
    assert render(value).endswith("unknown") and "~$?" not in render(value)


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
    from coordinator_core.session import external_registry
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    peers = tmp_path / "unimatrix" / "peers.json"
    peers.parent.mkdir()
    peers.write_text(json.dumps({"peers": [{"name": name, "vendor": "codex", "target": ROOT}
                                           for name in ("legacy-route", "canonical-route")]}))
    monkeypatch.setattr(external_registry, "lookup", lambda sid: {"session_id": sid, "address_version": 1, "name": "canonical-route"})
    assert registered_alias(ROOT) == "canonical-route"
    monkeypatch.setattr(external_registry, "lookup", lambda sid: {"session_id": sid, "address_version": 1, "name": "not-projected"})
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


def test_snapshot_derives_before_compact_from_configured_auto_compact_limit(tmp_path, monkeypatch):
    value = _snapshot_with_config(tmp_path, monkeypatch, "model_auto_compact_token_limit = 380000\n")
    assert value["before_compact_percent"] == pytest.approx(value["remaining_percent"] - 20)
    assert "380000" in value["context_basis"]
    assert "80% ctx" in value["text"] and value["text"].startswith("unregistered ·")  # no alias is registered here, so the first slot is the label


@pytest.mark.parametrize("config", [None, "model = 'x'\n", "model_auto_compact_token_limit = 0\n",
                                    "model_auto_compact_token_limit = 'big'\n", "= not toml ["])
def test_snapshot_without_a_usable_limit_renders_context_unknown(tmp_path, monkeypatch, config):
    value = _snapshot_with_config(tmp_path, monkeypatch, config)
    assert "before_compact_percent" not in value and "configured" not in value["context_basis"]
    assert "ctx" not in value["text"] and value["text"].count("unknown") == 1 and value["text"].startswith("unregistered ·")


def test_snapshot_uses_selected_profile_limit(tmp_path, monkeypatch):
    value = _snapshot_with_config(tmp_path, monkeypatch,
        "profile = 'work'\nmodel_auto_compact_token_limit = 100000\n"
        "[profiles.work]\nmodel_auto_compact_token_limit = 380000\n")
    assert value["before_compact_percent"] == pytest.approx(value["remaining_percent"] - 20)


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
    assert ("before_compact_percent" in value) is known
    assert ("80% ctx" if known else "unknown") in value["text"]


def test_observed_session_limit_overrides_ambient_config(tmp_path, monkeypatch):
    from coordinator_core.codex_status.__main__ import snapshot
    _snapshot_with_config(tmp_path, monkeypatch, "model_auto_compact_token_limit = 100000\n")
    path = tmp_path / "root.jsonl"
    current = context("observed")
    current["payload"]["model_auto_compact_token_limit"] = 380000
    with path.open('a') as out:
        out.write(''.join(json.dumps(e) + '\n' for e in [current, usage(1000, 500, 100)]))
    value = snapshot({"session_id": ROOT, "rollouts": [str(path)]})
    assert value["before_compact_percent"] == pytest.approx(value["remaining_percent"] - 20)
    assert "observed" in value["context_basis"]


def test_configured_limit_without_usage_stays_unknown(tmp_path, monkeypatch):
    from coordinator_core.codex_status.__main__ import snapshot
    _snapshot_with_config(tmp_path, monkeypatch, "model_auto_compact_token_limit = 380000\n")
    other = "01a1b63c-040a-76f2-a9b9-929d9a0d0100"
    value = snapshot({"session_id": other})
    assert "before_compact_percent" not in value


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
    assert ('before_compact_percent' in value) == expected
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
    assert result['before_compact_percent'] == pytest.approx(100 * (expected - 1100) / (raw * .95))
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
        assert value['before_compact_percent'] == pytest.approx(100 * (expected - 1100) / 258400)
        assert 'observed raw context window' in value['context_basis']
    else:
        assert 'before_compact_percent' not in value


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
    assert render(base).split(" · ")[:3] == ["a", "m", "e"]
    assert render({**base, "native_footer_items": ["thread-name"]}).split(" · ")[:3] == ["a", "m", "e"]
    assert render({**base, "native_footer_items": ["model"]}).split(" · ")[:2] == ["a", "e"]
    assert render({**base, "native_footer_items": ["reasoning"]}).split(" · ")[:2] == ["a", "m"]
    assert render({**base, "native_footer_items": ["model", "reasoning"]}).split(" · ")[0:2] == ["a", "unknown"]
    combined = render({**base, "native_footer_items": ["thread-name", "model-with-reasoning"]})
    assert combined == render({**base, "native_footer_items": ["model", "reasoning"]})
    assert " m " not in f" {combined} " and " e " not in f" {combined} "
    run = {"run_id": "0123456789", "stage": "build", "terminal_outcome": None}
    assert render({**base, "workflow": run}).split(" · ")[3] == "wf 0123456789 build"
    assert render({**base, "workflow": {**run, "terminal_outcome": "halted"}}).split(" · ")[3] == "wf 0123456789 halted"
    assert "wf " not in render({**base, "workflow": {"stage": "build"}})
