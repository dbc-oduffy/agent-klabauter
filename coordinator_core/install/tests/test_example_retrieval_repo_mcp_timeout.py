"""example_retrieval_repo_mcp_timeout: verdict cases, idempotent key-preserving apply, config path resolution."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.install import example_retrieval_repo_mcp_timeout as mod


def test_constant_is_thirty_seconds() -> None:
    assert mod.EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS == 30000


def test_verdict_ok_missing_absent() -> None:
    assert mod.verdict({"project-rag": {"timeout": 30000}}) == {"status": "ok", "timeout": 30000}
    assert mod.verdict({"project-rag": {"command": "x"}}) == {"status": "missing", "timeout": None}
    assert mod.verdict({"project-rag": {"timeout": 5}}) == {"status": "missing", "timeout": 5}
    assert mod.verdict({"project-rag": {"timeout": 15000}}) == {"status": "ok", "timeout": 15000}
    assert mod.verdict({"project-rag": {"timeout": 30001}}) == {"status": "missing", "timeout": 30001}
    assert mod.verdict({"other": {}}) == {"status": "absent", "timeout": None}
    assert mod.verdict({}) == {"status": "absent", "timeout": None}


def test_apply_stamps_preserves_keys_and_is_idempotent(tmp_path: Path) -> None:
    cfg = tmp_path / ".claude.json"
    cfg.write_text(json.dumps({
        "numStartups": 3,
        "mcpServers": {"project-rag": {"command": "x", "args": ["a"]}, "other": {"command": "y"}},
    }), encoding="utf-8")
    assert mod.apply(cfg) == {"applied": True}
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["numStartups"] == 3
    assert data["mcpServers"]["other"] == {"command": "y"}
    assert data["mcpServers"]["project-rag"] == {"command": "x", "args": ["a"], "timeout": 30000}
    before = cfg.read_bytes()
    assert mod.apply(cfg) == {"applied": False}
    assert cfg.read_bytes() == before


def test_apply_overwrites_out_of_range_timeout_and_keeps_non_ascii(tmp_path: Path) -> None:
    cfg = tmp_path / ".claude.json"
    cfg.write_text(json.dumps({"note": "café", "mcpServers": {"project-rag": {"timeout": 60000}}},
                              ensure_ascii=False), encoding="utf-8")
    assert mod.apply(cfg) == {"applied": True}
    text = cfg.read_text(encoding="utf-8")
    assert "café" in text
    assert json.loads(text)["mcpServers"]["project-rag"]["timeout"] == 30000


def test_apply_without_example_retrieval_repo_entry_writes_nothing(tmp_path: Path) -> None:
    cfg = tmp_path / ".claude.json"
    cfg.write_text(json.dumps({"mcpServers": {"other": {}}}), encoding="utf-8")
    before = cfg.read_bytes()
    assert mod.apply(cfg) == {"applied": False}
    assert cfg.read_bytes() == before


def test_apply_missing_file_is_a_typed_refusal_naming_the_path(tmp_path: Path) -> None:
    cfg = tmp_path / "nope" / ".claude.json"
    with pytest.raises(mod.ProjectRagMcpTimeoutRefused, match="nope"):
        mod.apply(cfg)
    assert not cfg.parent.exists()


def test_apply_non_object_is_refused(tmp_path: Path) -> None:
    cfg = tmp_path / ".claude.json"
    cfg.write_text("[1]", encoding="utf-8")
    with pytest.raises(mod.ProjectRagMcpTimeoutRefused):
        mod.apply(cfg)


def test_user_claude_json_path_prefers_claude_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert mod.user_claude_json_path() == tmp_path / "cfg" / ".claude.json"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    monkeypatch.setattr(mod, "home_dir", lambda: tmp_path / "home")
    assert mod.user_claude_json_path() == tmp_path / "home" / ".claude.json"


def test_every_split_server_entry_is_fenced_beside_the_old_one(tmp_path: Path) -> None:
    servers = {"project-rag": {"timeout": 30000}, "this-repo": {"url": "u"}, "reference-library": {"timeout": 60000}}
    assert mod.unfenced(servers) == {"this-repo": None, "reference-library": 60000}
    assert mod.verdict(servers) == {"status": "missing", "timeout": None}
    assert mod.verdict({"this-repo": {"timeout": 15000}}) == {"status": "ok", "timeout": 15000}
    cfg = tmp_path / ".claude.json"
    cfg.write_text(json.dumps({"mcpServers": {**servers, "other": {}}}), encoding="utf-8")
    assert mod.apply(cfg) == {"applied": True}
    after = json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert after == {"project-rag": {"timeout": 30000}, "this-repo": {"url": "u", "timeout": 30000},
                     "reference-library": {"timeout": 30000}, "other": {}}
    assert mod.apply(cfg) == {"applied": False}
