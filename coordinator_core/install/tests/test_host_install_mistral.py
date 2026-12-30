"""host_install_mistral.apply: managed [[mcp_servers]] block in <home>/.vibe/config.toml and managed AGENTS.md instruction block, existing bytes kept, check mode."""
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
    monkeypatch.delenv("VIBE_HOME", raising=False)
    monkeypatch.setattr(him, "_default_checkouts", lambda: [])


def _trusted(tmp_path: Path) -> Path:
    return tmp_path / ".vibe" / "trusted_folders.toml"


def _seed_trusted(tmp_path: Path, text: str) -> bytes:
    _trusted(tmp_path).parent.mkdir(exist_ok=True)
    _trusted(tmp_path).write_bytes(text.encode())
    return text.encode()


ROOTS = [Path("/r/one"), Path("/r/two")]


def test_trusted_appends_roots_and_keeps_every_prior_byte(tmp_path: Path) -> None:
    pre = _seed_trusted(tmp_path, '# mine\ntrusted = ["/b", "/a"]\nuntrusted = ["/c"]\n')
    r = him.apply(tmp_path, _env(tmp_path), checkouts=ROOTS)
    assert r.trusted == him.MCP_WRITTEN and r.trusted_path == _trusted(tmp_path)
    assert _trusted(tmp_path).read_bytes() == pre.replace(b'"/a"]', b'"/a", "/r/one", "/r/two"]')
    doc = tomllib.loads(_trusted(tmp_path).read_text())
    assert doc["trusted"] == ["/b", "/a", "/r/one", "/r/two"] and doc["untrusted"] == ["/c"]
    assert _trusted(tmp_path) in r.written_paths


def test_trusted_multiline_array_gets_whole_lines_and_a_missing_comma(tmp_path: Path) -> None:
    pre = _seed_trusted(tmp_path, 'trusted = [\n    "/a",\n    "/b"  # last\n]\nuntrusted = []\n')
    him.apply(tmp_path, _env(tmp_path), checkouts=ROOTS)
    assert _trusted(tmp_path).read_bytes() == (
        b'trusted = [\n    "/a",\n    "/b",  # last\n    "/r/one",\n    "/r/two",\n]\nuntrusted = []\n'
    )
    assert pre.startswith(b'trusted = [\n    "/a",\n    "/b"')


def test_trusted_repeat_is_byte_identical(tmp_path: Path) -> None:
    _seed_trusted(tmp_path, 'trusted = ["/a"]\n')
    him.apply(tmp_path, _env(tmp_path), checkouts=ROOTS)
    first = _trusted(tmp_path).read_bytes()
    r = him.apply(tmp_path, _env(tmp_path), checkouts=ROOTS)
    assert r.trusted == him.MCP_CURRENT and _trusted(tmp_path).read_bytes() == first


def test_trusted_skips_roots_in_untrusted_and_roots_already_trusted(tmp_path: Path) -> None:
    pre = _seed_trusted(tmp_path, 'trusted = ["/r/two/"]\nuntrusted = ["/r/one"]\n')
    r = him.apply(tmp_path, _env(tmp_path), checkouts=ROOTS)
    assert r.trusted == him.MCP_CURRENT and _trusted(tmp_path).read_bytes() == pre
    assert any("/r/one is in untrusted" in n for n in r.notes)


def test_trusted_check_mode_writes_nothing(tmp_path: Path) -> None:
    pre = _seed_trusted(tmp_path, 'trusted = ["/a"]\n')
    r = him.apply(tmp_path, _env(tmp_path), check=True, checkouts=ROOTS)
    assert r.trusted == him.MCP_WOULD_WRITE and _trusted(tmp_path) in r.written_paths
    assert _trusted(tmp_path).read_bytes() == pre
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    him.apply(fresh, _env(fresh), check=True, checkouts=ROOTS)
    assert not (fresh / ".vibe" / "trusted_folders.toml").exists()


def test_trusted_unparseable_file_is_left_alone_with_a_note(tmp_path: Path) -> None:
    pre = _seed_trusted(tmp_path, 'trusted = ["/a"\n')
    r = him.apply(tmp_path, _env(tmp_path), checkouts=ROOTS)
    assert r.trusted == him.MCP_MALFORMED and _trusted(tmp_path).read_bytes() == pre
    assert any("not valid TOML" in n for n in r.notes)


