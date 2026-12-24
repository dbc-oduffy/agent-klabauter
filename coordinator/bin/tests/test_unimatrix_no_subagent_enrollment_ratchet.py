"""Ratchet: a subagent-shaped session never enrolls with Unimatrix in any family, and a new enrollment entry must pass session_role.

DR-605 item 3: subagents never register.
"""
import ast
import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix import session_role  # noqa: E402
from _unimatrix.adapters import agy, claude, codex, grok, muse  # noqa: E402

CHILD_CONV = "180186b2-cea8-4c96-891e-a97c84d686a8"
EM_CONV = "82e935ab-0000-4000-8000-000000000001"
UUID_SID = "0194a1b2-c3d4-7e5f-8a6b-0c1d2e3f4a5b"


def _load(filename):
    spec = importlib.util.spec_from_file_location(Path(filename).stem.replace("-", "_"), BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _agy_store(root, conv, data):
    con = sqlite3.connect(root / f"{conv}.db")
    con.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
    con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (data,))
    con.commit()
    con.close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok"))
    for key in ("COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    store = tmp_path / "agy-conversations"
    store.mkdir()
    _agy_store(store, CHILD_CONV, b"\x0a\x10parent_cascade_id\x12\x04abcd")
    _agy_store(store, EM_CONV, b"\x0a\x03model")
    monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(store))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("an enrollment path spawned a process"))
    return tmp_path


def test_agy_sessionstart_refuses_a_child_conversation_and_an_unproven_one(home):
    sess = _load("unimatrix-agy-hook-sessionstart.py")
    unproven = "99999999-2222-4333-8444-555555555555"
    for conv in (CHILD_CONV, unproven):
        assert sess.register({"conversationId": conv, "cwd": str(home)}, 77) is False
    assert not (home / "settings" / "unimatrix").exists()


@pytest.mark.parametrize("lineage", [
    {"rootConversationId": EM_CONV},
    {"parentConversationId": EM_CONV},
])
def test_agy_native_child_sharing_the_root_pid_cannot_enroll_without_store_metadata(home, monkeypatch, lineage):
    sess = _load("unimatrix-agy-hook-sessionstart.py")
    monkeypatch.setattr(sess, "write_rag_markers", lambda *args: pytest.fail("child passed the role gate"))
    fresh_child = "99999999-2222-4333-8444-555555555555"
    assert sess.register({"conversationId": fresh_child, "cwd": str(home), **lineage}, 77) is False
    assert not (home / "settings" / "unimatrix").exists()


def test_agy_em_conversation_is_not_refused_by_the_role_gate(home):
    sess = _load("unimatrix-agy-hook-sessionstart.py")
    assert sess._child_session({"conversationId": EM_CONV}) is False
    assert sess._child_session({"conversationId": EM_CONV, "agentId": "sub"}) is True


def test_codex_sessionstart_refuses_a_spawned_child_thread_and_registers_nothing(home):
    hook = _load("unimatrix-codex-hook-sessionstart.py")
    peers = home / "peers.json"
    for payload in ({"session_id": "t1", "source": {"subagent": {"parent": "p"}}},
                    {"session_id": "t1", "agent_id": "child", "source": "cli"},
                    {"session_id": "t1", "parent_session_id": "p", "source": "cli"},
                    {"session_id": "t1"}):
        assert hook._not_em(payload) is True
        out = hook.run(payload, peers, home / "registry")
        assert out is None or "bound to Codex thread" not in out.get("systemMessage", "")
    assert not peers.exists()
    assert hook._not_em({"session_id": "t1", "source": "cli"}) is False


def test_codex_hook_payload_takes_its_launch_source_from_the_transcript(home):
    transcript = home / "rollout.jsonl"
    meta = {"type": "session_meta", "payload": {"id": "t1", "source": "cli", "thread_source": "user"}}
    transcript.write_text(json.dumps(meta) + "\n")
    hook_payload = {"session_id": "t1", "source": "startup", "transcript_path": str(transcript)}
    assert session_role.may_enroll("codex", hook_payload) is True
    meta["payload"]["source"] = {"subagent": {"other": "guardian"}}
    meta["payload"]["thread_source"] = "guardian_review"
    transcript.write_text(json.dumps(meta) + "\n")
    assert session_role.may_enroll("codex", hook_payload) is False


def test_vibe_sessionstart_refuses_a_subagent_and_writes_nothing(home):
    hook = _load("unimatrix-vibe-hook-sessionstart.py")
    peers = home / "peers.json"
    for payload in ({"session_id": "s1", "agent_id": "a"}, {"session_id": "s1", "parent_session_id": "p"}, {}):
        assert hook._not_em(payload) is True
        assert hook.run(payload, peers, home / "registry") is None
    assert not peers.exists()
    assert hook._not_em({"session_id": "s1"}) is False


