"""Tests for the durable roster and BridgeMessage contract."""
from __future__ import annotations

import json

import pytest

from coordinator_core.agent_pipe import roster
from coordinator_core.agent_pipe.contract import BridgeMessage, PipeMessage, peers_path, roster_path, routes_path
from pathlib import Path


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))


def test_paths_under_settings_home(tmp_path: Path) -> None:
    assert roster_path() == tmp_path / "agent-pipe" / "roster.json"
    assert routes_path() == tmp_path / "agent-pipe" / "routes.json"


def test_resolve_unbound_is_none_and_list_empty() -> None:
    assert roster.resolve("nobody") is None
    assert roster.list() == {}


def test_bind_then_rebind_resolves_to_new_id() -> None:
    roster.bind("em", "claude", "sess-1", token="tok-1")
    roster.bind("em", "claude", "sess-2", token="tok-2")
    b = roster.resolve("em")
    assert b["id"] == "sess-2" and b["token"] == "tok-2"
    assert list(roster.list()) == ["em"]


def test_codex_binding_carries_argv_and_token_optional() -> None:
    roster.bind("cx", "codex", "thr-1", argv=["codex", "app-server"])
    b = roster.resolve("cx")
    assert b["argv"] == ["codex", "app-server"] and b["token"] is None


def test_bind_rejects_bad_kind_name_and_id() -> None:
    with pytest.raises(ValueError):
        roster.bind("x", "slack", "1")
    with pytest.raises(ValueError):
        roster.bind("../x", "claude", "1")
    with pytest.raises(ValueError):
        roster.bind("x", "claude", "")


def test_write_is_atomic_json_and_leaves_no_temp(tmp_path: Path) -> None:
    roster.bind("a", "agy", "c1")
    assert json.loads(roster_path().read_text(encoding="utf-8"))["a"]["kind"] == "agy"
    assert [p.name for p in roster_path().parent.iterdir()] == ["roster.json"]


def _write_peers(tmp_path, rows) -> None:
    p = peers_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"peers": rows}), encoding="utf-8")


def test_peers_path_is_the_router_default(tmp_path: Path) -> None:
    assert peers_path() == tmp_path / "unimatrix" / "peers.json"


def test_hook_bound_codex_peer_resolves_to_codex_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.agent_pipe.codex import CodexAdapter

    monkeypatch.setattr(CodexAdapter, "proxy_argv", lambda self: ["codex", "app-server", "proxy"])
    _write_peers(tmp_path, [{"name": "cx-1a", "vendor": "codex", "target": "thr-9"}])
    b = roster.resolve("cx-1a")
    assert b == {"kind": "codex", "id": "thr-9", "token": None, "argv": ["codex", "app-server", "proxy"]}
    assert "cx-1a" in roster.list()


def test_codex_peer_argv_without_fnm_alias_comes_from_home_local_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    exe = home / ".local" / "bin" / "codex"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    exe.chmod(0o755)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    for key in ("npm_config_prefix", "NPM_CONFIG_PREFIX", "COORDINATOR_CODEX_CLI"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FNM_DIR", str(tmp_path / "nofnm"))
    monkeypatch.setenv("PATH", str(tmp_path / "emptypath"))
    monkeypatch.setattr("sys.platform", "darwin")
    _write_peers(tmp_path, [{"name": "cx-2", "vendor": "codex", "target": "thr-3"}])
    argv = roster.resolve("cx-2")["argv"]
    assert argv == [str(exe), "app-server", "proxy"]


def _fnm_tree_without_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_codex: bool) -> list[str]:
    home = tmp_path / "home"
    install = home / ".local" / "share" / "fnm" / "node-versions" / "v22.1.0" / "installation"
    node = install / "bin" / "node"
    node.parent.mkdir(parents=True)
    node.write_text("")
    js = install / "lib" / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    if with_codex:
        js.parent.mkdir(parents=True)
        js.write_text("")
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    for key in ("npm_config_prefix", "NPM_CONFIG_PREFIX", "COORDINATOR_CODEX_CLI", "FNM_DIR", "XDG_DATA_HOME"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "emptypath"))
    monkeypatch.setattr("sys.platform", "darwin")
    _write_peers(tmp_path, [{"name": "cx-3", "vendor": "codex", "target": "thr-4"}])
    return [str(node), str(js)]


def test_codex_peer_under_fnm_tree_without_default_alias_gets_app_server_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = _fnm_tree_without_default(tmp_path, monkeypatch, with_codex=True)
    b = roster.resolve("cx-3")
    assert b["argv"] == [*prefix, "app-server", "proxy"]
    assert "argv_error" not in b


def test_codex_peer_miss_records_argv_error_and_keeps_argv_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fnm_tree_without_default(tmp_path, monkeypatch, with_codex=False)
    b = roster.resolve("cx-3")
    assert b["argv"] is None
    assert b["argv_error"].startswith("CodexUnavailable:")