def test_trusted_multiline_string_array_is_left_alone(tmp_path: Path) -> None:
    pre = _seed_trusted(tmp_path, "trusted = ['''/a''']\n")
    r = him.apply(tmp_path, _env(tmp_path), checkouts=ROOTS)
    assert r.trusted == him.MCP_MALFORMED and _trusted(tmp_path).read_bytes() == pre


@pytest.mark.parametrize("seed", ['trusted = "x"\n', 'untrusted = [1]\n', 'trusted = ["/a"]\nuntrusted = "y"\n'])
def test_trusted_non_string_array_is_left_alone_with_a_note(tmp_path: Path, seed: str) -> None:
    pre = _seed_trusted(tmp_path, seed)
    r = him.apply(tmp_path, _env(tmp_path), checkouts=ROOTS)
    assert r.trusted == him.MCP_MALFORMED and _trusted(tmp_path).read_bytes() == pre
    assert any("not string arrays" in n for n in r.notes)


def test_trusted_new_file_and_missing_key(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path), checkouts=ROOTS)
    assert tomllib.loads(_trusted(tmp_path).read_text())["trusted"] == ["/r/one", "/r/two"]
    other = tmp_path / "o"
    other.mkdir()
    _seed_trusted(other, "untrusted = ['/x']\n")
    him.apply(other, _env(other), checkouts=ROOTS)
    got = _trusted(other).read_bytes()
    assert got.endswith(b"untrusted = ['/x']\n")
    assert tomllib.loads(got.decode())["trusted"] == ["/r/one", "/r/two"]


def test_trusted_backslashes_survive_toml_escaping(tmp_path: Path) -> None:
    class Raw:
        def __str__(self) -> str:
            return "dir\\sub\\repo"

    him.apply(tmp_path, _env(tmp_path), checkouts=[Raw()])
    assert tomllib.loads(_trusted(tmp_path).read_text())["trusted"] == ["dir\\sub\\repo"]


def test_trusted_default_checkouts_come_from_the_grok_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(him, "_default_checkouts", lambda: [tmp_path])
    him.apply(tmp_path, _env(tmp_path))
    assert tomllib.loads(_trusted(tmp_path).read_text())["trusted"] == [str(tmp_path)]


