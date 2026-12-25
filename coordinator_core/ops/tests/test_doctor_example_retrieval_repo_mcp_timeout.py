"""Doctor layer project-rag-mcp-timeout: reports an unfenced example-retrieval-repo entry in the user .claude.json."""
from __future__ import annotations

import json

import pytest

from coordinator_core.install.example_retrieval_repo_mcp_timeout import user_claude_json_path
from coordinator_core.ops import doctor

ENTRY = {"type": "stdio", "command": "/opt/rag/project-rag-mcp", "args": []}


def _write(servers) -> None:
    user_claude_json_path().parent.mkdir(parents=True, exist_ok=True)
    user_claude_json_path().write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def test_fenced_entry_is_ok_and_silent():
    _write({"project-rag": {**ENTRY, "timeout": 30000}})
    layer = doctor._check_example_retrieval_repo_mcp_timeout()
    assert (layer.name, layer.status, layer.findings) == ("project-rag-mcp-timeout", "ok", [])


def test_unfenced_entry_is_broken_naming_path_and_fix():
    _write({"project-rag": ENTRY})
    layer = doctor._check_example_retrieval_repo_mcp_timeout()
    assert layer.status == "broken"
    message = layer.findings[0].message
    assert str(user_claude_json_path()) in message
    assert "setup.py" in message


def test_an_unfenced_split_server_is_broken_and_named():
    _write({"project-rag": {**ENTRY, "timeout": 30000}, "this-repo": ENTRY})
    layer = doctor._check_example_retrieval_repo_mcp_timeout()
    assert layer.status == "broken" and layer.findings[0].message.startswith("this-repo entry in ")


@pytest.mark.parametrize("bad", [999, 30001, "30000"])
def test_a_wrong_timeout_is_broken(bad):
    _write({"project-rag": {**ENTRY, "timeout": bad}})
    assert doctor._check_example_retrieval_repo_mcp_timeout().status == "broken"


def test_an_in_range_timeout_is_ok():
    _write({"project-rag": {**ENTRY, "timeout": 15000}})
    assert doctor._check_example_retrieval_repo_mcp_timeout().status == "ok"


def test_absent_entry_is_ok_with_a_note():
    _write({"other": ENTRY})
    layer = doctor._check_example_retrieval_repo_mcp_timeout()
    assert layer.status == "ok"
    assert "nothing to fence" in layer.findings[0].message


def test_missing_config_file_is_ok_with_a_note():
    layer = doctor._check_example_retrieval_repo_mcp_timeout()
    assert layer.status == "ok"
    assert "nothing to fence" in layer.findings[0].message


def test_unparseable_config_is_unknown():
    user_claude_json_path().parent.mkdir(parents=True, exist_ok=True)
    user_claude_json_path().write_text("{not json", encoding="utf-8")
    assert doctor._check_example_retrieval_repo_mcp_timeout().status == "unknown"


def test_run_doctor_lists_the_layer(monkeypatch):
    _write({"project-rag": ENTRY})
    report, _ = doctor.run_doctor()
    layers = {layer.name: layer for layer in report.layers}
    assert layers["project-rag-mcp-timeout"].status == "broken"
