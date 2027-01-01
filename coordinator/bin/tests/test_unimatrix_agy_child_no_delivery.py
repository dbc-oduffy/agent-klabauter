"""agy PreInvocation never delivers to a proven invoke_subagent child; the send roster can show each row's role."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_t", BIN / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def hook():
    return _load("unimatrix-agy-hook-pretool")


def _store(root: Path, conv: str, blob: bytes) -> None:
    root.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(root / f"{conv}.db")
    con.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
    con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (blob,))
    con.commit()
    con.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = tmp_path / "conversations"
    monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(store))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    return store


def _run(hook, monkeypatch, conv):
    calls = []
    monkeypatch.setattr(hook, "spool_steps", lambda c, state=None: calls.append(c) or [{"systemMessage": {"systemMessage": "hi"}}])
    return hook.pre_invocation_reply({"conversationId": conv}), calls


def test_child_conversation_gets_no_delivery_and_a_refusal_line(hook, env, monkeypatch, tmp_path):
    _store(env, "childconv", b"\x0a\x10parent_cascade_id\x12abc")
    path = tmp_path / "settings" / "unimatrix" / "agy-legs" / "childconv.log"
    path.parent.mkdir(parents=True)
    path.write_text("")  # a proven child never creates a log; an existing one takes the line
    out, calls = _run(hook, monkeypatch, "childconv")
    assert out == {} and calls == []
    assert "child-refused childconv" in path.read_text()


def test_child_refusal_never_creates_a_child_log(hook, env, monkeypatch, tmp_path):
    _store(env, "childconv", b"\x0a\x10parent_cascade_id\x12abc")
    out, calls = _run(hook, monkeypatch, "childconv")
    assert out == {} and calls == []
    assert not (tmp_path / "settings" / "unimatrix" / "agy-legs" / "childconv.log").exists()


def test_top_level_conversation_still_receives(hook, env, monkeypatch):
    _store(env, "emconv", b"\x0a\x04plain metadata")
    out, calls = _run(hook, monkeypatch, "emconv")
    assert calls == ["emconv"] and out["injectSteps"]


def test_unreadable_store_is_not_proof_of_a_child(hook, env, monkeypatch):
    out, calls = _run(hook, monkeypatch, "nostore")
    assert calls == ["nostore"] and out["injectSteps"]


def test_roles_column_is_opt_in_and_classifies_the_leg(env, tmp_path, monkeypatch, capsys):
    send = _load("unimatrix-send")
    legs = tmp_path / "settings" / "unimatrix" / "agy-legs"
    legs.mkdir(parents=True)
    (legs / "emconv.json").write_text(json.dumps({"name": "agy-x-1-on-box", "conversation": "emconv"}))
    _store(env, "emconv", b"\x0a\x04plain metadata")
    monkeypatch.setattr(send, "_sibling", lambda f, m: type("R", (), {"delivery_settings_home": staticmethod(lambda: tmp_path / "settings")}))
    assert send._role_cell("agy-x-1-on-box", "agy") == "em"
    assert send._role_cell("agy-x-1-on-box", "claude") == "-"
    assert send._role_cell("unknown-name", "agy") == "-"
    send._SHOW_ROLES = False
    send._print_rows([("n", "b", "yes", "agy", "live", "yes", "-")])
    assert capsys.readouterr().out.splitlines()[0].endswith("PENDING")
    send._SHOW_ROLES = True
    try:
        send._print_rows([("agy-x-1-on-box", "b", "yes", "agy", "live", "yes", "-")])
    finally:
        send._SHOW_ROLES = False
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].endswith("PENDING\tROLE") and lines[1].endswith("\tem")