def test_inherited_vibe_home_never_escapes_an_explicit_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outer = tmp_path / "outer"
    outer.mkdir()
    sentinel = outer / "config.toml"
    sentinel.write_text("# personal\n")
    monkeypatch.setenv("VIBE_HOME", str(outer))
    home = tmp_path / "private"
    home.mkdir()
    him.apply(home, {"PATH": "", "HOME": str(home), "USERPROFILE": str(home)}, catalog_root=home / "c")
    assert sentinel.read_text() == "# personal\n"
    assert not (outer / "AGENTS.md").exists()
    assert (home / ".vibe" / "config.toml").is_file()


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {"PATH": str(tmp_path / "emptybin"), "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    env.update(extra)
    return env


def _file(tmp_path: Path) -> Path:
    return tmp_path / ".vibe" / "config.toml"


NAMES = ("this-repo", "reference-library")


def _urls(doc: dict) -> dict:
    return {e["name"]: e["url"] for e in doc["mcp_servers"]}


def _entries(base: str, names=NAMES) -> str:
    return "".join(f'[[mcp_servers]]\nname = "{n}"\ntransport = "streamable-http"\nurl = "{base}/{n}"\n' for n in names)


def test_fresh_home_writes_the_managed_block(tmp_path: Path) -> None:
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_WRITTEN
    assert r.config_path == _file(tmp_path)
    text = _file(tmp_path).read_text()
    assert text.startswith(him.BLOCK_BEGIN) and text.rstrip("\n").endswith(him.BLOCK_END)
    doc = tomllib.loads(text)
    assert doc["mcp_servers"] == [
        {"name": n, "transport": "streamable-http", "url": f"http://127.0.0.1:8767/mcp/{n}"} for n in NAMES]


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
    assert names == ["other", *NAMES]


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


def test_block_of_the_single_server_is_rewritten_in_place(tmp_path: Path) -> None:
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_text(
        '# mine\n# >>> coordinator-managed mcp_servers example-retrieval-repo >>>\n[[mcp_servers]]\nname = "project-rag"\n'
        'transport = "streamable-http"\nurl = "http://127.0.0.1:8767/mcp"\n'
        "# <<< coordinator-managed mcp_servers example-retrieval-repo <<<\n[tail]\nk = 1\n")
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_WRITTEN
    text = _file(tmp_path).read_text()
    assert text == f"# mine\n{him.render_block(him.expected_url({}))}[tail]\nk = 1\n"
    assert _urls(tomllib.loads(text)) == {n: f"http://127.0.0.1:8767/mcp/{n}" for n in NAMES}


def test_foreign_example_retrieval_repo_entry_stays_beside_the_new_block_with_a_note(tmp_path: Path) -> None:
    pre = '[[mcp_servers]]\nname = "project-rag"\nurl = "http://127.0.0.1:9999/mcp"\n'
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_text(pre)
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_WRITTEN and any("example-retrieval-repo entry left in place" in n for n in r.notes)
    assert _file(tmp_path).read_text() == f"{pre}\n{him.render_block(him.expected_url({}))}"


def test_foreign_entries_with_the_same_urls_are_present(tmp_path: Path) -> None:
    pre = _entries(him.expected_url({})).encode()
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_bytes(pre)
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_PRESENT
    assert _file(tmp_path).read_bytes() == pre


@pytest.mark.parametrize("pre", [
    _entries("http://127.0.0.1:9999/mcp"), _entries("http://127.0.0.1:8767/mcp", ("this-repo",))])
def test_foreign_entries_that_differ_are_drift_and_never_overwritten(tmp_path: Path, pre: str) -> None:
    pre = pre.encode()
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_bytes(pre)
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_DRIFT
    assert _file(tmp_path).read_bytes() == pre


def test_existing_managed_block_with_a_stale_url_is_rewritten_in_place(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path, PROJECT_RAG_HTTP_PORT="8768"))
    first = _file(tmp_path).read_bytes()
    r = him.apply(tmp_path, _env(tmp_path, PROJECT_RAG_HTTP_PORT="8769"))
    assert r.mcp == him.MCP_WRITTEN
    got = _file(tmp_path).read_bytes()
    assert b"8769" in got and b"8768" not in got
    doc = tomllib.loads(got.decode())
    assert _urls(doc) == {n: f"http://127.0.0.1:8769/mcp/{n}" for n in NAMES}


