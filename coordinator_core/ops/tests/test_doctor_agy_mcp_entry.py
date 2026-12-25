"""Doctor's agy layer: the MCP config must carry example-retrieval-repo or a server it is split into."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import _settings_home
from coordinator_core.ops import doctor


@pytest.mark.parametrize(("server", "lacking"), (
    ("project-rag", False), ("this-repo", False), ("reference-library", False), ("other", True),
))
def test_any_code_index_entry_satisfies_the_agy_layer(tmp_path: Path, monkeypatch, server: str, lacking: bool) -> None:
    monkeypatch.setattr(_settings_home, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(_settings_home, "settings_home", lambda: tmp_path / "settings")
    config = tmp_path / ".gemini" / "config"
    config.mkdir(parents=True)
    (config / "hooks.json").write_text("{}", encoding="utf-8")
    (config / "mcp_config.json").write_text(json.dumps({"mcpServers": {server: {}}}), encoding="utf-8")
    messages = [finding.message for finding in doctor._check_agy_runtime().findings]
    assert any("lacks example-retrieval-repo entry" in message for message in messages) is lacking
