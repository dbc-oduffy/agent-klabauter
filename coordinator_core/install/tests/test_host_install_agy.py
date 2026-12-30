"""host_install_agy.apply: JSON merge, foreign-server preservation, drift, malformed, byte stability, check mode."""
from __future__ import annotations

import json
import os
import shutil

import pytest

from coordinator_core.install import host_install_agy as hia
from pathlib import Path


def _env(tmp_path, **extra):
    env = {"PATH": str(tmp_path / "emptybin"), "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    env.update(extra)
    return env


def _cfg(tmp_path):
    return tmp_path / ".gemini" / "config" / "mcp_config.json"


URL = "http://127.0.0.1:8767/mcp"
OURS = {name: {"serverUrl": f"{URL}/{name}"} for name in ("this-repo", "reference-library")}


@pytest.fixture(autouse=True)
def _mutation_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite sets COORDINATOR_DISABLE_MACHINE_MUTATION=1; these tests write only under tmp_path.
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)


def test_mutation_switch_refuses_the_host_config_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(hia.HostInstallRefused):
        hia.apply(tmp_path, _env(tmp_path))
    assert not _cfg(tmp_path).exists()


def test_fresh_home_writes_entry_only(tmp_path: Path) -> None:
    r = hia.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hia.MCP_WRITTEN
    assert json.loads(_cfg(tmp_path).read_text()) == {"mcpServers": OURS}
    assert not (tmp_path / ".agent-coordinator-settings").exists()
    assert not (tmp_path / ".coordinator-claude-settings").exists()
    assert not hasattr(r, "fragment")


def test_rerun_is_byte_identical(tmp_path: Path) -> None:
    hia.apply(tmp_path, _env(tmp_path))
    first = _cfg(tmp_path).read_bytes()
    r = hia.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hia.MCP_CURRENT
    assert _cfg(tmp_path).read_bytes() == first


def test_other_servers_and_keys_preserved(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"other": 1, "mcpServers": {"ctx": {"command": "npx", "args": ["x"]}}}))
    r = hia.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hia.MCP_WRITTEN
    got = json.loads(cfg.read_text())
    assert got["other"] == 1
    assert got["mcpServers"] == {"ctx": {"command": "npx", "args": ["x"]}, **OURS}


def test_check_mode_over_a_zero_byte_config_is_would_write_not_current(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    cfg.write_bytes(b"")
    assert hia.apply(tmp_path, _env(tmp_path), check=True).mcp == hia.MCP_WOULD_WRITE
    assert cfg.read_bytes() == b""


@pytest.mark.parametrize("content", ["", "  \n"])
def test_empty_config_is_treated_as_empty_object(tmp_path: Path, content) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    cfg.write_text(content)
    assert hia.apply(tmp_path, _env(tmp_path)).mcp == hia.MCP_WRITTEN
    assert json.loads(cfg.read_text())["mcpServers"] == OURS


def test_equal_existing_entry_is_current_and_untouched(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    original = json.dumps({"mcpServers": OURS})
    cfg.write_bytes(original.encode())
    r = hia.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hia.MCP_CURRENT
    assert cfg.read_bytes() == original.encode()


def test_matching_serverurl_with_extra_keys_is_current_and_untouched(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    original = json.dumps({"mcpServers": {name: {**entry, "disabled": False} for name, entry in OURS.items()}}).encode()
    cfg.write_bytes(original)
    r = hia.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hia.MCP_CURRENT
    assert cfg.read_bytes() == original


@pytest.mark.parametrize(
    "command",
    ["rag/bin/project-rag-mcp", "rag\\bin\\project-rag-mcp.cmd"],
)
@pytest.mark.parametrize("check", [False, True])
def test_rag_stdio_launcher_is_current_and_byte_identical(tmp_path: Path, command: str, check: bool) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    original = json.dumps({"mcpServers": {
        name: {"command": command, "args": ["--server", name], "disabled": False} for name in OURS}}).encode()
    cfg.write_bytes(original)
    r = hia.apply(tmp_path, _env(tmp_path), check=check)
    assert r.mcp == hia.MCP_CURRENT
    assert cfg.read_bytes() == original


@pytest.mark.parametrize(
    "entry",
    [
        {"command": "/usr/bin/project-rag-mcp-evil"},
        {"command": "/x/project-rag-mcp", "args": []},
        {"command": "/x/project-rag-mcp", "args": ["--server", "reference-library"]},
        {"command": "/x/project-rag-mcp", "serverUrl": "http://127.0.0.1:9999/mcp"},
        {"serverUrl": URL},
        {"serverUrl": "http://127.0.0.1:9999/mcp"},
        {"serverUrl": "http://127.0.0.1:9999/mcp", "disabled": False},
        {"command": "project-rag", "args": ["serve"]},
        "http://elsewhere/mcp",
    ],
)
def test_differing_entry_is_drift_never_overwritten(tmp_path: Path, entry) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    original = json.dumps({"mcpServers": {"this-repo": entry}}).encode()
    cfg.write_bytes(original)
    r = hia.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hia.MCP_DRIFT and r.notes
    assert cfg.read_bytes() == original


def test_our_address_under_the_unread_url_key_moves_to_server_url(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    unread = {name: {"url": entry["serverUrl"]} for name, entry in OURS.items()}
    cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}, **unread}}))
    before = cfg.read_bytes()
    assert hia.apply(tmp_path, _env(tmp_path), check=True).mcp == hia.MCP_WOULD_REPAIR
    assert cfg.read_bytes() == before
    assert hia.apply(tmp_path, _env(tmp_path)).mcp == hia.MCP_REPAIRED
    assert json.loads(cfg.read_text())["mcpServers"] == {"other": {"command": "x"}, **OURS}
    assert hia.apply(tmp_path, _env(tmp_path)).mcp == hia.MCP_CURRENT


