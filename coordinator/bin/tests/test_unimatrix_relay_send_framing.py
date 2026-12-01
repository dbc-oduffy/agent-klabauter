"""The relay's send verbs refuse unframed or malformed stdin loudly and still deliver a real frame."""
import importlib.util
import io
import json
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
FRAME = json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}).encode() + b"\n"


@pytest.fixture
def relay(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    spec = importlib.util.spec_from_file_location("unimatrix_relay_send_framing", BIN / "unimatrix-relay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    wrote = []
    monkeypatch.setattr(mod, "_session_path", lambda *a, **k: "/sock")
    monkeypatch.setattr(mod, "annotate_sender_role", lambda line: line)
    monkeypatch.setattr(mod, "_write_line", lambda path, line: wrote.append(line))
    monkeypatch.setattr(mod, "record_delivery", lambda row: None)
    mod.wrote = wrote
    return mod


def stdin(mod, monkeypatch, data):
    class Stdin:
        buffer = io.BytesIO(data)

    monkeypatch.setattr(mod.sys, "stdin", Stdin)


@pytest.mark.parametrize("raw", [b"hello there\n", b"[1]\n", b'{"message": "text"}\n', b'{"type": "user"}\n', b"\n"])
def test_send_refuses_unframed_stdin_with_a_pointer_and_writes_nothing(relay, monkeypatch, raw):
    stdin(relay, monkeypatch, raw)
    with pytest.raises(SystemExit) as exc:
        relay.send(7)
    assert "unimatrix-send.py" in str(exc.value.code)
    assert relay.wrote == []


def test_send_delivers_a_framed_message(relay, monkeypatch):
    stdin(relay, monkeypatch, FRAME)
    relay.send(7)
    assert relay.wrote == [FRAME]


def test_send_batch_refuses_an_unframed_line_per_line_and_still_delivers_framed_ones(relay, monkeypatch, capsys):
    stdin(relay, monkeypatch, b'{"m": "x"}\n\n' + FRAME + b"plain text\n" + FRAME)
    relay.send_batch(7)
    replies = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert [r["ok"] for r in replies] == [False, False, True, False, True]
    assert "unimatrix-send.py" in replies[0]["error"]
    assert relay.wrote == [FRAME, FRAME]


@pytest.fixture
def fake_home(relay, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(relay.Path, "home", classmethod(lambda cls: home))
    return home


def test_settings_home_unset_prefers_new_and_falls_back_to_legacy_only_while_new_is_absent(relay, fake_home):
    assert relay._default_settings_home(None) == fake_home / ".agent-coordinator-settings"
    (fake_home / ".coordinator-claude-settings").mkdir()
    assert relay._default_settings_home(None) == fake_home / ".coordinator-claude-settings"
    (fake_home / ".agent-coordinator-settings").mkdir()
    assert relay._default_settings_home(None) == fake_home / ".agent-coordinator-settings"


def test_settings_home_legacy_env_is_redirected_only_once_new_exists_and_other_env_is_kept(relay, fake_home, tmp_path):
    legacy = fake_home / ".coordinator-claude-settings"
    assert relay._default_settings_home(str(legacy)) == legacy
    (fake_home / ".agent-coordinator-settings").mkdir()
    assert relay._default_settings_home(str(legacy)) == fake_home / ".agent-coordinator-settings"
    other = tmp_path / "elsewhere"
    assert relay._default_settings_home(str(other)) == other
