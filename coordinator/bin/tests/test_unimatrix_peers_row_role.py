"""register_peer stamps role "em" on the row and refuses any other role without touching peers.json; legacy_row_is_em reads the session record."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix import session_role as sr  # noqa: E402


def _load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), BIN / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook = _load("unimatrix-codex-hook-sessionstart")


def test_em_row_carries_role(tmp_path):
    peers = tmp_path / "peers.json"
    assert hook.register_peer(peers, "n", "codex", "t1", role="em") == "added"
    assert json.loads(peers.read_text())[0]["role"] == "em"


@pytest.mark.parametrize("role", ["agent", "subagent", "worker", "", None])
def test_non_em_role_is_refused_and_peers_file_untouched(tmp_path, role):
    peers = tmp_path / "peers.json"
    peers.write_text(json.dumps([{"name": "a", "vendor": "agy", "target": "c1", "role": "em"}]))
    before = peers.read_bytes()
    assert hook.register_peer(peers, "n", "codex", "t1", role=role) == "not-em"
    assert peers.read_bytes() == before


def test_non_em_role_on_absent_file_creates_nothing(tmp_path):
    peers = tmp_path / "sub" / "peers.json"
    assert hook.register_peer(peers, "n", "codex", "t1", role="agent") == "not-em"
    assert not peers.exists() and not peers.parent.exists()


def test_role_is_required():
    with pytest.raises(TypeError):
        hook.register_peer("p.json", "n", "codex", "t1")


def test_peer_role_classifies_like_classify():
    assert sr.peer_role("claude", {"session_id": "s1"}, env={}) == "em"
    assert sr.peer_role("claude", {"session_id": "s1", "agent_id": "a"}, env={}) == "agent"
    assert sr.peer_role("codex", {"session_id": "t"}, env={}, thread_source="cli") == "em"
    assert sr.peer_role("codex", {"session_id": "t"}, env={}) == "agent"


def test_legacy_row_is_em_reads_the_session_record(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    directory = tmp_path / "host-sessions" / "codex"
    directory.mkdir(parents=True)
    row = {"name": "n", "vendor": "codex", "target": "t1"}
    assert hook.legacy_row_is_em(row) is False  # record absent
    (directory / "t1.json").write_text(json.dumps({"role": "em"}))
    assert hook.legacy_row_is_em(row) is True
    (directory / "t1.json").write_text(json.dumps({"role": "worker"}))
    assert hook.legacy_row_is_em(row) is False
    (directory / "t1.json").write_text(json.dumps({"role": "em", "parent_session_id": "p"}))
    assert hook.legacy_row_is_em(row) is False
    assert hook.legacy_row_is_em({"vendor": "codex", "target": "../x"}) is False
    assert hook.legacy_row_is_em("junk") is False