@pytest.mark.parametrize("retired", [{"serverUrl": URL}, {"url": URL}])
@pytest.mark.parametrize("beside", [{}, OURS])
def test_our_own_single_server_entry_is_removed(tmp_path: Path, retired: dict, beside: dict) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"mcpServers": {"ctx": {"command": "x"}, "project-rag": retired, **beside}}))
    before = cfg.read_bytes()
    assert hia.apply(tmp_path, _env(tmp_path), check=True).mcp == hia.MCP_WOULD_WRITE
    assert cfg.read_bytes() == before
    r = hia.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hia.MCP_WRITTEN and any("example-retrieval-repo entry removed" in n for n in r.notes)
    assert json.loads(cfg.read_text())["mcpServers"] == {"ctx": {"command": "x"}, **OURS}
    assert hia.apply(tmp_path, _env(tmp_path)).mcp == hia.MCP_CURRENT


@pytest.mark.parametrize("entry", [{"serverUrl": "http://127.0.0.1:9999/mcp"}, {"command": "/x/project-rag-mcp", "args": []}])
def test_another_example_retrieval_repo_entry_stays_with_a_note(tmp_path: Path, entry: dict) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"mcpServers": {"project-rag": entry}}))
    r = hia.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hia.MCP_WRITTEN and any("example-retrieval-repo entry left in place" in n for n in r.notes)
    assert json.loads(cfg.read_text())["mcpServers"] == {"project-rag": entry, **OURS}


@pytest.mark.parametrize(
    "original",
    [b"{not json", b"[1, 2]", b'{"mcpServers": []}', b"\xff\xfe\x00"],
)
def test_malformed_config_left_untouched(tmp_path: Path, original) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    cfg.write_bytes(original)
    r = hia.apply(tmp_path, _env(tmp_path))
    assert r.mcp == hia.MCP_MALFORMED and r.notes
    assert cfg.read_bytes() == original


def test_check_mode_writes_nothing(tmp_path: Path) -> None:
    r = hia.apply(tmp_path, _env(tmp_path), check=True)
    assert r.mcp == hia.MCP_WOULD_WRITE
    assert not (tmp_path / ".gemini").exists()
    assert not (tmp_path / ".agent-coordinator-settings").exists()
    assert not (tmp_path / ".coordinator-claude-settings").exists()


def test_check_mode_on_installed_state_leaves_bytes(tmp_path: Path) -> None:
    hia.apply(tmp_path, _env(tmp_path))
    before = _cfg(tmp_path).read_bytes()
    r = hia.apply(tmp_path, _env(tmp_path), check=True)
    assert r.mcp == hia.MCP_CURRENT
    assert _cfg(tmp_path).read_bytes() == before