def test_muse_refuses_a_subagent_at_register_and_at_the_leg_hook(home, monkeypatch):
    payload = {"session_id": UUID_SID, "hook_event_name": "SessionStart", "agent_id": "sub"}
    assert muse.register_identity(payload, home / "no-engine") is None
    monkeypatch.setattr(muse, "_session_hint", lambda env: UUID_SID)
    monkeypatch.setattr(muse, "_native_record", lambda sid: pytest.fail("reached past the role gate"))
    monkeypatch.setattr(muse, "_write_leg", lambda *a, **k: pytest.fail("a subagent leg was written"))
    emitted = []
    muse.handle_hook(payload, emitted.append)
    muse.handle_hook({**payload, "agent_id": "", "parent_session_id": "p"}, emitted.append)
    assert emitted == []


def test_muse_launcher_enrollment_refuses_a_worker_environment(home, monkeypatch):
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    monkeypatch.setattr(muse, "_sid_for_pid", lambda pid: UUID_SID)
    monkeypatch.setattr(muse, "_write_leg", lambda *a, **k: pytest.fail("a worker leg was written"))
    import os
    assert muse.enroll_launched(os.getpid(), parent_of=lambda pid: os.getpid()) is None


@pytest.mark.parametrize("kind", ["subagent", "subagent_fork", "subagent_resume", ""])
def test_grok_discovery_lists_no_row_for_a_subagent_or_a_session_without_a_native_kind(home, kind):
    import os
    cwd = str(home)
    path = grok.session_updates_path(home / "grok", cwd, "kid").with_name("summary.json")
    path.parent.mkdir(parents=True)
    if kind:
        path.write_text(json.dumps({"info": {"cwd": cwd, "id": "kid"}, "session_kind": kind}))
    (home / "grok" / "active_sessions.json").write_text(
        json.dumps([{"cwd": cwd, "pid": os.getpid(), "session_id": "kid"}]))
    assert grok.discover_peers(home / "grok") == []


def test_claude_and_codex_adapters_enroll_only_an_em_shaped_payload():
    assert claude.ClaudeAdapter().may_enroll({"session_id": "s"}, {}) is True
    assert claude.ClaudeAdapter().may_enroll({"session_id": "s", "agent_id": "a"}, {}) is False
    assert claude.ClaudeAdapter().may_enroll({"session_id": "s"}, {"COORDINATOR_PARENT_SESSION_ID": "p"}) is False
    assert codex.CodexAdapter().may_enroll({"session_id": "t", "source": "cli"}, {}) is True
    assert codex.CodexAdapter().may_enroll({"session_id": "t", "source": {"subagent": {}}}, {}) is False


def test_reap_removes_a_child_conversations_leg_and_keeps_every_other(home):
    state = home / "agy-legs"
    state.mkdir()
    unreadable = "99999999-2222-4333-8444-555555555555"
    for conv in (CHILD_CONV, EM_CONV, unreadable):
        (state / f"{conv}.json").write_text(json.dumps({"conversation": conv}))
    assert agy.reap_child_legs(state) == [CHILD_CONV]
    assert sorted(p.stem for p in state.glob("*.json")) == sorted([EM_CONV, unreadable])


def test_sessionstart_reap_drops_the_child_leg_record_and_peer_row(home):
    sess = _load("unimatrix-agy-hook-sessionstart.py")
    state = Path(sess.load_sibling("unimatrix-roster").settings_home()) / "unimatrix" / "agy-legs"
    state.mkdir(parents=True)
    (state / f"{CHILD_CONV}.json").write_text(json.dumps({"conversation": CHILD_CONV}))
    dropped = []

    class Hook:
        @staticmethod
        def drop_peer_rows(peers_file, targets):
            dropped.append(set(targets))
            return sorted(targets)

    assert sess.reap_dead_peers(Hook, home / "peers.json", keep=EM_CONV) == [CHILD_CONV]
    assert dropped == [{CHILD_CONV}] and not (state / f"{CHILD_CONV}.json").exists()


def test_pretool_delivers_nothing_to_a_child_conversation_and_still_serves_an_em(home, monkeypatch):
    pre = _load("unimatrix-agy-hook-pretool.py")
    served = []
    monkeypatch.setattr(pre, "spool_steps", lambda conv, state=None: served.append(conv) or [{"systemMessage": {"systemMessage": "hi"}}])
    monkeypatch.setattr(pre, "log_hook", lambda *a, **k: None)
    monkeypatch.setattr(pre, "_advisory_reply", lambda conv: {})
    assert pre.pre_invocation_reply({"conversationId": CHILD_CONV}) == {}
    assert served == []
    assert pre.pre_invocation_reply({"conversationId": EM_CONV}) == {"injectSteps": [{"systemMessage": {"systemMessage": "hi"}}]}
    assert served == [EM_CONV]


