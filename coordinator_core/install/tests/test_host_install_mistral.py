"""host_install_mistral.apply: managed [[mcp_servers]] block in <home>/.vibe/config.toml, existing bytes kept, check mode."""
from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from coordinator_core.install import host_install_mistral as him
from coordinator_core.install.host_install_agy import HostInstallRefused


@pytest.fixture(autouse=True)
def _mutation_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite sets COORDINATOR_DISABLE_MACHINE_MUTATION=1; these tests write only under tmp_path.
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {"PATH": str(tmp_path / "emptybin"), "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    env.update(extra)
    return env


def _file(tmp_path: Path) -> Path:
    return tmp_path / ".vibe" / "config.toml"


def test_fresh_home_writes_the_managed_block(tmp_path: Path) -> None:
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_WRITTEN
    assert r.config_path == _file(tmp_path)
    text = _file(tmp_path).read_text()
    assert text.startswith(him.BLOCK_BEGIN) and text.rstrip("\n").endswith(him.BLOCK_END)
    doc = tomllib.loads(text)
    servers = [e for e in doc["mcp_servers"] if e["name"] == "project-rag"]
    assert servers == [{"name": "project-rag", "transport": "streamable-http", "url": "http://127.0.0.1:8767/mcp"}]


def test_foreign_content_is_kept_byte_for_byte(tmp_path: Path) -> None:
    pre = 'active_model = "mistral-large-4"\n\n[[mcp_servers]]\nname = "other"\nurl = "http://x"\n'.encode()
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_bytes(pre)
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_WRITTEN
    got = _file(tmp_path).read_bytes()
    assert got.startswith(pre)
    doc = tomllib.loads(got.decode())
    assert doc["active_model"] == "mistral-large-4"
    names = [e["name"] for e in doc["mcp_servers"]]
    assert names == ["other", "project-rag"]


def test_rerun_is_byte_identical(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    first = _file(tmp_path).read_bytes()
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_CURRENT
    assert _file(tmp_path).read_bytes() == first


def test_check_mode_writes_nothing(tmp_path: Path) -> None:
    r = him.apply(tmp_path, _env(tmp_path), check=True)
    assert r.mcp == him.MCP_WOULD_WRITE
    assert not (tmp_path / ".vibe").exists()


def test_foreign_example_retrieval_repo_same_url_is_present(tmp_path: Path) -> None:
    pre = f"[[mcp_servers]]\nname = \"example-retrieval-repo\"\ntransport = \"streamable-http\"\nurl = \"{him.expected_url({})}\"\n".encode()
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_bytes(pre)
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_PRESENT
    assert _file(tmp_path).read_bytes() == pre


def test_foreign_example_retrieval_repo_different_url_is_drift_and_never_overwritten(tmp_path: Path) -> None:
    pre = b'[[mcp_servers]]\nname = "project-rag"\nurl = "http://127.0.0.1:9999/mcp"\n'
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_bytes(pre)
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_DRIFT
    assert _file(tmp_path).read_bytes() == pre


def test_existing_managed_block_with_a_stale_url_is_rewritten_in_place(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path, EXAMPLE_RETRIEVAL_REPO_HTTP_PORT="8768"))
    first = _file(tmp_path).read_bytes()
    r = him.apply(tmp_path, _env(tmp_path, EXAMPLE_RETRIEVAL_REPO_HTTP_PORT="8769"))
    assert r.mcp == him.MCP_WRITTEN
    got = _file(tmp_path).read_bytes()
    assert b"8769" in got and b"8768" not in got
    doc = tomllib.loads(got.decode())
    assert [e for e in doc["mcp_servers"] if e["name"] == "project-rag"][0]["url"] == him.expected_url({"EXAMPLE_RETRIEVAL_REPO_HTTP_PORT": "8769"})


def test_managed_block_coexisting_with_a_foreign_entry_is_reported_and_left(tmp_path: Path) -> None:
    text = (
        f"{him.BLOCK_BEGIN}\n[[mcp_servers]]\nname = \"example-retrieval-repo\"\nurl = \"http://127.0.0.1:8767/mcp\"\n{him.BLOCK_END}\n"
        f"[[mcp_servers]]\nname = \"example-retrieval-repo\"\nurl = \"http://127.0.0.1:9999/mcp\"\n"
    )
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_text(text)
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_DRIFT
    assert any("coexists" in n for n in r.notes)
    assert _file(tmp_path).read_text() == text


def test_begin_marker_without_end_marker_is_malformed(tmp_path: Path) -> None:
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_text(f"{him.BLOCK_BEGIN}\nno end\n")
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_MALFORMED
    assert "no END marker" in r.notes[0]


def test_malformed_toml_is_left_byte_identical(tmp_path: Path) -> None:
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_bytes(b"[[mcp_servers\nnot toml")
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_MALFORMED
    assert _file(tmp_path).read_bytes() == b"[[mcp_servers\nnot toml"


def test_vibe_home_override_wins(tmp_path: Path) -> None:
    vh = tmp_path / "elsewhere"
    r = him.apply(tmp_path, _env(tmp_path, VIBE_HOME=str(vh)))
    assert r.config_path == vh / "config.toml"
    assert r.config_path.exists()
    assert not _file(tmp_path).exists()


def test_url_env_override(tmp_path: Path) -> None:
    r = him.apply(tmp_path, _env(tmp_path, EXAMPLE_RETRIEVAL_REPO_HTTP_HOST="10.0.0.5", EXAMPLE_RETRIEVAL_REPO_HTTP_PORT="9001"))
    assert r.mcp == him.MCP_WRITTEN
    doc = tomllib.loads(_file(tmp_path).read_text())
    assert [e for e in doc["mcp_servers"] if e["name"] == "project-rag"][0]["url"] == "http://10.0.0.5:9001/mcp"


def test_missing_trailing_newline_still_parses(tmp_path: Path) -> None:
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_bytes(b"[other]\nx = 1")
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_WRITTEN
    doc = tomllib.loads(_file(tmp_path).read_text())
    assert doc["other"] == {"x": 1}
    assert str(doc["mcp_servers"][0]["name"]) == "project-rag"


def test_mutation_switch_refuses_the_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(HostInstallRefused):
        him.apply(tmp_path, _env(tmp_path))
    assert not _file(tmp_path).exists()


def test_alias_only_model_stub_is_reported_as_a_note(tmp_path: Path) -> None:
    # The operator config that produced Vibe's "no such model is available" warning.
    f = _file(tmp_path)
    f.parent.mkdir(parents=True)
    f.write_text('[[models]]\nalias = "zai-glm-5-3-flash-vibe-free"\nthinking = "low"\n')
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_WRITTEN
    assert any("model entry 'zai-glm-5-3-flash-vibe-free' has no name" in n for n in r.notes)


def test_non_vibe_model_keys_are_reported_as_a_note(tmp_path: Path) -> None:
    f = _file(tmp_path)
    f.parent.mkdir(parents=True)
    f.write_text('[[models]]\nname = "m"\nalias = "m"\nactive_model = ""\nbypass_tool_permissions = true\n')
    r = him.apply(tmp_path, _env(tmp_path))
    assert any("non-Vibe keys (active_model, bypass_tool_permissions)" in n for n in r.notes)


def test_healthy_models_entry_produces_no_health_note(tmp_path: Path) -> None:
    f = _file(tmp_path)
    f.parent.mkdir(parents=True)
    f.write_text('[[models]]\nname = "mistral-large-4-0"\nalias = "mistral-large-4-0"\ninput_price = 0.7\n')
    r = him.apply(tmp_path, _env(tmp_path))
    assert not any("model entry" in n for n in r.notes)