def test_check_mode_with_foreign_config_leaves_bytes(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.parent.mkdir(parents=True)
    original = b'{"mcpServers": {"ctx": {"command": "x"}}}'
    cfg.write_bytes(original)
    r = hia.apply(tmp_path, _env(tmp_path), check=True)
    assert r.mcp == hia.MCP_WOULD_WRITE
    assert cfg.read_bytes() == original


def test_hooks_json_never_written(tmp_path: Path) -> None:
    hooks = tmp_path / ".gemini" / "config" / "hooks.json"
    hooks.parent.mkdir(parents=True)
    hooks.write_bytes(b'{"hooks": {}}')
    hia.apply(tmp_path, _env(tmp_path))
    assert hooks.read_bytes() == b'{"hooks": {}}'


def test_env_overrides_url(tmp_path: Path) -> None:
    hia.apply(tmp_path, _env(tmp_path, PROJECT_RAG_HTTP_HOST="localhost", PROJECT_RAG_HTTP_PORT="9001"))
    got = json.loads(_cfg(tmp_path).read_text())
    assert got["mcpServers"]["this-repo"]["serverUrl"] == "http://localhost:9001/mcp/this-repo"


def test_config_path_is_the_one_hostplan_names(tmp_path: Path) -> None:
    from coordinator_core.install.host_targets import plan

    r = hia.apply(tmp_path, _env(tmp_path))
    assert r.config_path == plan("agy", tmp_path, _env(tmp_path)).config_path


class FakeAgy:
    """An in-memory agy plugin CLI: list/install/uninstall/enable over rows backed by copied trees."""

    def __init__(self, root: Path, install_enabled: bool = True, fail: str | None = None) -> None:
        self.root, self.rows, self.calls = root, [], []
        self.install_enabled, self.fail = install_enabled, fail

    def __call__(self, argv, env):
        import subprocess

        self.calls.append(argv[1:])
        verb = argv[2]
        if self.fail == verb:
            return subprocess.CompletedProcess(argv, 1, "", f"{verb} boom")
        if verb == "list":
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.rows), "")
        if verb == "install":
            import shutil

            tree = Path(argv[3])
            dest = self.root / "plugins" / "coordinator"
            shutil.rmtree(dest, ignore_errors=True)
            shutil.copytree(tree, dest)
            row = {"name": "coordinator", "enabled": self.install_enabled, "version": json.loads((tree / "plugin.json").read_text())["version"],
                   "path": str(dest), "skills": sorted(c.name for c in (tree / "skills").iterdir())}
            enabled = [r["enabled"] for r in self.rows if r["name"] == "coordinator"]
            if enabled:
                row["enabled"] = enabled[0]
            self.rows = [r for r in self.rows if r["name"] != "coordinator"] + [row]
        elif verb == "uninstall":
            self.rows = [r for r in self.rows if r["name"] != "coordinator"]
        elif verb == "enable":
            for r in self.rows:
                r["enabled"] = True
        return subprocess.CompletedProcess(argv, 0, "ok", "")


def _staged(tmp_path: Path, body: str = "one") -> Path:
    tree = tmp_path / "settings home" / "unimatrix" / "agy-plugin"
    (tree / "skills" / "plan").mkdir(parents=True, exist_ok=True)
    (tree / "skills" / "pickup").mkdir(parents=True, exist_ok=True)
    (tree / "plugin.json").write_text(json.dumps({"name": "coordinator", "version": "1.0.0"}))
    (tree / "skills" / "plan" / "SKILL.md").write_text(f"plan {body}")
    (tree / "skills" / "pickup" / "SKILL.md").write_text("pickup")
    return tree


def _with_cli(tmp_path: Path):
    binary = tmp_path / "bin dir"
    binary.mkdir(exist_ok=True)
    exe = binary / ("agy.exe" if os.name == "nt" else "agy")  # shutil.which on Windows matches PATHEXT suffixes only
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    return _env(tmp_path, PATH=str(binary))


def test_injected_env_without_home_never_reads_the_process_user_bin(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.install import host_targets

    leak = tmp_path / "process-home"
    (leak / ".local" / "bin").mkdir(parents=True)
    exe = leak / ".local" / "bin" / ("agy.exe" if os.name == "nt" else "agy")
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: leak))
    assert host_targets.plan(host_targets.HOST_AGY, None, {"PATH": ""}, "linux").binary is None
    found = host_targets.plan(host_targets.HOST_AGY, None, {"PATH": "", "HOME": str(leak)}, "linux").binary
    assert found is not None and Path(found).parent == leak / ".local" / "bin"