def test_router_and_roster_passes_reap_a_child_leg_record(home):
    state = home / "agy-legs"
    state.mkdir()
    for conv in (CHILD_CONV, EM_CONV):
        (state / f"{conv}.json").write_text(json.dumps({"conversation": conv}))
    router = _load("unimatrix-peer-router.py")
    assert router.reap_child_leg_records(state) == [CHILD_CONV]
    assert [p.stem for p in state.glob("*.json")] == [EM_CONV]
    roster = _load("unimatrix-roster.py")
    (state / f"{CHILD_CONV}.json").write_text(json.dumps({"conversation": CHILD_CONV}))
    said = []
    monkeypatch_home = home / "settings"
    (monkeypatch_home / "unimatrix").mkdir(parents=True)
    (monkeypatch_home / "unimatrix" / "agy-legs").mkdir()
    (monkeypatch_home / "unimatrix" / "agy-legs" / f"{CHILD_CONV}.json").write_text("{}")
    roster.reap_child_agy_legs(said.append)
    assert said == [f"reaped agy child leg {CHILD_CONV}"]


ENROLLING_CALLS = {"register_current", "register_peer", "_write_leg", "bind_peer", "register_external_session"}
GATES = ("may_enroll", "_child_session", "_not_em", "_is_child")
HELPERS = {
    ("unimatrix-agy-hook-sessionstart.py", "bind_peer"): {"register"},
    ("unimatrix-agy-hook-sessionstart.py", "register_external_session"): {"register"},
    ("unimatrix-codex-hook-sessionstart.py", "_register"): {"run", "bind_thread"},
    ("unimatrix-vibe-hook-sessionstart.py", "_register"): {"run"},
    ("unimatrix-codex-hook-sessionstart.py", "recover_bound_peer"): set(),
}


def _functions(path):
    source = path.read_text(encoding="utf-8")
    out = {}
    for node in ast.parse(source).body:
        members = node.body if isinstance(node, ast.ClassDef) else [node]
        for member in members:
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                calls = {c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", None)
                         for c in ast.walk(member) if isinstance(c, ast.Call)}
                text = ast.get_source_segment(source, member)
                out[member.name] = (calls, any(g in text for g in GATES))
    return out


def _entry_files():
    return sorted(BIN.glob("unimatrix-*-hook-sessionstart.py")) + sorted((BIN / "_unimatrix" / "adapters").glob("*.py"))


def test_every_function_that_enrolls_passes_session_role_or_is_a_listed_gated_helper():
    ungated = []
    for path in _entry_files():
        functions = _functions(path)
        for name, (calls, gated) in functions.items():
            if not calls & ENROLLING_CALLS or gated or (path.name, name) in HELPERS:
                continue
            ungated.append(f"{path.name}::{name}")
    assert not ungated, f"an enrollment entry skips session_role.may_enroll: {ungated}"


def test_helpers_are_called_only_from_gated_functions():
    for (filename, helper), allowed in HELPERS.items():
        functions = _functions(BIN / filename)
        assert helper in functions, f"{filename}::{helper} is gone; update HELPERS"
        callers = {name for name, (calls, _) in functions.items() if helper in calls and name != helper}
        assert callers <= allowed, f"{filename}::{helper} called from ungated {sorted(callers - allowed)}"
        for caller in callers:
            assert functions[caller][1], f"{filename}::{caller} calls {helper} without a session_role gate"


def _register_peer_calls_without_role():
    missing = []
    for path in sorted(BIN.glob("*.py")) + sorted((BIN / "_unimatrix").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "register_peer" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name == "register_peer" and not any(k.arg == "role" for k in node.keywords):
                missing.append(f"{path.name}:{node.lineno}")
    return missing


def test_every_register_peer_call_carries_a_role_keyword():
    assert _register_peer_calls_without_role() == []


def test_agy_bind_peer_stamps_the_session_role_on_the_row(home, monkeypatch):
    sess = _load("unimatrix-agy-hook-sessionstart.py")
    seen = {}

    class Hook:
        @staticmethod
        def settings_home():
            return home

        @staticmethod
        def register_peer(peers_file, name, vendor, target, *a, **kw):
            seen.update(kw)
            return "added"

    class Router:
        @staticmethod
        def readable_peer_name(vendor, conv, cwd):
            return "agy-x"

        @staticmethod
        def default_peers_file():
            return home / "peers.json"

    record = home / "leg.json"
    record.write_text(json.dumps({"cwd": str(home)}))
    monkeypatch.setattr(sess, "load_sibling", lambda n: Router if n == "unimatrix-peer-router" else Hook)
    monkeypatch.setattr(sess, "reap_dead_peers", lambda *a, **k: [])
    assert sess.bind_peer(EM_CONV, record, {"conversationId": EM_CONV}) == "added"
    assert seen["role"] == "em"
    assert sess.bind_peer(CHILD_CONV, record, {"conversationId": CHILD_CONV}) == "added"
    assert seen["role"] == "agent"


def test_grok_discovery_and_the_launched_codex_bind_stay_behind_the_gate():
    grok_source = (BIN / "_unimatrix" / "adapters" / "grok.py").read_text(encoding="utf-8")
    discover = ast.get_source_segment(grok_source, next(
        n for n in ast.parse(grok_source).body if isinstance(n, ast.FunctionDef) and n.name == "discover_peers"))
    assert "_root_em(" in discover
    assert "may_enroll(" in ast.get_source_segment(grok_source, next(
        n for n in ast.parse(grok_source).body if isinstance(n, ast.FunctionDef) and n.name == "_root_em"))
