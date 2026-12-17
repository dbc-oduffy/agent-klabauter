"""run_mcp_isolation: spec validation, per-backend argv, stage receipt."""
from __future__ import annotations

import json
import os
import stat
import sys
import tomllib

import pytest

from coordinator_core.ops.workflow_fire import run_mcp_isolation as iso

PRIVATE = "http://127.0.0.1:9911/mcp"
SPEC = {"example_retrieval_repo_url": PRIVATE}


@pytest.fixture(autouse=True)
def _default_shared_listener(monkeypatch):
    monkeypatch.delenv("PROJECT_RAG_HTTP_HOST", raising=False)
    monkeypatch.delenv("PROJECT_RAG_HTTP_PORT", raising=False)


def test_none_passes_through():
    assert iso.validate(None) is None


@pytest.mark.parametrize("url", [
    PRIVATE,
    "http://localhost:9911/mcp",
    "http://[::1]:9911/mcp",
    "https://127.0.0.1:9911/mcp",
])
def test_private_loopback_urls_are_accepted(url):
    assert iso.validate({"example_retrieval_repo_url": url}) == {"example_retrieval_repo_url": url}


@pytest.mark.parametrize("value", [
    "http://127.0.0.1:9911/mcp",
    ["example_retrieval_repo_url"],
    {},
    {"example_retrieval_repo_url": ""},
    {"example_retrieval_repo_url": 9911},
    {"example_retrieval_repo_url": PRIVATE, "extra": 1},
    {"example_retrieval_repo_url": "ftp://127.0.0.1:9911/mcp"},
    {"example_retrieval_repo_url": "http://example.com:9911/mcp"},
    {"example_retrieval_repo_url": "http://192.168.0.5:9911/mcp"},
    {"example_retrieval_repo_url": "http://127.0.0.1:notaport/mcp"},
])
def test_malformed_or_non_loopback_specs_are_refused(value):
    with pytest.raises(ValueError, match="mcp_isolation"):
        iso.validate(value)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8767/mcp",
    "http://localhost:8767/mcp",
    "http://[::1]:8767/mcp",
    "http://127.0.0.1:8767/mcp/",
    "http://127.0.0.1:8767",
    "HTTP://LOCALHOST:8767/mcp",
])
def test_every_loopback_spelling_of_the_shared_listener_is_refused(url):
    with pytest.raises(ValueError, match="shared"):
        iso.validate({"example_retrieval_repo_url": url})


def test_shared_port_follows_the_environment(monkeypatch):
    monkeypatch.setenv("PROJECT_RAG_HTTP_PORT", "9911")
    with pytest.raises(ValueError, match="shared"):
        iso.validate(SPEC)
    with pytest.raises(ValueError, match="shared"):
        iso.validate({"example_retrieval_repo_url": "http://127.0.0.1:8767/mcp"})


def test_claude_argv_writes_only_the_private_server(tmp_path):
    argv = iso.claude_argv(SPEC, tmp_path)
    path = tmp_path / "mcp.json"
    assert argv == ["--strict-mcp-config", "--mcp-config", str(path)]
    text = path.read_text(encoding="utf-8")
    assert "8767" not in text
    config = json.loads(text)
    assert list(config["mcpServers"]) == ["project-rag"]
    entry = config["mcpServers"]["project-rag"]
    assert entry["type"] == "http" and entry["url"] == PRIVATE
    assert isinstance(entry["timeout"], int)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
def test_claude_mcp_json_is_owner_only(tmp_path):
    iso.claude_argv(SPEC, tmp_path)
    assert stat.S_IMODE(os.stat(tmp_path / "mcp.json").st_mode) == 0o600


def test_codex_argv_blanks_then_adds_the_private_url():
    assert iso.codex_argv(SPEC) == [
        "-c", "mcp_servers={}",
        "-c", 'mcp_servers.project-rag.url="http://127.0.0.1:9911/mcp"',
        "-c", "mcp_servers.project-rag.required=true",
        "-c", "mcp_servers.project-rag.startup_timeout_sec=120",
    ]


def test_codex_restores_only_managed_hook_transport(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(
        '[mcp_servers.other]\ncommand="foreign"\n'
        '# >>> coordinator-managed mcp_servers.coordinator-hooks >>>\n'
        '[mcp_servers.coordinator-hooks]\n'
        "command = 'C:\\Program Files\\python.exe'\n"
        "args = ['C:\\an agent’s install\\unimatrix-codex-hook-mcp.py']\n"
        'env_vars = ["CODEX_HOME", "COORDINATOR_SETTINGS_HOME"]\n'
        'startup_timeout_sec = 99\n'
        '# <<< coordinator-managed mcp_servers.coordinator-hooks <<<\n',
        encoding="utf-8",
    )
    argv = iso.codex_argv(SPEC, config=config)
    restored = tomllib.loads("\n".join(argv[3::2]))["mcp_servers"]
    assert restored == {
        "coordinator-hooks": {
            "command": "C:\\Program Files\\python.exe",
            "args": ["C:\\an agent’s install\\unimatrix-codex-hook-mcp.py"],
            "env_vars": ["CODEX_HOME", "COORDINATOR_SETTINGS_HOME"],
        },
        "project-rag": {"url": PRIVATE, "required": True, "startup_timeout_sec": 120},
    }
    config.write_text('[mcp_servers.coordinator-hooks]\ncommand="foreign"\n', encoding="utf-8")
    assert iso.codex_argv(None, config=config) == ["-c", "mcp_servers={}"]


def test_receipt_records_backend_url_applied_and_refused_shared(tmp_path):
    tail = iso.codex_argv(SPEC)
    path = iso.write_receipt(tmp_path, "codex", SPEC, tail)
    assert path == tmp_path / "mcp-isolation.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "backend": "codex",
        "example_retrieval_repo_url": PRIVATE,
        "applied": tail,
        "shared_url_refused": "http://127.0.0.1:8767/mcp",
    }