def test_register_installs_once_then_is_current_with_no_second_install(tmp_path: Path) -> None:
    tree, env = _staged(tmp_path), _with_cli(tmp_path)
    fake = FakeAgy(tmp_path / ".gemini" / "config")
    first = hia.register_plugin(tree, tmp_path, env, runner=fake)
    assert first.status == hia.PLUGIN_REGISTERED and first.ok
    assert [c for c in fake.calls if c[1] == "install"] == [["plugin", "install", str(tree)]]
    again = hia.register_plugin(tree, tmp_path, env, runner=fake)
    assert again.status == hia.PLUGIN_CURRENT
    assert len([c for c in fake.calls if c[1] == "install"]) == 1


def test_changed_bytes_reinstall_and_changed_inventory_is_never_current(tmp_path: Path) -> None:
    tree, env = _staged(tmp_path), _with_cli(tmp_path)
    fake = FakeAgy(tmp_path / ".gemini" / "config")
    hia.register_plugin(tree, tmp_path, env, runner=fake)
    (tree / "skills" / "plan" / "SKILL.md").write_text("plan two")
    assert hia.register_plugin(tree, tmp_path, env, check=True, runner=fake).status == hia.PLUGIN_WOULD_REGISTER
    updated = hia.register_plugin(tree, tmp_path, env, runner=fake)
    assert updated.status == hia.PLUGIN_UPDATED
    (tree / "skills" / "extra").mkdir()
    (tree / "skills" / "extra" / "SKILL.md").write_text("x")
    assert hia.register_plugin(tree, tmp_path, env, check=True, runner=fake).status == hia.PLUGIN_WOULD_REGISTER


@pytest.mark.parametrize("rel", ["hooks/hooks.json", "agents/a.md", "rules/r/x.md"])
def test_changed_hook_agent_or_rule_bytes_are_stale_and_reinstall(tmp_path: Path, rel: str) -> None:
    tree, env = _staged(tmp_path), _with_cli(tmp_path)
    staged = tree / rel
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text("one")
    fake = FakeAgy(tmp_path / ".gemini" / "config")
    hia.register_plugin(tree, tmp_path, env, runner=fake)
    assert hia.register_plugin(tree, tmp_path, env, check=True, runner=fake).status == hia.PLUGIN_CURRENT
    staged.write_text("two")
    assert hia.register_plugin(tree, tmp_path, env, check=True, runner=fake).status == hia.PLUGIN_WOULD_REGISTER
    assert hia.register_plugin(tree, tmp_path, env, runner=fake).status == hia.PLUGIN_UPDATED
    assert hia.register_plugin(tree, tmp_path, env, check=True, runner=fake).status == hia.PLUGIN_CURRENT


def test_staged_file_missing_from_the_install_is_stale(tmp_path: Path) -> None:
    tree = _staged(tmp_path)
    (tree / "agents").mkdir()
    (tree / "agents" / "a.md").write_text("a")
    installed = tmp_path / "inst"
    shutil.copytree(tree, installed)
    row = {"name": "coordinator", "enabled": True, "version": "1.0.0", "path": str(installed), "skills": ["pickup", "plan"]}
    assert hia._assess([row], tree) == []
    (installed / "agents" / "a.md").unlink()
    assert hia._assess([row], tree) == ["loaded agents/a.md differs from the staged bytes"]


def test_disabled_copy_is_enabled_and_duplicates_collapse_to_one(tmp_path: Path) -> None:
    tree, env = _staged(tmp_path), _with_cli(tmp_path)
    fake = FakeAgy(tmp_path / ".gemini" / "config", install_enabled=False)
    result = hia.register_plugin(tree, tmp_path, env, runner=fake)
    assert result.status == hia.PLUGIN_REGISTERED and fake.rows[0]["enabled"] is True
    assert ["plugin", "enable", "coordinator"] in fake.calls
    fake.rows.append(dict(fake.rows[0]))
    fake.calls.clear()
    assert hia.register_plugin(tree, tmp_path, env, runner=fake).status == hia.PLUGIN_UPDATED
    assert [c[1] for c in fake.calls if c[1] in ("uninstall", "install")] == ["uninstall", "install"]
    assert len([r for r in fake.rows if r["name"] == "coordinator"]) == 1


def test_unrelated_native_plugins_are_ignored(tmp_path: Path) -> None:
    tree, env = _staged(tmp_path), _with_cli(tmp_path)
    fake = FakeAgy(tmp_path / ".gemini" / "config")
    fake.rows = [{"name": "personal", "enabled": False, "skills": ["mine"]}]
    assert hia.register_plugin(tree, tmp_path, env, runner=fake).ok
    assert fake.rows[0] == {"name": "personal", "enabled": False, "skills": ["mine"]}


