"""host_install_codex.apply: managed block, foreign-entry respect, byte stability, check mode."""
from __future__ import annotations

import tomllib

import pytest

from coordinator_core.install import host_install_codex as hic
from pathlib import Path


def _env(tmp_path, **extra):
    env = {"PATH": str(tmp_path / "emptybin"), "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    env.update(extra)
    return env


def _cfg(tmp_path):
    return tmp_path / ".codex" / "config.toml"


BASE = "http://127.0.0.1:8767/mcp"
BOTH = f'[mcp_servers.this-repo]\nurl = "{BASE}/this-repo"\n[mcp_servers.reference-library]\nurl = "{BASE}/reference-library"\n'


@pytest.fixture(autouse=True)
def _mutation_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite sets COORDINATOR_DISABLE_MACHINE_MUTATION=1; these tests write only under tmp_path.
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)


def test_mutation_switch_refuses_the_host_config_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(hic.HostInstallRefused):
        hic.apply(tmp_path, _env(tmp_path))
    assert not _cfg(tmp_path).exists()


def test_fresh_home_writes_block_only(tmp_path: Path) -> None:
    r = hic.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hic.MCP_WRITTEN
    text = _cfg(tmp_path).read_text()
    assert text == f"{hic.BLOCK_BEGIN}\n{BOTH}{hic.BLOCK_END}\n"
    assert set(tomllib.loads(text)["mcp_servers"]) == {"this-repo", "reference-library"}
    assert not (tmp_path / ".agent-coordinator-settings").exists()
    assert not (tmp_path / ".coordinator-claude-settings").exists()
    assert not hasattr(r, "fragment")


def test_rerun_is_byte_identical(tmp_path: Path) -> None:
    hic.apply(tmp_path, _env(tmp_path))
    first = _cfg(tmp_path).read_bytes()
    r = hic.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hic.MCP_CURRENT
    assert _cfg(tmp_path).read_bytes() == first