def test_managed_block_coexisting_with_a_foreign_entry_is_reported_and_left(tmp_path: Path) -> None:
    text = (
        him.render_block(him.expected_url({}))
        + "[[mcp_servers]]\nname = \"this-repo\"\nurl = \"http://127.0.0.1:9999/mcp\"\n"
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
    r = him.apply(tmp_path, _env(tmp_path, PROJECT_RAG_HTTP_HOST="10.0.0.5", PROJECT_RAG_HTTP_PORT="9001"))
    assert r.mcp == him.MCP_WRITTEN
    doc = tomllib.loads(_file(tmp_path).read_text())
    assert _urls(doc) == {n: f"http://10.0.0.5:9001/mcp/{n}" for n in NAMES}


def test_missing_trailing_newline_still_parses(tmp_path: Path) -> None:
    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_bytes(b"[other]\nx = 1")
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_WRITTEN
    doc = tomllib.loads(_file(tmp_path).read_text())
    assert doc["other"] == {"x": 1}
    assert [e["name"] for e in doc["mcp_servers"]] == list(NAMES)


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


def _agents(tmp_path: Path) -> Path:
    return tmp_path / ".vibe" / "AGENTS.md"


def test_no_catalog_root_writes_no_instruction_block(tmp_path: Path) -> None:
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.instructions == him.INSTR_SKIPPED and r.instructions_path is None
    assert not _agents(tmp_path).exists()


def test_instruction_block_names_the_catalog_root_and_keeps_personal_text(tmp_path: Path) -> None:
    _agents(tmp_path).parent.mkdir()
    _agents(tmp_path).write_bytes(b"# mine\nkeep this line\n")
    root = tmp_path / "catalog" / "skills"
    r = him.apply(tmp_path, _env(tmp_path), catalog_root=root)
    assert r.instructions == him.MCP_WRITTEN and r.instructions_path == _agents(tmp_path)
    text = _agents(tmp_path).read_text()
    assert text.startswith("# mine\nkeep this line\n")
    assert f"Coordinator skill catalog (full): {root}" in text
    assert r.written_paths == (r.config_path, _agents(tmp_path))


def test_instruction_block_states_what_claude_plugin_root_means(tmp_path: Path) -> None:
    from coordinator_core.install import host_install_mistral as him_

    root = tmp_path / "plugin" / "skills"
    block = him_.render_instruction_block(root)
    assert f"${{CLAUDE_PLUGIN_ROOT}}` in a skill or command means {root.parent}" in block
    assert block.startswith(him_.INSTR_BEGIN) and block.endswith(him_.INSTR_END + "\n")


def test_instruction_block_repeat_is_byte_identical_and_reapply_with_new_root_keeps_personal_text(tmp_path: Path) -> None:
    _agents(tmp_path).parent.mkdir()
    _agents(tmp_path).write_bytes(b"before\n")
    him.apply(tmp_path, _env(tmp_path), catalog_root=tmp_path / "a")
    first = _agents(tmp_path).read_bytes()
    r = him.apply(tmp_path, _env(tmp_path), catalog_root=tmp_path / "a")
    assert r.instructions == him.MCP_CURRENT and r.written_paths == ()
    assert _agents(tmp_path).read_bytes() == first
    _agents(tmp_path).write_bytes(first + b"personal tail\n")
    r = him.apply(tmp_path, _env(tmp_path), catalog_root=tmp_path / "b")
    assert r.instructions == him.MCP_WRITTEN
    got = _agents(tmp_path).read_text()
    assert got.startswith("before\n") and got.endswith("personal tail\n")
    assert str(tmp_path / "b") in got and str(tmp_path / "a") not in got


def test_instruction_block_check_mode_writes_nothing(tmp_path: Path) -> None:
    r = him.apply(tmp_path, _env(tmp_path), check=True, catalog_root=tmp_path / "c")
    assert r.instructions == him.MCP_WOULD_WRITE
    assert not (tmp_path / ".vibe").exists()


def test_incomplete_instruction_block_is_left_byte_identical(tmp_path: Path) -> None:
    _agents(tmp_path).parent.mkdir()
    _agents(tmp_path).write_bytes(f"{him.INSTR_BEGIN}\nno end\n".encode())
    r = him.apply(tmp_path, _env(tmp_path), catalog_root=tmp_path / "c")
    assert r.instructions == him.MCP_MALFORMED
    assert _agents(tmp_path).read_bytes() == f"{him.INSTR_BEGIN}\nno end\n".encode()
    assert r.written_paths == (r.config_path,)


def test_vibe_home_destination_holds_both_files(tmp_path: Path) -> None:
    vh = tmp_path / "elsewhere"
    r = him.apply(tmp_path, _env(tmp_path, VIBE_HOME=str(vh)), catalog_root=tmp_path / "c")
    assert r.written_paths == (vh / "config.toml", vh / "AGENTS.md")
    assert not (tmp_path / ".vibe").exists()


def test_repeat_install_keeps_personal_comment_and_config_hash(tmp_path: Path) -> None:
    import hashlib

    _file(tmp_path).parent.mkdir()
    _file(tmp_path).write_bytes(b"# my personal note\ntheme = \"x\"\n")
    him.apply(tmp_path, _env(tmp_path), catalog_root=tmp_path / "c")
    first = _file(tmp_path).read_bytes()
    assert first.startswith(b"# my personal note\n")
    digest = hashlib.sha256(first).hexdigest()
    r = him.apply(tmp_path, _env(tmp_path), catalog_root=tmp_path / "c")
    assert (r.mcp, r.instructions) == (him.MCP_CURRENT, him.MCP_CURRENT)
    assert hashlib.sha256(_file(tmp_path).read_bytes()).hexdigest() == digest