@pytest.mark.parametrize("vendor", ["agy", "grok"])
def test_peer_row_for_agy_and_grok_resolves_to_its_kind(tmp_path: Path, vendor) -> None:
    _write_peers(tmp_path, [{"name": f"{vendor}-1", "vendor": vendor, "target": "conv-7"}])
    assert roster.resolve(f"{vendor}-1") == {"kind": vendor, "id": "conv-7", "token": None, "argv": None}
    assert roster.list()[f"{vendor}-1"]["kind"] == vendor


def test_agy_and_grok_peers_coexist_in_one_peers_file(tmp_path: Path) -> None:
    _write_peers(
        tmp_path,
        [{"name": "a", "vendor": "agy", "target": "c1"}, {"name": "g", "vendor": "grok", "target": "c2"}],
    )
    assert roster.resolve("a")["kind"] == "agy" and roster.resolve("g")["kind"] == "grok"


def test_roster_entry_shadows_peers_row(tmp_path: Path) -> None:
    _write_peers(tmp_path, [{"name": "em", "vendor": "codex", "target": "thr-old"}])
    roster.bind("em", "claude", "sess-1")
    assert roster.resolve("em")["kind"] == "claude"


def test_peers_rows_unknown_vendor_or_malformed_are_ignored(tmp_path: Path) -> None:
    _write_peers(tmp_path, [{"name": "a", "vendor": "slack", "target": "t"}, {"name": "b", "vendor": "codex"}, "junk"])
    assert roster.resolve("a") is None and roster.resolve("b") is None
    peers_path().write_text("{not json", encoding="utf-8")
    assert roster.resolve("a") is None


@pytest.mark.parametrize("provider", ["agy", "grok", "codex"])
def test_registered_session_resolves_to_its_provider_kind(provider, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.agent_pipe.codex import CodexAdapter
    from coordinator_core.session import host_session_registry

    monkeypatch.setattr(CodexAdapter, "proxy_argv", lambda self: ["codex", "proxy"])
    row = {"provider": provider, "session_id": "sid-1"}
    monkeypatch.setattr(host_session_registry, "lookup", lambda name: row if name == "sid-1" else None)
    monkeypatch.setattr(host_session_registry, "snapshot", lambda: {"sid-1": row})
    b = roster.resolve("sid-1")
    assert b["kind"] == provider and b["id"] == "sid-1"
    assert (b["argv"] == ["codex", "proxy"]) == (provider == "codex")
    assert roster.list()["sid-1"]["kind"] == provider


@pytest.mark.parametrize("provider", ["agy", "grok"])
def test_registered_session_resolves_by_its_roster_name(provider, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import host_session_registry

    name = f"repo-{provider}-box-3"
    live = {"provider": provider, "session_id": "11111111-1111-4111-8111-111111111111", "name": name}
    other = {"provider": provider, "session_id": "22222222-2222-4222-8222-222222222222", "name": "other"}
    monkeypatch.setattr(host_session_registry, "lookup", lambda key: None)
    monkeypatch.setattr(host_session_registry, "snapshot", lambda: {r["session_id"]: r for r in (other, live)})
    b = roster.resolve(name)
    assert b["kind"] == provider and b["id"] == live["session_id"]
    assert roster.resolve("nobody-grok-box-9") is None


def test_duplicate_roster_name_resolves_to_lowest_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import host_session_registry

    hi = {"provider": "grok", "session_id": "bbbbbbbb-1111-4111-8111-111111111111", "name": "dup"}
    lo = {"provider": "agy", "session_id": "aaaaaaaa-1111-4111-8111-111111111111", "name": "dup"}
    monkeypatch.setattr(host_session_registry, "lookup", lambda key: None)
    monkeypatch.setattr(host_session_registry, "snapshot", lambda: {r["session_id"]: r for r in (hi, lo)})
    b = roster.resolve("dup")
    assert b["id"] == lo["session_id"] and b["kind"] == "agy"


def test_registered_session_without_known_provider_stays_codex(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import host_session_registry

    monkeypatch.setattr(host_session_registry, "lookup", lambda name: {"session_id": "s"})
    assert roster.resolve("s")["kind"] == "codex"


def test_bridge_message_line_labels_and_drops_none() -> None:
    m = BridgeMessage("m1", "em", "claude", "cx", "hi\nthere", "2026-11-04T00:00:00Z", origin="bridge", label="from em (claude)")
    d = json.loads(m.to_json_line())
    assert d["label"] == "from em (claude)" and d["content"] == "hi\nthere" and "\n" not in m.to_json_line()
    bare = json.loads(BridgeMessage("m2", "em", "claude", "cx", "x", "t").to_json_line())
    assert "origin" not in bare and "label" not in bare


def test_pipe_message_line_unchanged() -> None:
    line = PipeMessage("m", "antigravity", "c", "s", "x", "t").to_json_line()
    assert line == '{"id":"m","sender_agent":"antigravity","sender_conversation":"c","to_session":"s","content":"x","ts":"t"}'
