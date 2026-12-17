"""usage_record.defects: a bare or partial usage.json is flagged, a full one is not."""

from __future__ import annotations

from coordinator_core.usage.usage_record import TOKEN_FIELDS, defects


def _tokens() -> dict:
    return {f: 1 for f in TOKEN_FIELDS}


def _full() -> dict:
    return {
        "agents": [{"agent_id": "a1", "model": "claude-sonnet-5-5", **_tokens()}],
        "run_total": _tokens(),
    }


def test_land_stamp_is_flagged():
    found = defects({"as_of": "terminal-commit", "unsettled": []})
    assert "no agents" in found
    assert "no run_total" in found


def test_populated_record_has_no_defects():
    assert defects(_full()) == []


def test_agent_without_model_is_flagged():
    body = _full()
    del body["agents"][0]["model"]
    assert any("no model" in d for d in defects(body))


def test_agent_missing_each_token_field_is_flagged():
    for field in TOKEN_FIELDS:
        body = _full()
        del body["agents"][0][field]
        assert any(field in d for d in defects(body)), field


def test_run_total_missing_each_token_field_is_flagged():
    for field in TOKEN_FIELDS:
        body = _full()
        del body["run_total"][field]
        assert any(d == f"run_total missing {field}" for d in defects(body)), field


def test_empty_run_total_and_non_dict_body_are_flagged():
    body = _full()
    body["run_total"] = {}
    assert "no run_total" in defects(body)
    assert defects(None)  # type: ignore[arg-type]