def test_foreign_keys_preserved_and_block_appended(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    original = 'model = "x"\n\n[mcp_servers.node_repl]\ncommand = "node"\n'
    cfg.write_text(original)
    r = hic.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hic.MCP_WRITTEN
    text = cfg.read_text()
    assert text.startswith(original)
    assert text.endswith(hic.render_block("http://127.0.0.1:8767/mcp"))


def test_mcp_only_apply_preserves_ambient_luna_and_profile(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    original = 'model = "gpt-6-luna"\n[profiles.fast]\nmodel = "gpt-6-luna"\n'
    cfg.write_text(original)
    assert hic.apply(tmp_path, _env(tmp_path)).mcp == hic.MCP_WRITTEN
    assert cfg.read_text().startswith(original)


def test_block_of_the_single_server_is_rewritten_in_place(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        'model = "x"\n\n# >>> coordinator-managed mcp_servers.project-rag >>>\n'
        f'[mcp_servers.project-rag]\nurl = "{BASE}"\n'
        '# <<< coordinator-managed mcp_servers.project-rag <<<\n\n[other]\nk = 1\n'
    )
    assert hic.apply(tmp_path, _env(tmp_path)).mcp == hic.MCP_WRITTEN
    assert cfg.read_text() == f'model = "x"\n\n{hic.render_block(BASE)}\n[other]\nk = 1\n'
    assert set(tomllib.loads(cfg.read_text())["mcp_servers"]) == {"this-repo", "reference-library"}
    assert hic.apply(tmp_path, _env(tmp_path)).mcp == hic.MCP_CURRENT


@pytest.mark.parametrize("body", [f'url = "{BASE}"\n', 'url = "http://elsewhere/mcp"\n', 'command = "project-rag"\nargs = ["serve"]\n'])
def test_foreign_example_retrieval_repo_entry_stays_beside_the_new_block_with_a_note(tmp_path: Path, body: str) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    original = f"[mcp_servers.project-rag]\n{body}"
    cfg.write_text(original)
    r = hic.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hic.MCP_WRITTEN
    assert len(r.notes) == 1 and "example-retrieval-repo entry left in place" in r.notes[0]
    assert cfg.read_text() == f"{original}\n{hic.render_block(BASE)}"


def test_foreign_equivalent_http_entries_are_present_and_untouched(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    original = BOTH
    cfg.write_bytes(original.encode())
    r = hic.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hic.MCP_PRESENT
    assert cfg.read_bytes() == original.encode()


@pytest.mark.parametrize(
    "original",
    [
        BOTH.replace("8767", "9999"),
        BOTH.replace("8767", "9999", 1),
        BOTH.split("[mcp_servers.reference-library]")[0],
        '[mcp_servers.this-repo]\ncommand = "project-rag"\nargs = ["serve"]\n',
        '[mcp_servers]\nreference-library = { url = "http://elsewhere/mcp" }\n',
    ],
)
def test_foreign_differing_entry_is_drift_never_overwritten(tmp_path: Path, original) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    cfg.write_bytes(original.encode())
    r = hic.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hic.MCP_DRIFT and r.notes
    assert cfg.read_bytes() == original.encode()


def test_stale_managed_block_is_rewritten_when_env_url_changes(tmp_path: Path) -> None:
    hic.apply(tmp_path, _env(tmp_path))
    env = _env(tmp_path, PROJECT_RAG_HTTP_PORT="9001")
    r = hic.apply(tmp_path, env)
    assert r.mcp == hic.MCP_WRITTEN
    text = _cfg(tmp_path).read_text()
    assert "9001" in text and "8767" not in text and text.count(hic.BLOCK_BEGIN) == 1


def test_check_mode_writes_nothing(tmp_path: Path) -> None:
    r = hic.apply(tmp_path, _env(tmp_path), check=True)
    assert r.mcp == hic.MCP_WOULD_WRITE
    assert not (tmp_path / ".codex").exists()
    assert not (tmp_path / ".agent-coordinator-settings").exists()
    assert not (tmp_path / ".coordinator-claude-settings").exists()


def test_check_mode_on_installed_state_leaves_bytes(tmp_path: Path) -> None:
    hic.apply(tmp_path, _env(tmp_path))
    before = _cfg(tmp_path).read_bytes()
    r = hic.apply(tmp_path, _env(tmp_path), check=True)
    assert r.mcp == hic.MCP_CURRENT
    assert _cfg(tmp_path).read_bytes() == before


def test_malformed_toml_left_untouched(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    cfg.write_bytes(b"[unterminated\n")
    r = hic.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hic.MCP_MALFORMED
    assert cfg.read_bytes() == b"[unterminated\n"


def test_hooks_json_never_written(tmp_path: Path) -> None:
    hooks = tmp_path / ".codex" / "hooks.json"
    hooks.parent.mkdir(parents=True)
    hooks.write_bytes(b'{"hooks": {"SessionStart": []}}')
    hic.apply(tmp_path, _env(tmp_path))
    assert hooks.read_bytes() == b'{"hooks": {"SessionStart": []}}'


def test_codex_home_env_redirects_config(tmp_path: Path) -> None:
    ch = tmp_path / "elsewhere"
    hic.apply(tmp_path, _env(tmp_path, CODEX_HOME=str(ch)))
    assert (ch / "config.toml").exists()
    assert not (tmp_path / ".codex").exists()


def test_crlf_foreign_config_preserved(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    original = b'model = "x"\r\n'
    cfg.write_bytes(original)
    hic.apply(tmp_path, _env(tmp_path))
    assert cfg.read_bytes().startswith(original)


def test_begin_marker_without_end_is_malformed_and_untouched(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    body = f'{hic.BLOCK_BEGIN}\n[mcp_servers.this-repo]\n'.encode()
    cfg.write_bytes(body)
    r = hic.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hic.MCP_MALFORMED
    assert cfg.read_bytes() == body


_DEAD = (
    'model = "x"\n\n[mcp_servers."NAME"]\n'
    'command = "/nonexistent/old-home/project-rag-mcp"\nargs = []\ntool_timeout_sec = 120\n\n[other]\nk = 1\n'
)


@pytest.mark.parametrize("name", ["project-rag", "this-repo", "reference-library"])
def test_dead_launcher_entry_is_replaced_with_backup(tmp_path: Path, name: str) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    dead = _DEAD.replace("NAME", name)
    cfg.write_bytes(dead.encode())
    r = hic.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hic.MCP_REPLACED and r.notes
    text = cfg.read_text()
    assert "nonexistent" not in text and hic.render_block("http://127.0.0.1:8767/mcp") in text
    assert 'model = "x"' in text and "[other]" in text
    backups = list(cfg.parent.glob("config.toml.bak-*"))
    assert len(backups) == 1 and backups[0].read_bytes() == dead.encode()
    assert hic.apply(tmp_path, _env(tmp_path)).mcp == hic.MCP_CURRENT


def test_dead_launcher_entry_check_mode_writes_nothing(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    dead = _DEAD.replace("NAME", "project-rag")
    cfg.write_bytes(dead.encode())
    r = hic.apply(tmp_path, _env(tmp_path), check=True)
    assert r.mcp == hic.MCP_WOULD_REPLACE and r.notes
    assert cfg.read_bytes() == dead.encode()
    assert not list(cfg.parent.glob("config.toml.bak-*"))


def test_live_launcher_entry_is_drift_untouched(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    launcher = tmp_path / "launcher"
    launcher.write_text("#!/bin/sh\n")
    original = f'[mcp_servers."this-repo"]\ncommand = "{launcher}"\nargs = ["--server", "this-repo"]\n'
    cfg.write_bytes(original.encode())
    r = hic.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hic.MCP_DRIFT and r.notes
    assert cfg.read_bytes() == original.encode()
    assert not list(cfg.parent.glob("config.toml.bak-*"))


def test_prune_backups_caps_retained_bak_siblings(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    for idx in range(6):
        (cfg.parent / f"config.toml.bak-20261223T18000{idx}").write_text(f"bak-{idx}\n", encoding="utf-8")
    hic._prune_backups(cfg)
    kept = sorted(p.name for p in cfg.parent.glob("config.toml.bak-*"))
    assert len(kept) == hic.KEEP_BACKUPS
    assert kept == [f"config.toml.bak-20261223T18000{idx}" for idx in (3, 4, 5)]
