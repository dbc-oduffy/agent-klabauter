"""Peer relay: participants address each other by roster name; no Claude session is in the path."""
from __future__ import annotations

import json
import sys

import pytest

from coordinator_core.agent_pipe import peer
from coordinator_core.agent_pipe.contract import mailbox_path
from coordinator_core.agent_pipe.tests.fixtures.fake_peer import SCRIPT, FakePeerAdapter, conversation_of
from coordinator_core.session import core
from pathlib import Path

pytestmark = pytest.mark.complete

LOG = "peer-log"
READY = "ready"  # a resume peer's first run must emit a message so its conversation id is known


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("FAKE_PEER_ALWAYS", raising=False)
    return tmp_path / "home"


def stdin_peer(name, opening: str = "", prompt: str = ""):
    argv = [sys.executable, SCRIPT, "stdin", name, opening]
    return peer.Participant(name, FakePeerAdapter(name, "stdin"), prompt, peer.STDIN, argv)


def resume_peer(name, opening=READY):
    return peer.Participant(name, FakePeerAdapter(name, "resume"), opening, peer.RESUME)


def lines(session):
    path = mailbox_path(session)
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def contents(session=LOG):
    return [(m["sender_agent"], m["content"]) for m in lines(session) if m["content"] != READY]


def assert_no_pid_alive(result) -> None:
    assert result.pids
    assert not [pid for pid in result.pids if core.pid_alive(pid)]


def test_stdin_peer_to_resume_peer_and_back(home) -> None:
    a = stdin_peer("agy1", opening="@codex1 hello")
    b = resume_peer("codex1")
    result = peer.relay([a, b], idle=0.4)
    assert contents() == [
        ("agy1", "@codex1 hello"),
        ("codex1", "@agy1 echo:hello"),
        ("agy1", "got:echo:hello"),
    ]
    assert result.hops == 2
    assert result.stopped_by == "quiet"
    assert result.conversations == {"agy1": conversation_of("agy1"), "codex1": conversation_of("codex1")}
    assert_no_pid_alive(result)


def test_resume_peer_to_resume_peer_exits_without_idle_wait(home) -> None:
    result = peer.relay([resume_peer("c1", "@c2 ping"), resume_peer("c2")], idle=60)
    assert contents() == [("c1", "@c2 ping"), ("c2", "@c1 echo:ping"), ("c1", "got:echo:ping")]
    assert result.stopped_by == "exited"
    assert_no_pid_alive(result)


def test_stdin_peer_to_stdin_peer(home) -> None:
    result = peer.relay([stdin_peer("a1", "@a2 yo"), stdin_peer("a2")], idle=0.4)
    assert contents() == [("a1", "@a2 yo"), ("a2", "@a1 echo:yo"), ("a1", "got:echo:yo")]
    assert_no_pid_alive(result)


def test_participant_prompt_is_the_first_stdin_turn(home) -> None:
    result = peer.relay([stdin_peer("a1", prompt="[from boss] work")], idle=0.3)
    assert contents() == [("a1", "@boss echo:work")]
    assert_no_pid_alive(result)


def test_message_to_claude_observer_lands_in_its_mailbox_and_log(home) -> None:
    result = peer.relay([resume_peer("codex1", "@claude1 done")], observers={"claude1": "sess9"})
    assert contents("sess9") == [("codex1", "@claude1 done")]
    assert contents() == [("codex1", "@claude1 done")]
    assert result.hops == 0
    assert_no_pid_alive(result)


def test_unaddressed_and_unknown_targets_are_logged_not_routed(home) -> None:
    result = peer.relay([resume_peer("c1", "@nobody hi"), resume_peer("c2", "plain")])
    assert sorted(contents()) == [("c1", "@nobody hi"), ("c2", "plain")]
    assert result.hops == 0
    assert_no_pid_alive(result)


def test_self_address_is_not_routed(home) -> None:
    result = peer.relay([resume_peer("c1", "@c1 me")])
    assert contents() == [("c1", "@c1 me")]
    assert result.hops == 0