@pytest.mark.parametrize("verb", ["list", "install"])
def test_native_failure_is_failed_not_registered(tmp_path: Path, verb: str) -> None:
    tree, env = _staged(tmp_path), _with_cli(tmp_path)
    fake = FakeAgy(tmp_path / ".gemini" / "config", fail=verb)
    result = hia.register_plugin(tree, tmp_path, env, runner=fake)
    assert result.status == hia.PLUGIN_FAILED and not result.ok and verb in result.notes[0]


def test_install_that_leaves_a_different_inventory_is_failed(tmp_path: Path) -> None:
    tree, env = _staged(tmp_path), _with_cli(tmp_path)

    class Lossy(FakeAgy):
        def __call__(self, argv, env):
            out = super().__call__(argv, env)
            for row in self.rows:
                row["skills"] = row["skills"][:1]
            return out

    result = hia.register_plugin(tree, tmp_path, env, runner=Lossy(tmp_path / ".gemini" / "config"))
    assert result.status == hia.PLUGIN_FAILED and "inventory" in result.notes[0]


def test_absent_cli_is_deferred_and_missing_tree_is_failed_and_check_installs_nothing(tmp_path: Path) -> None:
    tree = _staged(tmp_path)
    fake = FakeAgy(tmp_path / ".gemini" / "config")
    assert hia.register_plugin(tree, tmp_path, _env(tmp_path), runner=fake).status == hia.PLUGIN_DEFERRED
    assert fake.calls == []
    assert hia.register_plugin(tmp_path / "nowhere", tmp_path, _with_cli(tmp_path), runner=fake).status == hia.PLUGIN_FAILED
    assert hia.register_plugin(tree, tmp_path, _with_cli(tmp_path), check=True, runner=fake).status == hia.PLUGIN_WOULD_REGISTER
    assert not [c for c in fake.calls if c[1] != "list"]


def test_mutation_switch_refuses_native_registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree, env = _staged(tmp_path), _with_cli(tmp_path)
    fake = FakeAgy(tmp_path / ".gemini" / "config")
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(hia.HostInstallRefused):
        hia.register_plugin(tree, tmp_path, env, runner=fake)
    assert not [c for c in fake.calls if c[1] == "install"]


def test_legacy_path_entry_is_dropped_only_after_verification_and_personal_entries_stay(tmp_path: Path) -> None:
    tree, env = _staged(tmp_path), _with_cli(tmp_path)
    plugins = tmp_path / ".gemini" / "config" / "plugins.json"
    plugins.parent.mkdir(parents=True)
    personal = {"path": str(tmp_path / "mine"), "include_only": ["x"]}
    plugins.write_text(json.dumps({"entries": [{"path": str(tree.parent), "include_only": ["agy-plugin"]}, personal], "keep": 1}))
    failing = FakeAgy(tmp_path / ".gemini" / "config", fail="install")
    assert not hia.register_plugin(tree, tmp_path, env, runner=failing).ok
    assert len(json.loads(plugins.read_text())["entries"]) == 2
    hia.register_plugin(tree, tmp_path, env, runner=FakeAgy(tmp_path / ".gemini" / "config"))
    assert json.loads(plugins.read_text()) == {"entries": [personal], "keep": 1}


@pytest.mark.skipif(shutil.which("agy") is None, reason="agy CLI absent")
def test_real_agy_registers_idempotently_under_a_spaced_home_and_reinstalls_changed_bytes(tmp_path: Path) -> None:
    home = tmp_path / "home with space"
    home.mkdir()
    tree = _staged(tmp_path)
    (tree / "skills" / "plan" / "SKILL.md").write_text("---\nname: plan\ndescription: p\n---\nbody\n")
    (tree / "skills" / "pickup" / "SKILL.md").write_text("---\nname: pickup\ndescription: q\n---\nbody\n")
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    first = hia.register_plugin(tree, home, env)
    assert first.status == hia.PLUGIN_REGISTERED, first.notes
    second = hia.register_plugin(tree, home, env)
    assert second.status == hia.PLUGIN_CURRENT, second.notes
    (tree / "skills" / "plan" / "SKILL.md").write_text("---\nname: plan\ndescription: p\n---\nchanged\n")
    assert hia.register_plugin(tree, home, env).status == hia.PLUGIN_UPDATED
    assert (home / ".gemini" / "config" / "plugins" / "coordinator" / "skills" / "plan" / "SKILL.md").read_text().endswith("changed\n")
