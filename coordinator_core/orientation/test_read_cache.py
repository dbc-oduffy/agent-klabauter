"""Tests for orientation.read_cache: present cache returns text and age; absent is a loud refusal."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from coordinator_core.orientation import read_cache as rc
from coordinator_core.ops._registry_map import OP_MODULE_MAP


def _write(repo, body):
    state = repo / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "orientation_cache.md").write_text(body, encoding="utf-8")


def test_present_cache_returns_text_and_age(tmp_path):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = f"---\ngenerated_at: {ts}\n---\n\n# Orientation Cache\n"
    _write(tmp_path, body)
    out = rc.read_cache(tmp_path)
    assert out["ok"] is True
    assert out["text"] == body
    assert 100 <= out["age_seconds"] <= 300


def test_absent_cache_is_loud_refusal_naming_cli(tmp_path):
    out = rc.read_cache(tmp_path)
    assert out["ok"] is False
    assert out["error"] == "orientation_cache_absent"
    assert "regenerate-orientation-cache" in out["remedy"]
    assert "text" not in out


def test_empty_cache_is_refusal(tmp_path):
    _write(tmp_path, "  \n")
    out = rc.read_cache(tmp_path)
    assert out["ok"] is False and out["error"] == "orientation_cache_empty"


def test_handler_requires_repo_root_and_reads(tmp_path):
    _write(tmp_path, "# x\n")
    assert asyncio.run(rc._orientation_read_cache({}, tmp_path))["ok"] is True
    try:
        asyncio.run(rc._orientation_read_cache({}, None))
    except ValueError:
        pass
    else:
        raise AssertionError("None repo_root must raise")


def test_registered_and_classified_read_only():
    from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass

    assert OP_MODULE_MAP["orientation.read_cache"] == "coordinator_core.orientation.read_cache"
    assert OP_CLASSIFICATION["orientation.read_cache"] == OpClass.COMPUTE_ONLY