def test_hop_limit_stops_a_ping_pong_and_reaps_children(home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_PEER_ALWAYS", "1")
    result = peer.relay([resume_peer("c1", "@c2 x"), resume_peer("c2")], max_hops=3)
    assert result.stopped_by == "hop_limit"
    assert result.hops == 3
    assert_no_pid_alive(result)


def test_deadline_kills_a_child_that_never_exits(home) -> None:
    result = peer.relay([stdin_peer("a1")], idle=60, deadline=0.5)
    assert result.stopped_by == "deadline"
    assert_no_pid_alive(result)


def test_duplicate_names_and_observer_clash_are_refused(home) -> None:
    with pytest.raises(ValueError):
        peer.relay([resume_peer("c1"), resume_peer("c1")])
    with pytest.raises(ValueError):
        peer.relay([resume_peer("c1")], observers={"c1": "s"})


def test_missing_binary_is_reported_as_exit_127_not_raised(home) -> None:
    p = peer.Participant("a1", FakePeerAdapter("a1", "stdin"), "", peer.STDIN, ["/nonexistent/agy-binary"])
    result = peer.relay([p, resume_peer("c1")])
    assert result.exit_codes["a1"] == 127


def test_peer_muse_and_codex_fresh_spawns_carry_the_table_and_resumes_do_not(home, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.agent_pipe import codex as codex_mod
    from coordinator_core.agent_pipe.start_context import reduction

    monkeypatch.setattr(codex_mod, "resolve_codex", lambda: ["codex"])
    muse = peer.muse_participant("mu", "hello")
    cut = list(reduction("muse", "code"))
    assert cut and all(tok in muse.adapter.spawn_argv("hello") for tok in cut)
    assert not set(cut) & set(muse.adapter.resume_argv("sid-1", "again"))
    assert not set(cut) & set(muse.adapter.spawn_argv("again", "sid-1"))
    cx = list(reduction("codex", "code"))
    codex = peer.codex_participant("cx", "hello")
    assert cx and all(tok in codex.adapter.spawn_argv("hello") for tok in cx)
    assert not set(cx) & set(codex.adapter.resume_argv("tid", "hi"))


def test_real_adapters_build_native_argv_without_bypass_flags(home) -> None:
    agy = peer.agy_participant("agy1", conversation="cid")
    assert agy.mode == peer.STDIN
    assert agy.argv[1:] == ["--conversation", "cid", "--input-format", "stream-json", "--output-format", "stream-json"]
    codex = peer.codex_participant("codex1")
    assert codex.mode == peer.RESUME
    for argv in (agy.argv, codex.adapter.resume_argv("tid", "hi")):
        assert not [a for a in argv if "dangerously" in a or "bypass" in a]


def test_grok_participant_is_resume_mode_with_read_only_allowlist_argv_and_no_bypass(home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coordinator_core.codex_runner.grok.resolve_native_cli", lambda name: "/bin/grok")
    g = peer.grok_participant("grok1", conversation="sid-1")
    assert g.mode == peer.RESUME and g.conversation == "sid-1"
    argv = g.adapter.resume_argv("sid-1", "hi")
    assert argv[:3] == ["/bin/grok", "-p", "hi"] and argv[argv.index("-s") + 1] == "sid-1"
    assert "--permission-mode" not in argv
    assert argv[argv.index("--tools") + 1] == "Read,Grep"
    denied = [argv[i + 1] for i, a in enumerate(argv) if a == "--deny"]
    assert {"Edit", "Write", "Bash"} <= set(denied)
    assert not [a for a in argv if "always-approve" in a or "bypass" in a or "yolo" in a]
    fresh = g.adapter.spawn_argv("hello")
    assert fresh[fresh.index("-s") + 1] == g.adapter.session


def test_grok_adapter_reads_text_events_and_result_only_as_fallback(home) -> None:
    a = peer.GrokAdapter()
    assert a.parse_line('{"type":"text","text":"x"}') is None  # no session yet
    a.session = "s"
    assert a.parse_line("not json") is None
    assert a.parse_line('{"type":"system","text":"boot"}') is None
    assert a.parse_line('{"type":"assistant","text":" hi "}') == ("s", "hi")
    assert a.parse_line('{"type":"result","result":"hi"}') is None
    b = peer.GrokAdapter()
    b.session = "s"
    assert b.parse_line('{"type":"result","result":"only"}') == ("s", "only")


def _windowsapps(tmp_path, monkeypatch, *, ps7) -> tuple[str, str]:
    from coordinator_core.codex_runner import review, sandbox_preflight
    apps = tmp_path / "WindowsApps"
    apps.mkdir()
    (apps / "pwsh.exe").write_text("")
    pf = tmp_path / "ProgramFiles"
    ps7_dir = pf / "PowerShell" / "7"
    if ps7:
        ps7_dir.mkdir(parents=True)
        (ps7_dir / "pwsh.exe").write_text("")
    monkeypatch.setenv("ProgramFiles", str(pf))
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: True)
    monkeypatch.setattr(review, "_unattended_env", lambda *a, **k: {"PATH": str(apps)})
    return str(apps), str(ps7_dir)


def _codex_peer(name: str = "cx"):
    from coordinator_core.agent_pipe.codex import CodexAdapter
    return peer.Participant(name, CodexAdapter(), "hi", peer.RESUME)


@pytest.mark.skipif(sys.platform != "win32", reason="PATH shaping is Windows-only")
def test_codex_peer_refused_before_spawn_on_windowsapps_only_path(home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _windowsapps(tmp_path, monkeypatch, ps7=False)
    monkeypatch.setattr("coordinator_core.agent_pipe.codex.resolve_codex", lambda: ["codex"])
    monkeypatch.setattr(peer.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned"))
    result = peer.relay([_codex_peer()], idle=0.2)
    assert result.exit_codes["cx"] == 127


@pytest.mark.skipif(sys.platform != "win32", reason="PATH shaping is Windows-only")
def test_codex_peer_spawns_with_ps7_ahead_and_other_providers_inherit(home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    apps, ps7 = _windowsapps(tmp_path, monkeypatch, ps7=True)
    monkeypatch.setattr("coordinator_core.agent_pipe.codex.resolve_codex", lambda: ["codex"])
    envs = {}

    def spy(argv, **kw):
        envs[argv[0]] = kw.get("env")
        raise OSError("stop")

    monkeypatch.setattr(peer.subprocess, "Popen", spy)
    peer.relay([_codex_peer(), resume_peer("other")], idle=0.2)
    entries = envs["codex"]["PATH"].split(os.pathsep)
    assert entries[0] == ps7
    assert apps not in entries  # shape_codex_child drops a WindowsApps dir holding the pwsh alias
    other = envs[sys.executable]
    assert other["COORDINATOR_AGENT_ROLE"] == "worker"
    assert other["PATH"] == os.environ["PATH"]


def test_non_codex_peer_env_is_the_inherited_env_scrubbed_to_worker_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_PEER_PROBE_VAR", "inherited")
    monkeypatch.setenv("COORDINATOR_AGENT_SESSION", "em-session")
    monkeypatch.setenv("CODEX_THREAD_ID", "em-thread")
    monkeypatch.setattr("coordinator_core.session.core.attributable_session_id", lambda *a, **k: "caller-sid")
    env = peer._Relay._participant_env(resume_peer("other"))
    assert env["COORDINATOR_PEER_PROBE_VAR"] == "inherited"
    assert env["COORDINATOR_AGENT_ROLE"] == "worker"
    assert env["COORDINATOR_PARENT_SESSION_ID"] == "caller-sid"
    assert "COORDINATOR_AGENT_SESSION" not in env and "CODEX_THREAD_ID" not in env


@pytest.mark.parametrize("adapter_name", ["MistralAdapter", "GrokAdapter", "MuseAdapter"])
def test_every_non_codex_family_peer_env_is_scrubbed_to_worker_identity(monkeypatch: pytest.MonkeyPatch, adapter_name: str) -> None:
    from coordinator_core.agent_pipe import mistral, muse

    adapter_cls = getattr(mistral, adapter_name, None) or getattr(muse, adapter_name, None) or getattr(peer, adapter_name)
    monkeypatch.setenv("COORDINATOR_AGENT_SESSION", "em-session")
    monkeypatch.setenv("CODEX_THREAD_ID", "em-thread")
    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "em")
    monkeypatch.setattr("coordinator_core.session.core.attributable_session_id", lambda *a, **k: "caller-sid")
    env = peer._Relay._participant_env(peer.Participant("fam", adapter_cls(), "hi", peer.RESUME, None))
    assert env["COORDINATOR_AGENT_ROLE"] == "worker"
    assert env["COORDINATOR_PARENT_SESSION_ID"] == "caller-sid"
    assert "COORDINATOR_AGENT_SESSION" not in env and "CODEX_THREAD_ID" not in env


def test_muse_peer_env_names_muse_as_the_child_vendor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coordinator_core.session.core.attributable_session_id", lambda *a, **k: "caller-sid")
    env = peer._Relay._participant_env(peer.muse_participant("mu", "hi"))
    assert env["COORDINATOR_AGENT_VENDOR"] == "muse" and env["COORDINATOR_AGENT_ROLE"] == "worker"


def test_muse_participant_runs_exec_on_one_session_and_reads_the_recorded_reply() -> None:
    from pathlib import Path

    p = peer.muse_participant("mu", "hello")
    assert p.mode == peer.RESUME
    first = p.adapter.spawn_argv("hello")
    session = first[first.index("--session-id") + 1]
    assert first[:3] == ["muse", "exec", "--json"] and "--yolo" not in first and first[-1] == "hello"
    assert p.adapter.resume_argv(session, "again")[p.adapter.resume_argv(session, "again").index("--session-id") + 1] == session
    fixture = Path(__file__).parents[2] / "codex_runner" / "tests" / "fixtures" / "muse-exec.jsonl"
    parsed = [m for m in map(p.adapter.parse_line, fixture.read_text(encoding="utf-8").splitlines()) if m]
    assert [text for _, text in parsed] == ["PONG"]
    assert p.adapter.parse_line("not json") is None and p.adapter.parse_line("") is None


def test_codex_peer_env_is_the_unattended_allowlist_not_the_inherited_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-inherited-secret")
    monkeypatch.setenv("COORDINATOR_PEER_PROBE_VAR", "inherited")
    monkeypatch.setenv("CODEX_THREAD_ID", "em-thread")
    monkeypatch.setattr("coordinator_core.session.core.attributable_session_id", lambda *a, **k: "caller-sid")
    env = peer._Relay._participant_env(_codex_peer())
    assert env["COORDINATOR_AGENT_ROLE"] == "worker"
    assert env["COORDINATOR_PARENT_SESSION_ID"] == "caller-sid"
    assert "CODEX_THREAD_ID" not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert "COORDINATOR_PEER_PROBE_VAR" not in env
    assert "sk-inherited-secret" not in env.values()


def test_codex_peer_env_carries_engine_reach_vars_and_never_overrides_the_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "COORDINATOR_SETTINGS_HOME": "/h", "COORDINATOR_ENGINE_ROOT": "/e", "HTTPS_PROXY": "http://p",
        "SSL_CERT_FILE": "/c.pem", "OPENAI_API_KEY": "sk-inherited-secret",
    }.items():
        monkeypatch.setenv(name, value)
    env = peer._Relay._participant_env(_codex_peer())
    assert {k: env[k] for k in ("COORDINATOR_SETTINGS_HOME", "COORDINATOR_ENGINE_ROOT", "HTTPS_PROXY", "SSL_CERT_FILE")} == {
        "COORDINATOR_SETTINGS_HOME": "/h", "COORDINATOR_ENGINE_ROOT": "/e", "HTTPS_PROXY": "http://p", "SSL_CERT_FILE": "/c.pem"}
    assert "sk-inherited-secret" not in env.values()


@pytest.mark.parametrize("mode", [peer.STDIN, peer.RESUME])
def test_refused_codex_spawn_prints_the_peer_error_and_exits_127(home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode) -> None:
    from coordinator_core.agent_pipe.codex import CodexAdapter
    from coordinator_core.codex_runner.sandbox_preflight import SandboxSetupRefused

    def refuse(p):
        raise SandboxSetupRefused("pwsh alias")

    monkeypatch.setattr(peer._Relay, "_participant_env", staticmethod(refuse))
    monkeypatch.setattr(peer.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned"))
    p = peer.Participant("cx", CodexAdapter(), "hi", mode, ["codex"] if mode == peer.STDIN else None)
    monkeypatch.setattr(CodexAdapter, "spawn_argv", lambda self, *a, **k: ["codex"])
    result = peer.relay([p], idle=0.2)
    assert result.exit_codes["cx"] == 127
    assert "peer cx: pwsh alias" in capsys.readouterr().err


def test_json_turn_is_the_agy_user_event_schema() -> None:
    assert json.loads(peer.json_turn("hi\nthere")) == {"event": "user", "message": {"content": "hi\nthere"}}
