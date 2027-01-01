"""unimatrix-send.py points at SendMessage when the router is unreachable."""
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("unimatrix_send_c3", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)


@pytest.mark.parametrize(("scenario", "headline"), [
    ("pending", "pending recipient confirmation"),
    ("refused", "undelivered"),
    ("ambiguous", "delivery unconfirmed"),
    ("ssh-ambiguous", "delivery unconfirmed"),
    ("later-refusal", "delivery unconfirmed"),
    ("late-receipt", "seen at hook"),
    ("later-attempt", "handed to machine-a"),
])
def test_status_cli_reconciles_local_acceptance_with_exact_delivery_evidence(tmp_path, scenario, headline):
    status = us._core_module("message_status")
    mid = "96f1facf-f587-4d85-a661-1b666ad28ae3"
    log = status.router_log_path(tmp_path)
    log.parent.mkdir(parents=True)
    log.write_text(f"17:00:00 SENT sender -> receiver.machine-a {mid}\n", encoding="utf-8")
    local = {"msg_id": mid, "side": "router-sent", "ok": True, "observed": "handed"}
    far = {"msg_id": mid, "attempt_id": "first", "side": "mirror-out", "box": "machine-a",
           "ok": False, "observed": "not_handed", "error": "carrier negotiation timed out before send"}
    rows = [local, {**far, "msg_id": mid + "-other", "digest": mid}]
    if scenario != "pending":
        outcome = {**far, "unconfirmed": scenario != "refused"}
        if scenario == "ssh-ambiguous":
            outcome.update(side=None, transport="ssh", observed="unknown")
        rows.append(outcome)
    if scenario == "later-attempt":
        rows.extend([
            {**far, "attempt_id": "second", "ok": True, "observed": "handed", "error": ""},
            {**far, "unconfirmed": True},
        ])
    if scenario == "later-refusal":
        rows.append({**far, "attempt_id": "second"})
    status.deliveries_path(tmp_path).write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8",
    )
    if scenario == "late-receipt":
        assert status.observed_state.write_seen(mid, "claude", "receiver", tmp_path)
    result = subprocess.run(
        [sys.executable, "-B", str(Path(us.__file__)), "--status", mid],
        env={**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path)},
        capture_output=True, text=True, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0].startswith(headline)
    if scenario != "pending":
        assert "id first" in result.stdout


_ENTRIES = [
    {"name": "mac-claude", "pid": 1, "sessionId": "s1"},
    {"name": "codex-x", "pid": 2, "sessionId": "peer-codex-x-2", "unimatrixVendor": "codex"},
    {"name": "dp-claude", "pid": 3, "sessionId": "s3", "unimatrixBox": "machine-b"},
]


def _rows(out):
    return [ln.split("\t") for ln in out.strip().split("\n")[1:] if "\t" in ln]


@pytest.fixture(autouse=True)
def _isolated_host_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key, sub in (("CLAUDE_CONFIG_DIR", "claude"), ("VIBE_HOME", "vibe"), ("COORDINATOR_SETTINGS_HOME", "settings"),
                     ("XDG_DATA_HOME", "xdg")):
        monkeypatch.setenv(key, str(tmp_path / "host" / sub))


def test_list_names_a_far_box_by_member_host_never_an_ip_octet(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    entries = [{"name": "far-1", "pid": 4, "sessionId": "s4", "unimatrixBox": "192.168.1.20"},
               {"name": "far-2", "pid": 5, "sessionId": "s5", "unimatrixBox": "10.9.9.9"}]
    monkeypatch.setattr(us, "_session_entries", lambda: entries)
    monkeypatch.setattr(us, "_member_ip_hosts", lambda: {"192.168.1.20": "machine-b.local"})
    with tempfile.TemporaryDirectory() as d:
        assert us.main(["--list", "--endpoint-dir", d]) == 0
    rows = _rows(capsys.readouterr().out)
    assert rows[0][1] == "machine-b"
    assert rows[1][1] == "10.9.9.9"


def test_list_without_router_lists_sessions_dir_and_succeeds(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_session_entries", lambda: _ENTRIES)
    # An entry with no unimatrixBox takes the local box; pin it so a host named
    # "machine-b" cannot collide with the dp-claude fixture's explicit box.
    contract = us._sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send")
    monkeypatch.setattr(contract, "local_box", lambda: "mac")
    monkeypatch.setattr(us, "_sibling", lambda f, m: contract)
    with tempfile.TemporaryDirectory() as d:
        rc = us.main(["--list", "--endpoint-dir", d])
    cap = capsys.readouterr()
    rows = _rows(cap.out)
    assert rc == 0 and cap.out.split("\n")[0] == "NAME\tBOX\tTHIS-BOX\tVENDOR\tSTATE\tALIVE\tPENDING"
    assert [r[0] for r in rows] == ["mac-claude-mac", "codex-x", "dp-claude-machine-b"]
    assert [r[3] for r in rows] == ["claude", "codex", "claude"]
    assert rows[2][1] == "machine-b" and rows[0][1] == rows[1][1] != "machine-b"
    assert [r[2] for r in rows] == ["yes", "yes", "no"]
    assert all(r[4] == "local record" and r[5] == "-" for r in rows)
    assert "When the router is reachable, use unimatrix-send.py --to <listed-name> <message>" in cap.out


def test_list_on_windows_uses_router_when_available(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_windows", lambda: True)
    monkeypatch.setattr(us, "_session_entries", lambda: _ENTRIES[:1])
    fake = _FakeRouter({"ok": True, "peers": ["codex-x"], "reachable": ["codex-x"],
                        "agents": [{"name": "codex-x", "box": "machine-a", "vendor": "codex", "this_box": True}]})
    monkeypatch.setattr(us, "_router", lambda: fake)
    rc = us.main(["--list"])
    assert rc == 0 and "codex-x\tmachine-a\tyes\tcodex\tready\t" in capsys.readouterr().out


def test_session_entries_reads_live_pid_entries(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import json
    import os
    (tmp_path / "a.json").write_text(json.dumps({"name": "live", "pid": os.getpid()}))
    (tmp_path / "b.json").write_text(json.dumps({"name": "dead", "pid": 2**22 + 12345}))
    (tmp_path / "c.json").write_text("not json")
    roster = us._sibling("unimatrix-roster.py", "unimatrix_roster_send_t")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(tmp_path))
    monkeypatch.setattr(us, "_sibling", lambda f, m: roster)
    assert [e["name"] for e in us._session_entries()] == ["live"]


class _FakeRouter:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, resp) -> None:
        self.resp, self.reqs = resp, []

    def endpoint_path(self, seed, d=None) -> str:
        return "ctl"

    def request_line(self, ctl, req, *timeout):
        self.reqs.append(req)
        return self.resp


def _run(monkeypatch, resp, argv):
    fake = _FakeRouter(resp)
    monkeypatch.setattr(us, "_router", lambda: fake)
    return us.main(argv), fake


def test_pending_agy_send_prints_queue_id(monkeypatch, capsys):
    rc, _ = _run(monkeypatch, {"ok": True, "queued": True, "msg_id": "m1"},
                 ["--to", "agy-local", "ping"])
    assert rc == 0 and capsys.readouterr().out.strip() == "queued for agy-local: m1"


def test_muse_queued_receipt_prints_queued_not_seen_never_delivered(monkeypatch, capsys):
    rc, _ = _run(monkeypatch, {"ok": True, "queued": True, "msg_id": "m1", "delivers_on": "next-prompt",
                               "custody": "/c/m1.queued", "delivery_state": "queued-until-next-turn"},
                 ["--to", "muse-abc", "ping"])
    out = capsys.readouterr().out
    assert rc == 0 and out.startswith("queued, not seen for muse-abc: m1") and "/c/m1.queued" in out
    assert "delivered" not in out


@pytest.mark.parametrize("state,line", [("queued-until-next-turn", "queued, not seen for muse-abc: m"),
                                        ("delivered-native", "handed to muse-abc: m")])
def test_cross_box_muse_injected_true_is_handed_only_for_a_native_push_and_never_seen(monkeypatch, capsys, state, line):
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: {
        "ok": True, "injected": True, "reached_session": "s1", "delivery_state": state})
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "muse-abc", "hi"])
    out = capsys.readouterr().out
    assert rc == 0 and out.startswith(line) and "delivered" not in out and "seen at hook" not in out


def test_status_reads_muse_custody_and_a_delivered_file_as_handoff(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    custody = tmp_path / "unimatrix" / "muse-legs" / "custody"
    custody.mkdir(parents=True)
    (custody / "m-q.queued").write_text("{}")
    (custody / "m-old.delivered").write_text("{}")
    (custody / "m-s.stranded").write_text("{}")
    for mid, word in (("m-q", "queued, not seen"), ("m-old", "handed to Muse adapter"), ("m-s", "not handed")):
        assert us.main(["--status", mid]) == 0
        out = capsys.readouterr().out
        assert out.startswith(word) and "muse" in out and "delivered" not in out.replace("m-old.delivered", "")
    assert us.main(["--status", "m-none"]) == 0
    assert capsys.readouterr().out.strip() == "unknown"


@pytest.mark.parametrize("extra", [["--sid", "other"], ["--to", "other"], ["text"],
                                    ["--status", "id"], ["--list"], ["--resend", "id"],
                                    ["--gem"], ["--from", "other"], ["--broadcast-box", "text"]])
def test_inbox_rejects_other_modes(monkeypatch, capsys, extra):
    monkeypatch.setattr(us, "_router", lambda: pytest.fail("inbox routed externally"))
    with pytest.raises(SystemExit) as error:
        us.main(["--inbox", *extra])
    assert error.value.code == 2 and "--inbox" in capsys.readouterr().err


def test_inbox_authenticates_and_reads_pending_fifo_once(monkeypatch, tmp_path, capsys):
    muse = us._core_module("adapters.muse")
    monkeypatch.setattr(us, "_router", lambda: pytest.fail("inbox routed externally"))
    for key in ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    _muse_leg(tmp_path, os.getpid(), os.getpid())
    monkeypatch.setenv("MUSE_SESSION_ID", _SID)
    monkeypatch.setenv("MUSE_THREAD_ID", _SID)
    monkeypatch.setattr(muse, "_ancestor", lambda pid, parent_of=None: True)
    first = muse._enqueue({"target": _SID, "source_name": "sender-a"}, "[role: em] first")
    second = muse._enqueue({"target": _SID, "source_name": "sender-b"}, "[role: agent] second")
    assert us.main(["--status", first["msg_id"]]) == 0
    assert "queued, not seen" in capsys.readouterr().out
    monkeypatch.setenv("MUSE_THREAD_ID", "other")
    assert us.main(["--inbox"]) == 1
    assert "refused" in capsys.readouterr().err
    monkeypatch.setenv("MUSE_THREAD_ID", _SID)
    native = muse._native_record(_SID)
    original = native.read_text()
    native.write_text(json.dumps({**json.loads(original), "target_eligibility": "launch_excluded"}))
    assert us.main(["--inbox"]) == 1
    assert "refused" in capsys.readouterr().err
    native.write_text(original)
    assert us.main(["--inbox"]) == 0
    output = capsys.readouterr().out
    assert output.index(first["msg_id"]) < output.index(second["msg_id"])
    assert "sender-a" in output and "[role: em] first" in output
    assert "sender-b" in output and "[role: agent] second" in output
    assert us.main(["--status", first["msg_id"]]) == 0
    assert "read from Muse inbox" in capsys.readouterr().out
    assert us.main(["--inbox"]) == 0
    assert "empty" in capsys.readouterr().out
    monkeypatch.delenv("MUSE_SESSION_ID")
    assert us.main(["--inbox"]) == 1
    assert "refused" in capsys.readouterr().err


def test_new_muse_queue_receipt_names_boundary_and_list_help(monkeypatch, capsys):
    rc, _ = _run(monkeypatch, {"ok": True, "queued": True, "msg_id": "m1",
                               "delivers_on": "next-boundary", "delivery_state": "queued-until-next-turn"},
                 ["--to", "muse-leg", "ping"])
    assert rc == 0
    assert "next tool-result or LLM-call boundary" in capsys.readouterr().out
    with pytest.raises(SystemExit) as error:
        us.main(["--help"])
    assert error.value.code == 0 and "--inbox" in capsys.readouterr().out


def test_muse_send_status_follows_real_adapter_handoff_and_model_witness(monkeypatch, tmp_path, capsys):
    muse = us._core_module("adapters.muse")
    for key in ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    _muse_leg(tmp_path, os.getpid(), os.getpid())
    monkeypatch.setattr(us, "own_target", lambda: "sender-session")
    monkeypatch.setattr(us, "own_session_name", lambda: "sender-name")
    monkeypatch.setattr(us, "_session_entries", lambda: [])
    monkeypatch.setattr(muse, "_ancestor", lambda pid, parent_of=None: True)
    role_frame = '<unimatrix from-role="group-em" role-status="verified">first</unimatrix>'
    receipts = []

    class Router(_FakeRouter):
        def request_line(self, ctl, req, *timeout):
            assert req["as_target"] == "sender-session" and req["as_session"] == "sender-name"
            assert req["to"] == "receiver-name"
            receipt = muse._deliver({"target": _SID, "source_name": req["as_session"]}, req["text"])
            receipts.append(receipt)
            return {"ok": True, **receipt}

    monkeypatch.setattr(us, "_router", lambda: Router({}))
    assert us.main(["--to", "receiver-name", role_frame]) == 0
    mid = receipts[0]["msg_id"]
    assert mid in capsys.readouterr().out
    assert us.main(["--status", mid]) == 0
    assert "queued, not seen" in capsys.readouterr().out
    monkeypatch.setenv("MUSE_SESSION_ID", _SID)
    monkeypatch.setenv("MUSE_THREAD_ID", _SID)
    output = []
    muse.handle_hook({"session_id": _SID, "hook_event_name": "PostToolUse"}, output.append)
    context = output[0]["hookSpecificOutput"]["additionalContext"]
    assert mid in context and "sender-name" in context and role_frame in context
    assert us.main(["--status", mid]) == 0
    assert "handed to Muse adapter" in capsys.readouterr().out
    payload = {"session_id": _SID, "hook_event_name": "PreLLMCall"}
    muse.handle_hook({**payload, "messages": [{"role": "developer", "count": 1}]}, output.append)
    assert us.main(["--status", mid]) == 0
    assert "model visibility unknown" in capsys.readouterr().out
    muse.handle_hook({**payload, "messages": [{"role": "developer", "content": context}]}, output.append)
    assert us.main(["--status", mid]) == 0
    assert "shown to model" in capsys.readouterr().out
    assert len(output) == 1


def test_muse_list_state_exposes_queue_bound(monkeypatch, capsys):
    rc, _ = _run(monkeypatch, {"ok": True, "peers": ["muse-root"], "reachable": ["muse-root"],
                              "agents": [{"name": "muse-root", "box": "mac", "vendor": "muse"}]}, ["--list"])
    output = capsys.readouterr().out
    assert rc == 0 and _rows(output)[0][4] == "muse queue"
    assert "model visibility requires exact receiver evidence" in output


@pytest.mark.parametrize("registered", [True, False])
def test_held_grok_send_uses_the_router_sender_binding(monkeypatch, tmp_path, capsys, registered):
    import json
    import os

    grok = us._core_module("adapters.grok")
    target = "grok-session"
    name = grok.peer_name(target, str(tmp_path))
    (tmp_path / "active_sessions.json").write_text(json.dumps([
        {"session_id": target, "pid": os.getpid(), "cwd": str(tmp_path)},
    ]), encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_THREAD_ID", "origin")
    monkeypatch.setattr(us, "_session_entries", lambda: [])
    response = ({"ok": True, "written": True, "msg_id": "m"} if registered else
                {"ok": False, "error": "no unique live sender binding"})
    rc, fake = _run(monkeypatch, response, ["--to", name, "hi"])
    cap = capsys.readouterr()
    assert fake.reqs == [{"op": "send", "to": name, "text": "hi", "as_target": "origin", "as": "cli"}]
    if registered:
        assert rc == 0 and cap.out.strip() == f"sent to {name}" and cap.err == ""
    else:
        assert rc == 1 and cap.out == "" and "no unique live sender binding" in cap.err


def test_send_prints_sent_only_when_written(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "x", "hi"])
    assert rc == 0 and "sent to x" in capsys.readouterr().out


def test_grok_native_receipt_reports_the_named_session(monkeypatch, capsys):
    receipt = {"ok": True, "user_message_chunk": True, "session_id": "grok-session", "msg_id": "m"}
    monkeypatch.setattr(us, "own_target", lambda: "codex-origin")
    rc, fake = _run(monkeypatch, receipt, ["--to", "grok-peer", "hi"])
    cap = capsys.readouterr()
    assert rc == 0 and cap.out.strip() == "user_message_chunk grok-session" and cap.err == ""
    assert fake.reqs == [{"op": "send", "to": "grok-peer", "text": "hi", "as_target": "codex-origin", "as": "cli"}]


def test_send_receipt_names_the_session_the_router_reached(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True, "reached": "em.macmini",
                               "reached_box": "macmini"}, ["--to", "em", "hi"])
    assert rc == 0 and "sent to em (handed to em.macmini on macmini)" in capsys.readouterr().out


def test_send_ok_with_msg_id_is_confirmed_even_without_written_marker(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m"}, ["--to", "x", "hi"])
    cap = capsys.readouterr()
    assert rc == 0 and "sent to x" in cap.out and cap.err == ""


def test_send_unconfirmed_is_worded_unconfirmed_and_exits_zero_so_no_retry_block(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rc, _ = _run(monkeypatch, {"ok": True}, ["--to", "x", "hi"])
    cap = capsys.readouterr()
    assert rc == 0 and "sent to" not in cap.out
    assert "unconfirmed" in cap.err and "may have reached it" in cap.err
    assert "not delivered" not in cap.err and "not confirmed" not in cap.err


def test_own_target_prefers_codex_and_agy_env_over_grok() -> None:
    boom = lambda: "grok-sid"
    assert us.own_target({"CODEX_THREAD_ID": "t"}, grok=boom) == "t"
    assert us.own_target({"ANTIGRAVITY_CONVERSATION_ID": "c"}, grok=boom) == "c"
    assert us.own_target({"UNIMATRIX_GROK_SESSION_ID": "g-env"}, grok=boom) == "g-env"
    assert us.own_target({"GROK_SESSION_ID": "g-native"}, grok=boom) == "g-native"
    assert us.own_target({}, grok=boom) == "grok-sid"
    assert us.own_target({}, grok=lambda: "") == ""


@pytest.mark.parametrize("key", ["CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"])
def test_claude_shell_supplies_native_identity_for_router_verification(monkeypatch, key):
    for name in ("CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID",
                 "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "GROK_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(key, "native-claude-session")
    monkeypatch.setattr(us, "_grok_target", lambda: "")
    rc, router = _run(monkeypatch, {"ok": True, "msg_id": "m"}, ["--to", "x", "nonce"])
    assert rc == 0
    assert router.reqs[0]["as_target"] == "native-claude-session"
    assert router.reqs[0]["as"] == "cli"


@pytest.mark.parametrize("binding", ["missing", "ambiguous", "stale"])
def test_claude_shell_does_not_claim_delivery_for_refused_binding(monkeypatch, capsys, binding):
    monkeypatch.setattr(us, "own_target", lambda: "native-session")
    rc, router = _run(monkeypatch, {"ok": False, "error": f"{binding} sender binding"},
                      ["--to", "x", "nonce"])
    captured = capsys.readouterr()
    assert rc == 1 and "sent to" not in captured.out
    assert binding in captured.err
    assert router.reqs[0]["as_target"] == "native-session"


def test_grok_shell_send_carries_its_session_id_as_sender_target(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import json
    import os
    sid = "01a1c000-0000-7000-8000-00000000c0c0"
    (tmp_path / "active_sessions.json").write_text(json.dumps(
        [{"session_id": sid, "pid": os.getpid(), "cwd": str(tmp_path)}]), encoding="utf-8")
    summary = us._core_module("adapters.grok").session_updates_path(tmp_path, str(tmp_path), sid).with_name("summary.json")
    summary.parent.mkdir(parents=True)
    summary.write_text(json.dumps({"info": {"cwd": str(tmp_path), "id": sid}}), encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("UNIMATRIX_PEER_NAME", raising=False)
    for var in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "UNIMATRIX_GROK_SESSION_ID", "GROK_SESSION_ID",
                "MUSE_SESSION_ID", "MUSE_THREAD_ID", "VIBE_SESSION_ID", "COORDINATOR_AGENT_ROLE",
                "COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    rc, fake = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "x", "hi"])
    assert rc == 0 and fake.reqs[0]["as_target"] == sid and fake.reqs[0]["as"] == "cli"


def test_non_grok_shell_send_has_empty_sender_target(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("UNIMATRIX_PEER_NAME", raising=False)
    for var in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "UNIMATRIX_GROK_SESSION_ID", "GROK_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    rc, fake = _run(monkeypatch, {"ok": True, "msg_id": "m"}, ["--to", "x", "hi"])
    assert fake.reqs[0]["as_target"] == ""


def test_send_refusal_names_reason(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rc, _ = _run(monkeypatch, {"ok": False, "error": "x did not accept: ENOINBOX"}, ["--to", "x", "hi"])
    cap = capsys.readouterr()
    assert rc == 1 and "did not accept: ENOINBOX" in cap.err and "sent to" not in cap.out


def test_send_peer_reply_still_printed(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rc, _ = _run(monkeypatch, {"ok": True, "reply": "[p] hello"}, ["--to", "p", "hi"])
    assert rc == 0 and "[p] hello" in capsys.readouterr().out


def test_list_prints_agents_rows_with_box_and_vendor(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    resp = {"ok": True, "peers": ["p", "q"], "reachable": ["p", "sess"], "sessions": ["sess", "stale"],
            "ready": {"p": True, "q": False},
            "agents": [{"name": "p", "box": "mac", "vendor": "codex", "this_box": False},
                       {"name": "sess", "box": "machine-b", "vendor": "claude", "this_box": True}]}
    rc, fake = _run(monkeypatch, resp, ["--list"])
    out = capsys.readouterr().out.split("\n")
    assert out[0] == "NAME\tBOX\tTHIS-BOX\tVENDOR\tSTATE\tALIVE\tPENDING"
    assert rc == 0 and out[1:3] == ["p\tmac\tno\tcodex\tready\t-\t-", "sess-machine-b\tmachine-b\tyes\tclaude\tsession\tunknown\t-"]
    assert "stale" not in "".join(out) and "q" not in out
    assert "unimatrix-send.py --to <listed-name> <message>" in out[-2]
    assert fake.reqs[0]["as"] == "cli"


def _claude_names(out) -> list:
    return [r[0] for r in _rows(out) if r[3] == "claude"]


def test_list_names_every_claude_row_repo_id_box_from_a_router_that_lists_old_names(monkeypatch, capsys) -> None:
    resp = {"ok": True, "peers": [], "reachable": ["agent-klabauter-ca", "agent-klabauter-2cb8.Mac-mini", "grok-r-1a2b3c4d-on-machine-a"],
            "agents": [{"name": "agent-klabauter-ca", "box": "Machine-b.local", "vendor": "claude", "this_box": True},
                       {"name": "agent-klabauter-2cb8.Mac-mini", "box": "Mac-mini", "vendor": "claude", "this_box": False},
                       {"name": "grok-r-1a2b3c4d-on-machine-a", "box": "machine-a", "vendor": "grok", "this_box": False}]}
    monkeypatch.setattr(us._sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send"), "local_box", lambda: "Machine-b.local")
    rc, _ = _run(monkeypatch, resp, ["--list"])
    rows = _rows(capsys.readouterr().out)
    assert rc == 0 and [r[0] for r in rows] == ["agent-klabauter-ca-machine-b", "agent-klabauter-2cb8-mac-mini",
                                                "grok-r-1a2b3c4d-on-machine-a"]
    for r in rows:
        if r[3] == "claude":
            assert r[0].endswith("-" + r[1].split(".")[0].lower()) and "." not in r[0], r


def test_list_is_unchanged_for_a_router_that_already_lists_the_suffixed_name(monkeypatch, capsys) -> None:
    resp = {"ok": True, "peers": [], "reachable": ["agent-klabauter-ca-machine-b"],
            "agents": [{"name": "agent-klabauter-ca-machine-b", "box": "machine-b", "vendor": "claude", "this_box": True}]}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    assert rc == 0 and _claude_names(capsys.readouterr().out) == ["agent-klabauter-ca-machine-b"]


def test_list_from_sessions_names_a_local_and_a_bridged_claude_row_repo_id_box(monkeypatch, capsys) -> None:
    entries = [{"name": "agent-klabauter-ca", "nameSource": "derived", "pid": 1, "sessionId": "ca00"},
               {"name": "agent-klabauter-2cb8.Mac-mini", "nameSource": "derived", "pid": 2, "sessionId": "2cb8",
                "unimatrixBox": "Mac-mini"}]
    monkeypatch.setattr(us, "_session_entries", lambda: entries)
    contract = us._sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send")
    monkeypatch.setattr(contract, "local_box", lambda: "Machine-b.local")
    monkeypatch.setattr(us, "_sibling", lambda f, m: contract)
    with tempfile.TemporaryDirectory() as d:
        assert us.main(["--list", "--endpoint-dir", d]) == 0
    names = _claude_names(capsys.readouterr().out)
    assert names == ["agent-klabauter-ca-machine-b", "agent-klabauter-2cb8-mac-mini"]
    assert not [n for n in names if n in ("agent-klabauter-ca", "agent-klabauter-2cb8.Mac-mini") or "." in n]


def test_list_renders_each_codex_peers_pending_count_and_oldest_age(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    resp = {"ok": True, "peers": ["cx", "idle"], "reachable": ["cx", "idle", "sess"],
            "agents": [{"name": "cx", "box": "mac", "vendor": "codex"}, {"name": "idle", "box": "mac", "vendor": "codex"},
                       {"name": "sess", "box": "mac", "vendor": "claude"}],
            "codex_pending": {"cx": {"pending": 7, "oldest_age_s": 125.4, "failed": []},
                              "idle": {"pending": 0, "oldest_age_s": 0.0, "failed": []}}}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    out = capsys.readouterr().out.split("\n")
    assert rc == 0 and [row.split("\t")[6] for row in out[1:4]] == ["7, oldest 2m05s", "0", "-"]


def test_list_state_reads_mid_turn_held_only_for_a_codex_peer_with_overdue_held_messages(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    now = time.time()
    names = ["late", "soon", "none", "nobound"]
    resp = {"ok": True, "peers": names, "reachable": names,
            "agents": [{"name": n, "box": "mac", "vendor": "codex"} for n in names],
            "codex_pending": {"late": {"pending": 6, "oldest_age_s": 733.0, "deliver_by": now - 5, "failed": []},
                              "soon": {"pending": 2, "oldest_age_s": 30.0, "deliver_by": now + 300, "failed": []},
                              "none": {"pending": 0, "oldest_age_s": 0.0, "deliver_by": now - 5, "failed": []},
                              "nobound": {"pending": 3, "oldest_age_s": 9.0, "failed": []}}}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    out = capsys.readouterr().out.split("\n")
    states = {r.split("\t")[0]: r.split("\t")[4] for r in out[1:5]}
    assert rc == 0 and states == {"late": "mid-turn/held, oldest 12m13s", "soon": "ready", "none": "ready", "nobound": "ready"}
    assert any("mid-turn/held, oldest <age>:" in ln for ln in out)


def test_send_the_router_held_prints_held_not_sent_and_exits_zero(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rc, _ = _run(monkeypatch, {"ok": True, "held": True, "pending": 4, "oldest_age_s": 42.0, "failed": []}, ["--to", "cx", "hi"])
    cap = capsys.readouterr()
    assert rc == 0 and cap.out.strip() == "held for cx: 4 pending, oldest 42s"
    assert "sent to" not in cap.out and cap.err == ""


def test_a_send_reply_carrying_held_for_you_prints_it_under_the_header_after_the_send_line(monkeypatch, capsys):
    resp = {"ok": True, "held": True, "pending": 1, "oldest_age_s": 3.0, "held_for_you": "[from a] one\n[from b] two",
            "held_for_you_ids": ["m1", "m2"]}
    rc, _ = _run(monkeypatch, resp, ["--to", "cx", "hi"])
    lines = capsys.readouterr().out.splitlines()
    assert rc == 0 and lines[0] == "held for cx: 1 pending, oldest 3s"
    assert lines[1:] == ["--- held for you (2) ---", "[from a] one", "[from b] two"]


def test_held_for_you_prints_after_an_ok_reply_of_any_shape_and_after_an_error_reply(monkeypatch, capsys):
    rc, _ = _run(monkeypatch, {"ok": True, "queued": True, "msg_id": "m1", "held_for_you": "x", "held_for_you_ids": ["h"]},
                 ["--to", "agy-local", "ping"])
    cap = capsys.readouterr()
    assert rc == 0 and cap.out.splitlines() == ["queued for agy-local: m1", "--- held for you (1) ---", "x"]
    rc, _ = _run(monkeypatch, {"ok": False, "error": "no such peer", "held_for_you": "y", "held_for_you_ids": ["h"]},
                 ["--to", "nobody", "ping"])
    cap = capsys.readouterr()
    assert rc == 1 and "undelivered: nobody: no such peer" in cap.err and cap.out.splitlines() == ["--- held for you (1) ---", "y"]


def test_a_reply_without_notices_prints_no_footer(monkeypatch, capsys):
    _run(monkeypatch, {"ok": True, "held": True, "pending": 4, "oldest_age_s": 42.0, "failed": [], "held_for_you": "",
                       "undelivered": {}}, ["--to", "cx", "hi"])
    assert capsys.readouterr().out.strip() == "held for cx: 4 pending, oldest 42s"


def test_an_undelivered_entry_prints_the_peer_the_id_and_the_resend_command(monkeypatch, capsys):
    resp = {"ok": True, "held": True, "pending": 1, "oldest_age_s": 1.0,
            "undelivered": {"id-9": {"to": "cx", "sent_at": 0, "outcome": "inflight-aged-undelivered"},
                            "id-3": {"to": "cy", "sent_at": 0, "outcome": "failed"}}}
    rc, _ = _run(monkeypatch, resp, ["--to", "cx", "hi"])
    lines = capsys.readouterr().out.splitlines()
    assert rc == 0 and len(lines) == 3
    assert lines[1].startswith("undelivered to cy: id-3 (failed, sent ") and lines[1].endswith("re-send: unimatrix-send.py --resend id-3")
    assert lines[2].startswith("waiting for cx's next turn: id-9 (inflight-aged-undelivered") and "not lost" in lines[2]
    assert "--resend" not in lines[2] and "undelivered" not in lines[2].split("(")[0]
    assert "lost, not delivered" in lines[1]


def test_the_held_reply_names_the_earlier_ids_with_the_resend_route_once(monkeypatch, capsys):
    outcomes = {"id-1": "failed", "late": "queued-late"}
    rc, _ = _run(monkeypatch, {"ok": True, "held": True, "pending": 1, "oldest_age_s": 0, "outcomes": outcomes}, ["--to", "cx", "hi"])
    lines = capsys.readouterr().out.splitlines()
    assert rc == 0 and lines[0].endswith("; 1 earlier not handed off (failed); late queued late, not seen")
    assert lines[1:] == ["earlier not handed off: re-send: unimatrix-send.py --resend id-1"]
    reported = {"id-1": {"to": "cx", "sent_at": 0, "outcome": "failed"}}
    _run(monkeypatch, {"ok": True, "held": True, "pending": 1, "oldest_age_s": 0, "outcomes": outcomes, "undelivered": reported},
         ["--to", "cx", "hi"])
    out = capsys.readouterr().out
    assert out.count("--resend id-1") == 1 and "earlier not handed off: re-send" not in out


def test_an_aged_earlier_id_reads_as_waiting_for_the_peers_turn_with_no_resend_route(monkeypatch, capsys):
    outcomes = {"id-2": "inflight-aged-undelivered"}
    rc, _ = _run(monkeypatch, {"ok": True, "held": True, "pending": 1, "oldest_age_s": 0, "outcomes": outcomes}, ["--to", "cx", "hi"])
    out = capsys.readouterr().out
    assert rc == 0 and "1 earlier waiting for cx's next turn, not lost (inflight-aged-undelivered)" in out
    assert "not handed off" not in out and "--resend" not in out


def test_a_held_expired_restart_id_reads_as_lost_with_its_resend_route_not_as_waiting(monkeypatch, capsys):
    outcomes = {"id-3": "held-expired-router-restart"}
    rc, _ = _run(monkeypatch, {"ok": True, "held": True, "pending": 1, "oldest_age_s": 0, "outcomes": outcomes}, ["--to", "cx", "hi"])
    out = capsys.readouterr().out
    assert rc == 0 and "1 earlier not handed off (held-expired-router-restart)" in out
    assert "waiting for" not in out and "--resend id-3" in out


def test_a_dormant_hold_prints_not_yet_read_and_its_expiry_instead_of_the_age_out(monkeypatch, capsys) -> None:
    expires = 1_800_000_000.0
    resp = {"ok": True, "held": True, "dormant": True, "pending": 1, "oldest_age_s": 0, "msg_id": "m1",
            "deliver_by": expires - 5, "hold_expires_at": expires}
    rc, _ = _run(monkeypatch, resp, ["--to", "cx", "hi"])
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(expires))
    assert rc == 0 and capsys.readouterr().out.strip() == (
        "held for cx: 1 pending, oldest 0s, not yet read; cx is dormant, delivered at its next turn; "
        f"hold expires {stamp}; msg_id m1")


def test_a_held_expired_dormant_id_reads_as_lost_not_as_waiting(monkeypatch, capsys) -> None:
    outcomes = {"id-4": "held-expired-dormant"}
    rc, _ = _run(monkeypatch, {"ok": True, "held": True, "pending": 1, "oldest_age_s": 0, "outcomes": outcomes}, ["--to", "cx", "hi"])
    out = capsys.readouterr().out
    assert rc == 0 and "1 earlier not handed off (held-expired-dormant)" in out and "--resend id-4" in out


def test_resend_sends_the_resend_op_and_prints_the_reply(monkeypatch, capsys):
    _anonymous_sender(monkeypatch)
    rc, fake = _run(monkeypatch, {"ok": True, "to": "cx", "held": True, "pending": 1, "oldest_age_s": 0}, ["--resend", "id-1"])
    [req] = fake.reqs
    assert rc == 0 and req["op"] == "resend" and req["id"] == "id-1" and req["from"] and req["as_target"]
    assert capsys.readouterr().out.strip() == "held for cx: 1 pending, oldest 0s"
    rc, _ = _run(monkeypatch, {"ok": True, "to": "cx", "queued": True}, ["--resend", "id-1"])
    assert rc == 0 and capsys.readouterr().out.strip() == "re-sent id-1 to cx"


@pytest.mark.parametrize("error", ["already re-sent", "unknown id id-1", "not the original sender"])
def test_a_refused_resend_prints_on_stderr_and_exits_one(monkeypatch, capsys, error):
    rc, _ = _run(monkeypatch, {"ok": False, "error": error}, ["--resend", "id-1"])
    cap = capsys.readouterr()
    assert rc == 1 and cap.out == "" and f"resend refused: id-1: {error}" in cap.err


def test_resend_takes_no_text_or_to(monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, {"ok": True}, ["--resend", "id-1", "--to", "cx"])
    assert exc.value.code == 2 and "--resend takes no" in capsys.readouterr().err


def test_as_flag_is_rejected_as_unknown_argument(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, {"ok": True}, ["--as", "me", "--to", "x", "hi"])
    assert exc.value.code == 2 and "unrecognized arguments: --as" in capsys.readouterr().err


def test_list_marks_a_router_stale_agent_row_stale(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    resp = {"ok": True, "peers": ["p", "q"], "reachable": ["p", "q"],
            "agents": [{"name": "p", "box": "mac", "vendor": "codex", "stale": True},
                       {"name": "q", "box": "mac", "vendor": "codex", "stale": False}]}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    out = capsys.readouterr().out.split("\n")
    assert rc == 0 and out[1:3] == ["p\tmac\t-\tcodex\tstale\tno\t-", "q\tmac\t-\tcodex\tready\t-\t-"]


def test_send_the_router_refuses_exits_nonzero_with_nothing_sent(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rc, _ = _run(monkeypatch, {"ok": False, "error": "p has no live Codex process"}, ["--to", "p", "hi"])
    cap = capsys.readouterr()
    assert rc == 1 and "no live Codex process" in cap.err and "sent to" not in cap.out


def test_list_from_older_router_renders_dashes(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    resp = {"ok": True, "peers": ["p"], "reachable": ["p", "sess"]}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    out = capsys.readouterr().out.split("\n")
    assert rc == 0 and out[1:3] == ["p\t-\t-\t-\tready\t-\t-", "sess\t-\t-\t-\tsession\t-\t-"]


def test_list_without_reachable_field_fails(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rc, _ = _run(monkeypatch, {"ok": True, "peers": ["p"], "sessions": ["s"]}, ["--list"])
    cap = capsys.readouterr()
    assert rc == 1 and cap.out == "" and "reachable" in cap.err


def test_send_without_router_says_router_not_running_names_start_and_doctor_never_sendmessage(capsys: pytest.CaptureFixture[str]) -> None:
    with tempfile.TemporaryDirectory(dir=None if os.name == "nt" else "/tmp") as d:  # a short root keeps the unix socket path under its length limit
        rc = us.main(["--to", "x", "hi", "--endpoint-dir", d])
    err = capsys.readouterr().err
    assert rc != 0
    assert "router not running on this box" in err
    assert "unimatrix-peer-router.py" in err and "unimatrix-doctor.py" in err
    assert "SendMessage" not in err


def test_send_with_a_non_missing_oserror_points_at_doctor_not_a_start_command(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    class Denied(_FakeRouter):
        def request_line(self, ctl, req):
            raise PermissionError(13, "denied")

    monkeypatch.setattr(us, "_router", lambda: Denied({}))
    assert us.main(["--to", "x", "hi"]) == 1
    err = capsys.readouterr().err
    assert "unimatrix-doctor.py" in err and "start it with" not in err and "SendMessage" not in err


class _DownRouter(_FakeRouter):
    def request_line(self, ctl, req):
        raise FileNotFoundError(2, "The system cannot find the file specified", None, 2, None)


def test_list_with_router_down_names_the_local_records_fallback_on_stderr(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_router", lambda: _DownRouter({}))
    monkeypatch.setattr(us, "_list_from_sessions", lambda: print("ROWS"))
    assert us.main(["--list"]) == 0
    cap = capsys.readouterr()
    assert cap.out == "ROWS\n"
    assert "local session records" in cap.err and "no router is listening on ctl" in cap.err


def test_send_with_router_down_names_a_missing_endpoint_not_a_bare_winerror(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_router", lambda: _DownRouter({}))
    assert us.main(["--to", "x", "hi"]) == 1
    err = capsys.readouterr().err
    assert "no router is listening on ctl" in err and "router not running on this box" in err and "SendMessage" not in err


def _bridges(monkeypatch, down) -> None:
    monkeypatch.setattr(us, "_down_bridges", lambda: down)


def test_list_names_each_far_box_whose_bridge_is_down_with_the_router_up(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _bridges(monkeypatch, [("Machine-c", "thislaptop@Machine-c.local", "link down since 2026-12-01T19:54:42Z: timed out")])
    rc, _ = _run(monkeypatch, {"ok": True, "peers": [], "reachable": ["p"],
                               "agents": [{"name": "p", "box": "mac", "vendor": "codex", "this_box": True}]}, ["--list"])
    out = capsys.readouterr().out
    assert rc == 0
    line = next(ln for ln in out.split("\n") if ln.startswith("bridge to Machine-c is down"))
    assert "thislaptop@Machine-c.local" in line and "timed out" in line and "unimatrix-doctor.py" in line
    assert out.index(line) > out.index("p\tmac")


def test_list_without_router_also_names_a_down_bridge(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _bridges(monkeypatch, [("Machine-c", "b@x", "bridge supervisor is not running")])
    monkeypatch.setattr(us, "_session_entries", lambda: _ENTRIES[:1])
    monkeypatch.setattr(us, "_router", lambda: _DownRouter({}))
    assert us.main(["--list"]) == 0
    assert "bridge to Machine-c is down (b@x): bridge supervisor is not running" in capsys.readouterr().out


def test_list_prints_no_bridge_line_when_every_bridge_is_up(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _bridges(monkeypatch, [])
    _run(monkeypatch, {"ok": True, "peers": [], "reachable": ["p"]}, ["--list"])
    assert "bridge to" not in capsys.readouterr().out


class _Link:
    """The autolink/roster/doctor trio `_down_bridges` reads, with one up link, one down link and one dead supervisor."""

    def __init__(self) -> None:
        self.states = {"u@a": {"state": "up"}, "u@b": {"state": "down", "since": "S", "reason": "R"}, "u@c": {"state": "up"}}

    def split_members(self, roster):
        return "ok", {"u@a": "A", "u@b": "B", "u@c": "C"}, [], 1, None

    def link_state_path(self, remote):
        return remote

    def read_record(self, key):
        return self.states[key]

    def supervisor_record(self, al, roster, remote):
        return {"bridge": {"live": remote != "u@c"}}

    def supervisor_live(self, roster, rec):
        return bool(rec.get("live"))


def test_down_bridges_reads_link_state_and_the_bridge_supervisor(monkeypatch: pytest.MonkeyPatch) -> None:
    link = _Link()
    monkeypatch.setattr(us, "_sibling", lambda f, m: link)
    assert us._down_bridges() == [("B", "u@b", "link down since S: R"), ("C", "u@c", "bridge supervisor is not running")]


def test_down_bridges_is_empty_when_membership_is_unusable(monkeypatch: pytest.MonkeyPatch) -> None:
    link = _Link()
    link.split_members = lambda roster: ("bad", {}, [], None, "x")
    monkeypatch.setattr(us, "_sibling", lambda f, m: link)
    assert us._down_bridges() == []


def test_a_far_on_box_name_stamped_with_this_box_is_labelled_with_its_owning_box() -> None:
    assert us._owning_box("grok-r-12345678-on-machine-a", "machine-c", "machine-c") == "machine-a"
    assert us._owning_box("grok-r-12345678-on-machine-a", "-", "machine-c") == "machine-a"
    assert us._owning_box("grok-r-12345678-on-machine-c", "machine-c", "machine-c") == "machine-c"
    assert us._owning_box("plain-session", "machine-c", "machine-c") == "machine-c"
    assert us._owning_box("grok-r-12345678-on-machine-a", "machine-b", "machine-c") == "machine-b"


def test_list_labels_a_machine_a_peer_with_machine_a_never_the_local_box(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _bridges(monkeypatch, [])
    contract = us._sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send_box")
    monkeypatch.setattr(contract, "local_box", lambda: "machine-c")
    monkeypatch.setattr(us, "_sibling", lambda f, m: contract)
    monkeypatch.setattr(us, "_session_entries", lambda: [])
    resp = {"ok": True, "peers": ["grok-r-12345678-on-machine-a", "local-one"],
            "reachable": ["grok-r-12345678-on-machine-a", "local-one"],
            "agents": [{"name": "grok-r-12345678-on-machine-a", "box": "machine-c", "vendor": "grok", "this_box": True},
                       {"name": "local-one", "box": "machine-c", "vendor": "codex", "this_box": True}]}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    rows = _rows(capsys.readouterr().out)
    assert rc == 0
    assert rows[0][:3] == ["grok-r-12345678-on-machine-a", "machine-a", "no"]
    assert rows[1][:3] == ["local-one", "machine-c", "yes"]


def test_list_from_sessions_labels_a_far_on_box_name_with_its_owning_box(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _bridges(monkeypatch, [])
    monkeypatch.setattr(us, "_session_entries", lambda: [{"name": "grok-r-12345678-on-machine-a", "pid": 1, "sessionId": "s"}])
    contract = us._sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send_box2")
    monkeypatch.setattr(contract, "local_box", lambda: "machine-c")
    monkeypatch.setattr(us, "_sibling", lambda f, m: contract)
    us._list_from_sessions()
    assert _rows(capsys.readouterr().out)[0][:3] == ["grok-r-12345678-on-machine-a", "machine-a", "no"]


def test_a_non_missing_oserror_keeps_its_own_text_only() -> None:
    assert us._unreachable_why(PermissionError(13, "denied"), "ctl") == str(PermissionError(13, "denied"))


def test_send_to_a_mirror_whose_far_relay_failed_is_undelivered_not_sent(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: {"ok": False, "error": "far relay lacks send-session; upgrade it"})
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "fe", "hi"])
    cap = capsys.readouterr()
    assert rc == 1 and "sent to" not in cap.out
    assert "undelivered: fe: far relay lacks send-session" in cap.err


def test_send_to_a_mirror_the_relay_delivered_is_sent(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: {"ok": True, "injected": True, "reached_session": "s1"})
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "fe", "hi"])
    out = capsys.readouterr().out
    assert rc == 0 and "handed to fe: m" in out and "delivered" not in out and "seen at hook" not in out


def test_list_never_calls_a_mirror_only_route_ready(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    resp = {"ok": True, "peers": ["p"], "reachable": ["p", "m", "live"],
            "agents": [{"name": "p", "box": "mac", "vendor": "codex"},
                       {"name": "m", "box": "gipsy", "vendor": "claude", "mirror_only": True},
                       {"name": "live", "box": "machine-a", "vendor": "claude"}]}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    rows = {r[0]: r[4] for r in _rows(capsys.readouterr().out)}
    assert rc == 0 and rows == {"p": "ready", "m-gipsy": "mirror-only", "live-machine-a": "session"}


def test_queued_muse_send_prints_pending_condition_and_custody_path(monkeypatch, capsys):
    rc, _ = _run(monkeypatch, {"ok": True, "queued": True, "msg_id": "m9", "custody": "/c/m9.queued",
                               "delivers_on": "next-prompt", "delivery_state": "queued-until-next-turn"},
                 ["--to", "muse-leg", "ping"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == (
        "queued, not seen for muse-leg: m9 (delivers on the leg's next prompt; custody /c/m9.queued)")


def test_queued_muse_send_without_custody_string_prints_custody_not_written(monkeypatch, capsys):
    rc, _ = _run(monkeypatch, {"ok": True, "queued": True, "msg_id": "m9", "delivers_on": "next-prompt",
                               "delivery_state": "queued-until-next-turn"}, ["--to", "muse-leg", "ping"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == (
        "queued, not seen for muse-leg: m9 (delivers on the leg's next prompt; custody not written)")


def test_queued_muse_send_without_boundary_preserves_custody(monkeypatch, capsys):
    rc, _ = _run(monkeypatch, {"ok": True, "queued": True, "msg_id": "m9",
                               "vendor": "muse", "custody": "/c/m9.queued"},
                 ["--to", "muse-leg", "ping"])
    out = capsys.readouterr().out
    assert rc == 0 and "delivery state not reported" in out
    assert "model visibility unknown" in out and "custody /c/m9.queued" in out


def test_queued_non_muse_send_keeps_bare_line_even_with_a_custody_key(monkeypatch, capsys):
    rc, _ = _run(monkeypatch, {"ok": True, "queued": True, "msg_id": "m1", "custody": "/x"}, ["--to", "agy-local", "ping"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "queued for agy-local: m1"


def test_native_receipt_keeps_custody_on_queued_and_drops_other_keys() -> None:
    router_spec = importlib.util.spec_from_file_location("unimatrix_peer_router_receipt_t", Path(__file__).resolve().parents[1] / "unimatrix-peer-router.py")
    pr = importlib.util.module_from_spec(router_spec)
    router_spec.loader.exec_module(pr)
    muse = {"queued": True, "msg_id": "m9", "custody": "/c/m9.queued", "delivers_on": "next-prompt", "extra": 1}
    assert pr._native_receipt("muse-leg", muse) == {"ok": True, "queued": True, "msg_id": "m9",
                                                    "custody": "/c/m9.queued", "delivers_on": "next-prompt"}
    assert pr._native_receipt("agy", {"queued": True, "msg_id": "m1", "custody": 5}) == {"ok": True, "queued": True, "msg_id": "m1"}
    assert pr._native_receipt("grok", {"written": True, "msg_id": "w", "custody": "/x"}) == {"ok": True, "written": True, "msg_id": "w"}


def test_list_offers_no_dead_agy_or_codex_peer_from_the_routers_own_roster(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    import json
    import os
    import types

    router_spec = importlib.util.spec_from_file_location("unimatrix_peer_router_send_t", Path(__file__).resolve().parents[1] / "unimatrix-peer-router.py")
    pr = importlib.util.module_from_spec(router_spec)
    router_spec.loader.exec_module(pr)
    root_row = {"cwd": "/w", "source": "cli", "thread_source": "user", "agent_path": None}

    class _AnyRoot(dict):
        def get(self, key, default=None):
            return root_row

    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: _AnyRoot())
    settings, codex_home = tmp_path / "settings", tmp_path / "codex"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "agy" / "brain"))
    (codex_home / "thread-writer-locks").mkdir(parents=True)
    (settings / "unimatrix").mkdir(parents=True)
    agy_dead = {"name": "agy-dead", "vendor": "agy", "target": "conv-dead"}
    agy_live = {"name": "agy-live", "vendor": "agy", "target": "conv-live"}
    (settings / "unimatrix" / "peers.json").write_text(json.dumps([agy_dead, agy_live]))
    legs = settings / "unimatrix" / "agy-legs"
    legs.mkdir()
    live_stamp = pr._roster().proc_start(os.getpid())
    (legs / "conv-live.json").write_text(json.dumps({"pid": os.getpid(), "procStart": live_stamp, "conversation": "conv-live"}))
    cx_dead = {"name": "codex-dead", "vendor": "codex", "target": "t-dead", "codexPid": 2 ** 22 + 12345}
    cx_live = {"name": "codex-live", "vendor": "codex", "target": "t-live", "codexPid": os.getpid()}
    endpoint = tmp_path / "leg.sock"
    endpoint.write_bytes(b"")
    real_sibling = pr._sibling
    monkeypatch.setattr(pr, "_sibling", lambda f, m, *a, **k: types.SimpleNamespace(leg_endpoint=lambda target: str(endpoint)) if m == "unimatrix_peer_agy_ready" else real_sibling(f, m))
    (tmp_path / "sessions").mkdir()
    router = pr.Router([agy_dead, agy_live, cx_dead, cx_live], sessions_dir=tmp_path / "sessions",
                       state_dir=tmp_path / "state", adapters={})
    ready = router.peer_readiness()
    reachable, agents = router.roster_rows("cli", ready)
    resp = {"ok": True, "peers": list(router.peers), "reachable": reachable, "ready": ready, "agents": agents}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    rows = {r[0]: r[4] for r in _rows(capsys.readouterr().out)}
    assert rc == 0 and rows == {"agy-live": "ready", "codex-live": "ready"}


def test_list_prints_pending_for_an_agy_row_whose_leg_is_not_live_and_ready_for_a_live_one(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    resp = {"ok": True, "peers": ["agy-live", "cx"], "reachable": ["agy-live", "agy-pend", "cx"],
            "agents": [{"name": "agy-live", "box": "machine-a", "vendor": "agy", "this_box": True},
                       {"name": "agy-pend", "box": "machine-a", "vendor": "agy", "this_box": True, "leg_mode": "pending"},
                       {"name": "cx", "box": "machine-a", "vendor": "codex", "this_box": True}]}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    rows = {r[0]: r[4] for r in _rows(capsys.readouterr().out)}
    assert rc == 0 and rows == {"agy-live": "ready", "agy-pend": "pending", "cx": "ready"}


def _agy_leg(legs: Path, conv: str, name: str, agy_pid: int) -> None:
    import json
    import os

    proc = us._core_module("proc")
    legs.mkdir(parents=True, exist_ok=True)
    (legs / f"{conv}.json").write_text(json.dumps({
        "mode": "pending", "spooled": True, "agy_pid": agy_pid, "agy_proc_start": proc.proc_start(agy_pid) if agy_pid == os.getpid() else "x",
        "conversation": conv, "name": name}))


def test_list_shows_a_live_agy_process_alive_beside_its_pending_state_and_a_dead_one_not(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    import os

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "agy" / "brain"))
    legs = tmp_path / "settings" / "unimatrix" / "agy-legs"
    _agy_leg(legs, "conv-live", "agy-repo-aaaaaaaaaa-on-box", os.getpid())
    _agy_leg(legs, "conv-dead", "agy-repo-bbbbbbbbbb-on-box", 2 ** 22 + 12345)
    row = {"box": "box", "vendor": "agy", "this_box": True, "leg_mode": "pending"}
    resp = {"ok": True, "peers": [], "reachable": ["agy-repo-aaaaaaaaaa-on-box", "agy-repo-bbbbbbbbbb-on-box", "agy-nolog", "cx"],
            "agents": [{"name": "agy-repo-aaaaaaaaaa-on-box", **row}, {"name": "agy-repo-bbbbbbbbbb-on-box", **row},
                       {"name": "agy-nolog", **row}, {"name": "cx", "box": "box", "vendor": "codex", "this_box": True}]}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    rows = {r[0]: (r[4], r[5]) for r in _rows(capsys.readouterr().out)}
    assert rc == 0 and rows == {"agy-repo-aaaaaaaaaa-on-box": ("pending", "yes"), "agy-repo-bbbbbbbbbb-on-box": ("pending", "no"),
                                "agy-nolog": ("pending", "-"), "cx": ("session", "-")}


def test_list_shows_a_presence_locked_agy_row_without_a_leg_record_alive(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    import hashlib

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "agy" / "brain"))
    presence = tmp_path / "agy" / "presence"
    presence.mkdir(parents=True)
    (presence / "conv-lock.lock").write_bytes(b"")
    (presence / "conv-gone.lock").write_bytes(b"")
    name = f"agy-repo-{hashlib.sha256(b'conv-lock').hexdigest()[:10]}-on-box"
    gone = f"agy-repo-{hashlib.sha256(b'conv-gone').hexdigest()[:10]}-on-box"
    proc = us._core_module("proc")
    monkeypatch.setattr(proc, "agy_presence_held", lambda conv, presence_dir=None: conv == "conv-lock")
    row = {"box": "box", "vendor": "agy", "this_box": True}
    resp = {"ok": True, "peers": [name], "reachable": [name, gone], "agents": [{"name": name, **row}, {"name": gone, **row}]}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    rows = {r[0]: (r[4], r[5]) for r in _rows(capsys.readouterr().out)}
    assert rc == 0 and rows == {name: ("ready", "yes"), gone: ("session", "no")}


def test_list_marks_a_stale_row_not_alive_and_a_far_agy_row_unprobed(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    resp = {"ok": True, "peers": [], "reachable": ["gone", "far"],
            "agents": [{"name": "gone", "box": "b", "vendor": "claude", "this_box": False, "stale": True},
                       {"name": "far", "box": "b", "vendor": "agy", "this_box": False}]}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    rows = {r[0]: (r[4], r[5]) for r in _rows(capsys.readouterr().out)}
    assert rc == 0 and rows == {"gone-b": ("stale", "no"), "far": ("session", "-")}


def test_list_prints_pending_for_a_far_mirrored_pending_agy_row_projected_by_agent_row(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    bin_dir = Path(__file__).resolve().parents[1]
    for mod in [m for m in sys.modules if m == "_unimatrix" or m.startswith("_unimatrix.")]:
        monkeypatch.delitem(sys.modules, mod)
    monkeypatch.syspath_prepend(str(bin_dir))
    pkg_dir = bin_dir / "_unimatrix"
    pkg_spec = importlib.util.spec_from_file_location("_unimatrix", pkg_dir / "__init__.py", submodule_search_locations=[str(pkg_dir)])
    pkg = importlib.util.module_from_spec(pkg_spec)
    monkeypatch.setitem(sys.modules, "_unimatrix", pkg)
    pkg_spec.loader.exec_module(pkg)
    spec = importlib.util.spec_from_file_location("unimatrix_peer_contract_send_t", bin_dir / "unimatrix-peer-contract.py")
    contract = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(contract)
    entry = {"pid": 1, "name": "agy-repo-abc-on-farbox.farbox", "unimatrixVendor": "agy",
             "unimatrixBox": "farbox", "leg_mode": "pending"}
    row = contract.agent_row(entry, "machine-a")
    assert row["leg_mode"] == "pending" and row["this_box"] is False
    assert "leg_mode" not in contract.agent_row({**entry, "leg_mode": "live"}, "machine-a")
    resp = {"ok": True, "peers": [], "reachable": [row["name"]], "agents": [row]}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    rows = {r[0]: (r[1], r[2], r[4]) for r in _rows(capsys.readouterr().out)}
    assert rc == 0 and rows == {row["name"]: ("farbox", "no", "pending")}


def test_send_over_a_mirror_only_forward_says_handed_never_seen_and_no_reached(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: {"side": "mirror-out", "ok": True, "transport": "push", "reached": "fe"})
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True, "reached": "fe", "reached_box": "gipsy"},
                 ["--to", "fe", "hi"])
    cap = capsys.readouterr()
    assert rc == 0 and "handed to fe: m; the relay's mirror socket" in cap.out and "delivered" not in cap.out
    assert "reached" not in cap.out and "sent to" not in cap.out


def test_send_to_a_mirror_a_bridge_handed_off_keeps_its_session_and_box_note(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: {"ok": True, "box": "machine-a", "transport": "ssh", "injected": True, "reached_session": "s1"})
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True, "reached": "fe", "reached_box": "machine-a"},
                 ["--to", "fe", "hi"])
    out = capsys.readouterr().out
    assert rc == 0 and "handed to fe: m (handed to fe on machine-a)" in out and "mirrored" not in out


def test_send_whose_reader_had_not_drained_carries_the_relay_advisory(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    adv = "delivered-unconfirmed: write completed, reader had not drained within the flush deadline"
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: {"ok": True, "advisory": adv, "injected": True, "reached_session": "s1"})
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "fe", "hi"])
    assert rc == 0 and f"handed to fe: m{us._route_note({})} [{adv}]" in capsys.readouterr().out


def test_send_to_a_mirror_with_no_recorded_outcome_is_undelivered_and_exits_one(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: None)
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "fe", "hi"])
    cap = capsys.readouterr()
    assert rc == 1 and "sent to" not in cap.out
    assert "unconfirmed: fe: no far ingest ack within" in cap.err and "receiver enqueue: unknown" in cap.err
    assert "`receipts fe " in cap.err


def test_a_refused_row_says_not_enqueued_and_an_unconfirmed_row_says_unknown(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    for row, state in (({"ok": False, "error": "relay: target mismatch"}, "not_handed"),
                       ({"ok": False, "error": "ssh exit 255: x; far write unconfirmed; check", "unconfirmed": True}, "unknown")):
        monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt, row=row: row)
        rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "fe", "hi"])
        assert rc == 1 and f"receiver enqueue: {state}" in capsys.readouterr().err
    assert us.enqueue_state({"ok": True}) == "handed" and us.enqueue_state(None) == "unknown"


def test_a_far_codex_steer_loss_does_not_signal_retry(monkeypatch, capsys):
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    row = {"ok": False, "unconfirmed": True,
           "error": "relay: delivery failed: Codex steering acknowledgement unavailable; delivery is uncertain"}
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: row)
    rc, router = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "fe", "hi"])
    cap = capsys.readouterr()
    assert len(router.reqs) == 1
    assert rc == 0 and "receiver enqueue: unknown" in cap.err
    assert "a retry may duplicate" in cap.err and not cap.out


def test_a_far_row_with_no_native_receipt_is_unknown_never_not_enqueued(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    row = {"ok": False, "error": "delivery to gipsy-2 returned no native receipt"}
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: row)
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "fe", "hi"])
    cap = capsys.readouterr()
    assert rc == 1 and "receiver enqueue: unknown" in cap.err and "not_handed" not in cap.err
    assert cap.err.startswith("delivery unconfirmed:") and "undelivered" not in cap.err
    assert "a retry may duplicate" in cap.err
    refusal = {"ok": False, "error": "delivery failed: not-receiving: Muse leg not live"}
    assert us.enqueue_state(refusal) == "not_handed"


def test_hostless_mirror_rows_still_count_as_mirrors(monkeypatch: pytest.MonkeyPatch) -> None:
    base = {"name": "grp.farbox", "unimatrixFarName": "grp", "pid": 7}
    for extra in ({"macSocketPath": "/far/s.sock"}, {"unimatrixBox": "machine-a"}, {"unimatrixRemote": "farbox"}):
        monkeypatch.setattr(us, "_session_entries", lambda extra=extra: [{**base, **extra}])
        assert us._mirror_name("grp") == "grp.farbox" and us._mirror_name("grp.farbox") == "grp.farbox"


def test_a_plain_local_row_is_not_a_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(us, "_session_entries", lambda: [{"name": "grp", "pid": 7}])
    assert us._mirror_name("grp") == ""


def test_a_live_local_name_is_not_retargeted_to_a_far_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(us, "_session_entries", lambda: [
        {"name": "grok-example-retrieval-repo", "pid": 7},
        {"name": "grok-example-retrieval-repo.mac-mini-lan", "unimatrixFarName": "grok-example-retrieval-repo",
         "unimatrixRemote": "mac-mini", "pid": 8},
    ])
    assert us._mirror_name("grok-example-retrieval-repo") == ""
    assert us._mirror_name("grok-example-retrieval-repo.mac-mini-lan") == "grok-example-retrieval-repo.mac-mini-lan"


def test_short_machine_a_alias_uses_canonical_delivery_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(us, "_session_entries", lambda: [
        {"name": "grp.machine-a.local", "unimatrixFarName": "grp", "unimatrixBox": "machine-a", "pid": 7}
    ])
    assert us._mirror_name("grp.machine-a") == "grp.machine-a.local"


def test_send_to_a_non_mirror_never_waits_for_a_relay_outcome(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: "")
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: (_ for _ in ()).throw(AssertionError("waited")))
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "x", "hi"])
    assert rc == 0 and "sent to x" in capsys.readouterr().out


def _deliveries(tmp_path, monkeypatch, rows) -> None:
    import json
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    p = tmp_path / "unimatrix" / "deliveries.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_unrelated_receipts_skip_decoding_and_an_escaped_id_still_matches(monkeypatch, tmp_path):
    _deliveries(tmp_path, monkeypatch, [{"msg_id": "other", "at": 5}] * 500)
    path = tmp_path / "unimatrix" / "deliveries.jsonl"
    with path.open("ab") as journal:
        journal.write(br'{"msg_id":"\u0070robe","at":5,"target":"fe (pid 1)","ok":true}' + b"\n")
    loads = us.json.loads
    decoded = []

    def count(line):
        decoded.append(line)
        return loads(line)

    monkeypatch.setattr(us.json, "loads", count)
    assert us.relay_outcome("fe", 1, {"msg_id": "probe"}, wait=0)["ok"]
    assert len(decoded) == 1


def test_relay_outcome_reads_the_named_targets_row_after_the_send_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _deliveries(tmp_path, monkeypatch, [
        {"msg_id": "m", "at": 50, "target": "fe (pid 9, session s)", "ok": True},
        {"msg_id": "m", "at": 150, "target": "other (pid 9, session s)", "ok": False, "error": "x"},
        {"msg_id": "m", "at": 150, "target": "fe (pid 9, session s)", "ok": False, "error": "far relay lacks send-session; upgrade it"},
    ])
    out = us.relay_outcome("fe", 100, {"msg_id": "m"}, wait=0)
    assert out["ok"] is False and "send-session" in out["error"]
    assert us.relay_outcome("fe", 200, {"msg_id": "m"}, wait=0) is None


def test_relay_outcome_waits_for_a_row_the_bridge_has_not_written_yet(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _deliveries(tmp_path, monkeypatch, [])
    clock = {"t": 0.0}
    p = tmp_path / "unimatrix" / "deliveries.jsonl"

    def sleep(s) -> None:
        clock["t"] += s
        if clock["t"] >= 1:
            p.write_text('{"msg_id": "m", "at": 5, "target": "fe (pid 9, session s)", "ok": true}\n', encoding="utf-8")

    out = us.relay_outcome("fe", 1, {"msg_id": "m"}, wait=10, sleep=sleep, now=lambda: clock["t"])
    assert out == {"msg_id": "m", "at": 5, "target": "fe (pid 9, session s)", "ok": True}


def _mirror_unmirrored_by_the_send(monkeypatch, tmp_path, row) -> None:
    """A live labelled mirror that the roster sync drops (misroute) as the router answers; the bridge's row is `row`."""
    import time
    state = {"sent": False}
    entry = {"name": "grp.farbox", "unimatrixFarName": "grp", "unimatrixRemote": "farbox", "pid": 7}
    monkeypatch.setattr(us, "_session_entries", lambda: [] if state["sent"] else [entry])
    _deliveries(tmp_path, monkeypatch, [{"msg_id": "m", "at": time.time() + 60, "target": "grp.farbox (pid 9, session s)", **row}])

    class Router(_FakeRouter):
        def request_line(self, ctl, req):
            state["sent"] = True
            return super().request_line(ctl, req)

    router = Router({"ok": True, "msg_id": "m", "written": True})
    monkeypatch.setattr(us, "_router", lambda: router)
    monkeypatch.setattr(us, "RELAY_SETTLE_SECONDS", 0)


def test_a_mirror_unmirrored_during_the_send_still_reports_the_bridges_failed_row(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _mirror_unmirrored_by_the_send(monkeypatch, tmp_path, {"ok": False, "error": "addressed grp.farbox, endpoint is grp; re-mirror"})
    assert us.main(["--to", "grp", "hi"]) == 1
    cap = capsys.readouterr()
    assert "sent to" not in cap.out and "undelivered: grp: addressed grp.farbox" in cap.err


def test_a_mirror_unmirrored_during_the_send_still_confirms_the_bridges_ok_row(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _mirror_unmirrored_by_the_send(monkeypatch, tmp_path, {"ok": True, "injected": True, "reached_session": "s1"})
    assert us.main(["--to", "grp", "hi"]) == 0
    assert "handed to grp:" in capsys.readouterr().out


def test_sent_and_undelivered_lines_name_the_recorded_box_and_transport(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: {"ok": True, "box": "macmini", "transport": "tunnel", "injected": True, "reached_session": "s1"})
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "fe", "hi"])
    assert rc == 0 and "handed to fe: m [box macmini, transport tunnel]" in capsys.readouterr().out
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: {"ok": False, "error": "boom", "box": "macmini", "transport": "ssh"})
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "fe", "hi"])
    assert rc == 1 and "undelivered: fe: boom [box macmini, transport ssh]" in capsys.readouterr().err


def test_a_row_from_an_older_bridge_prints_box_unknown(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: {"ok": True, "injected": True, "reached_session": "s1"})
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "fe", "hi"])
    assert rc == 0 and "handed to fe: m [box unknown]" in capsys.readouterr().out


def test_settle_wait_outlasts_the_bridges_far_leg() -> None:
    bridge = (Path(us.__file__).parent / "unimatrix-bridge.py").read_text(encoding="utf-8")
    leg = int(re.search(r"\.run\(command, data, timeout=(\d+)\)", bridge).group(1))
    assert us.RELAY_SETTLE_SECONDS > leg


def test_own_session_name_is_the_ancestor_session_and_cli_send_carries_it(monkeypatch: pytest.MonkeyPatch) -> None:
    parents = {50: 40, 40: 30, 30: 1}
    entries = [{"name": "coordinator-content-repo-3b", "pid": 30}, {"name": "other", "pid": 99}]
    assert us.own_session_name(entries, parents.get, 50) == "coordinator-content-repo-3b"
    assert us.own_session_name(entries, parents.get, 1) == ""
    monkeypatch.setattr(us, "own_session_name", lambda: "coordinator-content-repo-3b")
    monkeypatch.setattr(us, "own_target", lambda: "")
    rc, fake = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "fe", "hi"])
    assert fake.reqs[0]["as_session"] == "coordinator-content-repo-3b"


def test_mirror_label_is_stable_across_ssh_alias_generations_and_old_name_stays_an_alias() -> None:
    roster = us._sibling("unimatrix-roster.py", "unimatrix_roster_label_t")
    contract = us._sibling("unimatrix-peer-contract.py", "unimatrix_contract_label_t")
    assert roster.labelled("coordinator-content-repo-3b", "Mac-mini.local") == roster.labelled("coordinator-content-repo-3b", "u@Mac-mini") == "coordinator-content-repo-3b.Mac-mini"
    row = {"name": "coordinator-content-repo-3b.Mac-mini", "unimatrixRemote": "Mac-mini"}
    assert "coordinator-content-repo-3b.Mac-mini.local" in contract.mirror_addresses(row)
    assert "coordinator-content-repo-3b.Mac-mini" in contract.mirror_addresses({**row, "name": "coordinator-content-repo-3b.Mac-mini.local"})
    bridge = us._sibling("unimatrix-bridge.py", "unimatrix_bridge_label_t")
    assert bridge._roster_wrote_name("coordinator-content-repo-3b.Mac-mini", "coordinator-content-repo-3b", "Mac-mini.local")
    assert bridge._roster_wrote_name("coordinator-content-repo-3b.Mac-mini.local", "coordinator-content-repo-3b", "Mac-mini.local")


def _gem(monkeypatch, holder, entries):
    monkeypatch.setattr(us, "_session_entries", lambda: entries)
    monkeypatch.setattr(us, "_router", lambda: (_ for _ in ()).throw(AssertionError("router contacted")))
    monkeypatch.setattr(us._core_module("gem_holder"), "_read_holder", lambda: (holder, holder is None))


def test_gem_prints_holder_box_evidence_and_the_exact_send_command_without_a_router(monkeypatch, capsys) -> None:
    holder = {"live": True, "session_id": "s9", "peer_name": "group-em-9d", "box_id": "macmini"}
    _gem(monkeypatch, holder, [{"name": "group-em-9d", "pid": 5, "sessionId": "s9"}])
    assert us.main(["--gem"]) == 0
    out = capsys.readouterr().out.splitlines()
    launcher = "unimatrix-send.exe" if us._windows() else "unimatrix-send.py"
    assert out == ["G-EM: group-em-9d (box macmini, record)",
                   f"reach: {launcher} --to group-em-9d '<message>'"]


def test_gem_reach_names_a_far_holder_by_its_full_address(monkeypatch, capsys) -> None:
    holder = {"live": True, "session_id": "s9", "peer_name": "group-em-9d", "box_id": "machine-a", "remote": True}
    _gem(monkeypatch, holder, [{"name": "group-em-9d.machine-a", "unimatrixFarName": "group-em-9d", "unimatrixRemote": "machine-a",
                                "pid": 5, "sessionId": "s9", "unimatrixFarSeen": int(time.time() * 1000)}])
    assert us.main(["--gem"]) == 0
    launcher = "unimatrix-send.exe" if us._windows() else "unimatrix-send.py"
    assert f"reach: {launcher} --to group-em-9d.machine-a '<message>'" in capsys.readouterr().out


def test_gem_reach_ignores_a_stale_row_listed_before_the_fresh_row(monkeypatch, capsys) -> None:
    holder = {"live": True, "session_id": "s9", "peer_name": "group-em-d1", "box_id": "machine-a", "remote": True}
    now_ms = int(time.time() * 1000)
    far = {"unimatrixFarName": "group-em-d1", "unimatrixRemote": "machine-a", "pid": 5, "sessionId": "s9"}
    _gem(monkeypatch, holder, [{**far, "name": "group-em-d1.machine-a-lan", "unimatrixFarSeen": now_ms - 600_000},
                               {**far, "name": "group-em-d1.192-168-0-243", "unimatrixFarSeen": now_ms}])
    assert us.main(["--gem"]) == 0
    out = capsys.readouterr().out
    launcher = "unimatrix-send.exe" if us._windows() else "unimatrix-send.py"
    assert f"reach: {launcher} --to group-em-d1.192-168-0-243 '<message>'" in out
    assert "machine-a-lan" not in out


@pytest.mark.parametrize("holder,entries,word", [
    (False, [], "vacant"),
    (None, [], "unknown"),
    (False, [{"name": "group-em-1a", "pid": 1, "sessionId": "a"}, {"name": "group-em-2b", "pid": 2, "sessionId": "b"}], "ambiguous"),
])
def test_gem_exits_one_with_distinct_text_when_not_exactly_one_live_holder(monkeypatch, capsys, holder, entries, word) -> None:
    _gem(monkeypatch, holder, entries)
    assert us.main(["--gem"]) == 1
    cap = capsys.readouterr()
    assert cap.out == "" and f"G-EM {word}" in cap.err


@pytest.mark.parametrize("extra", [["hi"], ["--to", "x"], ["--list"]])
def test_gem_refuses_text_to_and_list(monkeypatch, capsys, extra) -> None:
    _gem(monkeypatch, False, [])
    with pytest.raises(SystemExit) as exc:
        us.main(["--gem", *extra])
    assert exc.value.code == 2 and "--gem takes no text, --to or --list" in capsys.readouterr().err


def test_a_miss_prints_stem_sharing_live_sessions_and_drops_the_agents_line(monkeypatch, capsys) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: "")
    rc, _ = _run(monkeypatch, {"ok": False, "error": "no session is registered under the name foo-em",
                               "same_stem": ["foo-e7", "foo-15"], "peers": ["a", "b"]}, ["--to", "foo-em", "hi"])
    err = capsys.readouterr().err
    assert rc == 1 and "no session is registered under the name foo-em" in err and "no unique" not in err
    assert "foo-e7, foo-15" in err and "agents:" not in err and "nearest" not in err


def test_a_near_miss_refusal_prints_did_you_mean_on_stderr_and_exits_non_zero(monkeypatch, capsys) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: "")
    typed, real = "example-game-workbench-repo-codex-machine-a-193", "claude-unreal-holode-codex-machine-a-193"
    rc, _ = _run(monkeypatch, {"ok": False, "miss": True, "peers": [],
                               "error": f"no session is registered under the name {typed}; did you mean {real}"},
                 ["--to", typed, "probe"])
    assert rc == 1 and f"did you mean {real}" in capsys.readouterr().err


def test_a_miss_asks_the_router_for_one_mirror_repull_then_resends_once(monkeypatch, capsys) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: "")
    rc, router = _run(monkeypatch, {"ok": False, "miss": True, "error": "no session is registered under the name zz-1"},
                      ["--to", "zz-1", "hi"])
    assert rc == 1
    assert [r.get("op") for r in router.reqs][:3] == ["send", "sync-mirrors", "send"]
    assert [r.get("op") for r in router.reqs].count("sync-mirrors") == 1
    assert router.reqs[1].get("repull") is True and router.reqs[0] == router.reqs[2]
    assert "undelivered: zz-1: no session is registered under the name zz-1" in capsys.readouterr().err


def test_a_repull_request_binds_to_one_supervisor_generation_and_wakes_its_wait(monkeypatch, tmp_path) -> None:
    roster = us._sibling("unimatrix-roster.py", "unimatrix_roster_repull_probe")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    me = os.getpid()
    assert not roster.repull_pending(me, "born")
    roster.request_repull(me, "born")
    assert roster.repull_pending(me, "born") and not roster.repull_pending(me, "another-birth")
    monkeypatch.setattr(roster, "stop_requested", lambda own: False)
    assert roster.wait_or_stop(30, "born", sleep=lambda s: pytest.fail("slept despite a pending repull")) is False
    roster.clear_repull(me)
    assert not roster.repull_pending(me, "born")


def test_a_refusal_that_is_not_a_miss_asks_for_no_repull(monkeypatch, capsys) -> None:
    rc, router = _run(monkeypatch, {"ok": False, "error": "no unique live session named zz-1"}, ["--to", "zz-1", "hi"])
    assert rc == 1 and [r.get("op") for r in router.reqs] == ["send"]


def test_a_miss_with_no_stem_sharing_session_prints_no_hint_and_no_agents_line(monkeypatch, capsys) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: "")
    rc, _ = _run(monkeypatch, {"ok": False, "error": "no session is registered under the name zz-1",
                               "same_stem": [], "peers": ["mistral", "codex"]}, ["--to", "zz-1", "hi"])
    err = capsys.readouterr().err
    assert rc == 1 and "sharing its stem" not in err and "agents:" not in err and "mistral" not in err


def test_a_refusal_without_same_stem_keeps_the_agents_line(monkeypatch, capsys) -> None:
    monkeypatch.setattr(us, "_mirror_name", lambda n: "")
    rc, _ = _run(monkeypatch, {"ok": False, "error": "no peer", "peers": ["a", "b"]}, ["--to", "fo", "hi"])
    err = capsys.readouterr().err
    assert rc == 1 and "agents: a, b" in err and "sharing its stem" not in err


def _far_entries(monkeypatch):
    far = {"name": "grp.farbox", "unimatrixFarName": "grp", "unimatrixRemote": "farbox", "pid": 7}
    local = {"name": "Grp", "pid": 8}
    monkeypatch.setattr(us, "_session_entries", lambda: [far, local])


def test_a_cased_far_name_the_router_folded_waits_on_the_relay_row_and_a_failed_row_is_not_sent(monkeypatch, capsys) -> None:
    monkeypatch.setattr(us, "_session_entries", lambda: [{"name": "grp.farbox", "unimatrixFarName": "grp", "unimatrixRemote": "farbox", "pid": 7}])
    seen = []
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: seen.append(n) or {"ok": False, "error": "refused"})
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True, "resolved_to": "grp"}, ["--to", "GRP", "hi"])
    cap = capsys.readouterr()
    assert rc == 1 and seen == ["grp.farbox"] and "sent to" not in cap.out and "undelivered: grp: refused" in cap.err


def test_an_exact_local_name_beside_a_differently_cased_far_mirror_never_waits(monkeypatch, capsys) -> None:
    _far_entries(monkeypatch)
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: (_ for _ in ()).throw(AssertionError("waited")))
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "Grp", "hi"])
    assert rc == 0 and "sent to Grp" in capsys.readouterr().out


_SID = "01a22e27-44e5-7b00-9bd0-0595fbe6e972"


def _dead_pid() -> int:
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def _alive_for(monkeypatch, capsys, vendor, name, this_box=True) -> str:
    resp = {"ok": True, "peers": [name], "reachable": [name],
            "agents": [{"name": name, "box": "mac", "vendor": vendor, "this_box": this_box}]}
    rc, _ = _run(monkeypatch, resp, ["--list"])
    assert rc == 0
    return _rows(capsys.readouterr().out)[0][5]


def _claude_entry(tmp_path: Path, name: str, pid: int, **extra) -> None:
    import json
    sess = tmp_path / "host" / "claude" / "sessions"
    sess.mkdir(parents=True, exist_ok=True)
    (sess / f"{pid}.json").write_text(json.dumps({"name": name, "pid": pid, "sessionId": f"s{pid}", **extra}))


def test_list_alive_for_claude_is_yes_when_live_no_when_dead_unknown_without_evidence(monkeypatch, capsys, tmp_path) -> None:
    import os
    _claude_entry(tmp_path, "live-claude", os.getpid())
    _claude_entry(tmp_path, "dead-claude", _dead_pid())
    assert _alive_for(monkeypatch, capsys, "claude", "live-claude") == "yes"
    assert _alive_for(monkeypatch, capsys, "claude", "dead-claude") == "no"
    assert _alive_for(monkeypatch, capsys, "claude", "nobody") == "unknown"


def test_list_alive_for_a_far_row_is_unknown_without_a_fresh_relay_stamp(monkeypatch, capsys, tmp_path) -> None:
    import os
    import time
    _claude_entry(tmp_path, "far-claude", os.getpid())
    _claude_entry(tmp_path, "far-fresh", os.getpid(), unimatrixFarLiveAt=time.time())
    for vendor in ("claude", "muse"):
        assert _alive_for(monkeypatch, capsys, vendor, "far-claude", this_box=False) == "unknown"
    for vendor in ("vibe", "mistral"):
        assert _alive_for(monkeypatch, capsys, vendor, "far-claude", this_box=False) == "unverified"
    assert _alive_for(monkeypatch, capsys, "claude", "far-fresh", this_box=False) == "unknown"


def _vibe_lock(tmp_path: Path, pid: int, held: bool, monkeypatch) -> None:
    import json
    active = tmp_path / "host" / "vibe" / "logs" / "session" / "active"
    active.mkdir(parents=True)
    (active / f"{_SID}.lock.json").write_text(json.dumps({"session_id": _SID, "process_id": pid}))
    monkeypatch.setattr(us._core_module("proc"), "agy_presence_held", lambda sid, presence_dir=None: held)


def test_list_alive_for_vibe_follows_the_active_lock(monkeypatch, capsys, tmp_path) -> None:
    import os
    assert _alive_for(monkeypatch, capsys, "vibe", f"vibe-{_SID}") == "unknown"
    _vibe_lock(tmp_path, os.getpid(), True, monkeypatch)
    assert _alive_for(monkeypatch, capsys, "vibe", f"vibe-{_SID}") == "yes"
    assert _alive_for(monkeypatch, capsys, "vibe", "vibe-" + _SID.replace("0", "1")) == "unknown"


def test_list_alive_for_vibe_is_no_when_the_lock_outlived_its_process(monkeypatch, capsys, tmp_path) -> None:
    _vibe_lock(tmp_path, _dead_pid(), False, monkeypatch)
    assert _alive_for(monkeypatch, capsys, "vibe", f"vibe-{_SID}") == "no"


def test_list_alive_for_vibe_resolves_a_host_sessions_alias(monkeypatch, capsys, tmp_path) -> None:
    import json
    import os
    _vibe_lock(tmp_path, os.getpid(), True, monkeypatch)
    folder = tmp_path / "host" / "settings" / "host-sessions" / "mistral"
    folder.mkdir(parents=True)
    (folder / f"{_SID}.json").write_text(json.dumps({"provider": "mistral", "session_id": _SID, "name": "vibe-ada"}))
    assert _alive_for(monkeypatch, capsys, "vibe", "vibe-ada") == "yes"


def _mistral_list(monkeypatch, capsys, name, target=None, peers=True) -> list:
    row = {"name": name, "box": "mac", "vendor": "mistral", "this_box": True, **({"target": target} if target else {})}
    rc, _ = _run(monkeypatch, {"ok": True, "peers": [name] if peers else [], "reachable": [name], "agents": [row]},
                 ["--list"])
    assert rc == 0
    return _rows(capsys.readouterr().out)[0]


def test_list_shows_a_mistral_row_as_session_with_alive_by_its_target_sid(monkeypatch, capsys, tmp_path) -> None:
    import os
    _vibe_lock(tmp_path, os.getpid(), True, monkeypatch)
    row = _mistral_list(monkeypatch, capsys, "agent-klabauter-mistral-mac-mini-loc-1", target=_SID)
    assert row[4] == "session" and row[5] == "yes"


def test_list_reads_a_dead_loc_named_mistral_row_alive_no_and_never_ready(monkeypatch, capsys, tmp_path) -> None:
    _vibe_lock(tmp_path, _dead_pid(), False, monkeypatch)
    row = _mistral_list(monkeypatch, capsys, "agent-klabauter-mistral-mac-mini-loc-2", target=_SID)
    assert row[4] == "session" and row[5] == "no"
    assert _mistral_list(monkeypatch, capsys, "agent-klabauter-mistral-mac-mini-loc-2")[5] == "unknown"


def _muse_leg(tmp_path: Path, pid: int, hint_pid: int) -> None:
    import json
    proc = us._core_module("proc")
    native = tmp_path / "host" / "xdg" / "muse" / "runtime" / "muse" / "sessions" / f"{_SID}.json"
    native.parent.mkdir(parents=True)
    native.write_text(json.dumps({"schema_version": 1, "session_id": _SID, "target_eligibility": "message_capable",
                                  "process_generation_hint": f"pid={hint_pid}"}))
    legs = tmp_path / "host" / "settings" / "unimatrix" / "muse-legs"
    legs.mkdir(parents=True)
    try:
        start = proc.proc_start(pid)
    except OSError:
        start = "gone"
    (legs / f"{_SID}.json").write_text(json.dumps({"session_id": _SID, "pid": pid, "proc_start": start,
                                                   "native_record": str(native)}))


def test_list_alive_for_muse_follows_the_owner_row(monkeypatch, capsys, tmp_path) -> None:
    import os
    assert _alive_for(monkeypatch, capsys, "muse", f"muse-{_SID}") == "unknown"
    _muse_leg(tmp_path, os.getpid(), os.getpid())
    assert _alive_for(monkeypatch, capsys, "muse", f"muse-{_SID}") == "yes"


def _muse_index(tmp_path: Path, name: str) -> None:
    import sqlite3
    db = tmp_path / "host" / "xdg" / "muse" / "session-index.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (session_id, session_name, logged_session_name)")
    conn.execute("INSERT INTO sessions VALUES (?, NULL, ?)", (_SID, name))
    conn.commit()
    conn.close()


def test_list_alive_for_muse_resolves_the_name_muse_gives_the_session(monkeypatch, capsys, tmp_path) -> None:
    import os
    _muse_leg(tmp_path, os.getpid(), os.getpid())
    assert _alive_for(monkeypatch, capsys, "muse", "swift-auriga") == "unknown"
    _muse_index(tmp_path, "swift-auriga")
    assert _alive_for(monkeypatch, capsys, "muse", "swift-auriga") == "yes"
    assert _alive_for(monkeypatch, capsys, "muse", "other-name") == "unknown"


def test_list_alive_for_muse_is_no_when_its_holder_is_proven_gone(monkeypatch, capsys, tmp_path) -> None:
    dead = _dead_pid()
    _muse_leg(tmp_path, dead, dead)
    assert _alive_for(monkeypatch, capsys, "muse", f"muse-{_SID}") == "no"


def test_list_prints_one_legend_line_for_session_and_ready(monkeypatch, capsys) -> None:
    rc, _ = _run(monkeypatch, {"ok": True, "peers": ["p"], "reachable": ["p"],
                               "agents": [{"name": "p", "box": "mac", "vendor": "codex"}]}, ["--list"])
    out = capsys.readouterr().out.split("\n")
    lines = [ln for ln in out if ln.startswith("STATE ready:")]
    assert rc == 0 and len(lines) == 1 and "session:" in lines[0] and "next turn" in lines[0]
    assert "unimatrix-send --inbox" in lines[0] and "without interrupting tools" in lines[0]
    assert out.index(lines[0]) < out.index("Send with unimatrix-send.py --to <listed-name> <message>.")


def test_send_with_a_native_target_and_a_session_name_carries_both(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(us, "own_target", lambda *a, **k: "origin")
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: "mac-claude")
    rc, fake = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "x", "hi"])
    assert rc == 0
    assert fake.reqs[0]["as_target"] == "origin" and fake.reqs[0]["as_session"] == "mac-claude"


def test_send_with_neither_target_nor_session_name_carries_no_as_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(us, "own_target", lambda *a, **k: "")
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: "")
    monkeypatch.setattr(us, "_vibe_route", lambda target: "")
    rc, fake = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "x", "hi"])
    assert rc == 0 and "as_session" not in fake.reqs[0]


def _anonymous_sender(monkeypatch: pytest.MonkeyPatch, resolved: str = "") -> None:
    monkeypatch.delenv("COORDINATOR_PARENT_SESSION_ID", raising=False)
    monkeypatch.setattr(us, "own_target", lambda *a, **k: "tgt")
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: resolved)
    monkeypatch.setattr(us, "_vibe_route", lambda target: "")
    monkeypatch.setattr(us, "_muse_route", lambda target, parent_of=None: "")
    monkeypatch.setattr(us, "_codex_route", lambda target: "")


def test_from_flag_names_an_anonymous_cli_sender_explicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    _anonymous_sender(monkeypatch)
    rc, fake = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--from", "me-peer", "--to", "x", "hi"])
    assert rc == 0 and fake.reqs[0]["as_session"] == "me-peer" and fake.reqs[0]["as_session_explicit"] is True
    rc, fake = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "x", "hi"])
    assert rc == 0 and "as_session" not in fake.reqs[0] and "as_session_explicit" not in fake.reqs[0]


def test_from_flag_matching_the_resolved_session_name_sends_without_the_explicit_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    _anonymous_sender(monkeypatch, "me-peer")
    rc, fake = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--from", "me-peer", "--to", "x", "hi"])
    assert rc == 0 and fake.reqs[0]["as_session"] == "me-peer" and "as_session_explicit" not in fake.reqs[0]


def test_from_flag_differing_from_the_resolved_session_name_is_refused_unsent(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _anonymous_sender(monkeypatch, "real-name")
    rc, fake = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--from", "other-name", "--to", "x", "hi"])
    err = capsys.readouterr().err
    assert rc == 1 and fake.reqs == []
    assert "--from other-name differs from this session's resolved name real-name" in err


def _codex_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(us, "_session_entries", lambda: [
        {"name": "other-peer", "target": "other-thread", "pid": 1},
        {"name": "codex-peer", "target": "thread-1", "sessionId": "thread-1", "pid": 2},
    ])


def test_codex_route_is_the_roster_name_of_the_row_owning_this_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    _codex_rows(monkeypatch)
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-1")
    assert us._codex_route("thread-1") == "codex-peer"
    assert us._codex_route("other-thread") == ""
    monkeypatch.setenv("CODEX_THREAD_ID", "different")
    assert us._codex_route("thread-1") == ""


def test_send_from_a_codex_thread_stamps_the_registered_peer_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _codex_rows(monkeypatch)
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-1")
    monkeypatch.setattr(us, "own_target", lambda *a, **k: "thread-1")
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: "")
    monkeypatch.setattr(us, "_vibe_route", lambda target: "")
    monkeypatch.setattr(us, "_muse_route", lambda target, parent_of=None: "")
    rc, fake = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "x", "hi"])
    assert rc == 0 and fake.reqs[0]["as_session"] == "codex-peer"


def test_send_without_a_matching_codex_thread_carries_no_as_session(monkeypatch: pytest.MonkeyPatch) -> None:
    _codex_rows(monkeypatch)
    monkeypatch.setenv("CODEX_THREAD_ID", "unregistered")
    monkeypatch.setattr(us, "own_target", lambda *a, **k: "unregistered")
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: "")
    monkeypatch.setattr(us, "_vibe_route", lambda target: "")
    monkeypatch.setattr(us, "_muse_route", lambda target, parent_of=None: "")
    rc, fake = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "x", "hi"])
    assert rc == 0 and "as_session" not in fake.reqs[0]


def _native_muse(tmp_path: Path, pid: int) -> None:
    """Writes a message-capable native Muse record for `_SID` naming `pid`."""
    import json
    native = tmp_path / "host" / "xdg" / "muse" / "runtime" / "muse" / "sessions" / f"{_SID}.json"
    native.parent.mkdir(parents=True)
    native.write_text(json.dumps({"schema_version": 1, "session_id": _SID, "target_eligibility": "message_capable",
                                  "process_generation_hint": f"pid={pid}"}))


def test_own_target_returns_the_muse_root_over_an_inherited_claude_id(tmp_path) -> None:
    import os
    _native_muse(tmp_path, os.getpid())
    assert us.own_target({"CLAUDE_SESSION_ID": "claude-inherited"}, parent_of=lambda p: None) == _SID


def test_own_target_keeps_claude_id_when_the_sessions_directory_is_missing(tmp_path) -> None:
    assert us.own_target({"CLAUDE_SESSION_ID": "claude-inherited"}) == "claude-inherited"


def test_own_target_keeps_claude_id_with_no_muse_ancestor(tmp_path) -> None:
    import os
    _native_muse(tmp_path, os.getppid())
    assert us.own_target({"CLAUDE_SESSION_ID": "claude-inherited"}, parent_of=lambda p: None) == "claude-inherited"


def test_own_target_keeps_claude_id_when_psutil_is_absent(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    _native_muse(tmp_path, os.getpid())
    monkeypatch.setitem(sys.modules, "psutil", None)
    assert us.own_target({"CLAUDE_SESSION_ID": "claude-inherited"}, parent_of=lambda p: None) == "claude-inherited"


def test_own_target_ignores_a_record_older_than_its_process(tmp_path) -> None:
    import os
    _native_muse(tmp_path, os.getpid())
    rec = next((tmp_path / "host" / "xdg").rglob(f"{_SID}.json"))
    os.utime(rec, (1, 1))
    assert us.own_target({"CLAUDE_SESSION_ID": "claude-inherited"}, parent_of=lambda p: None) == "claude-inherited"


def test_own_target_with_muse_session_id_set_still_needs_a_verified_root(tmp_path) -> None:
    with pytest.raises(ValueError):
        us.own_target({"MUSE_SESSION_ID": _SID, "CLAUDE_SESSION_ID": "claude-inherited"})


def test_muse_route_is_the_roster_name_of_the_ancestor_root(monkeypatch, tmp_path) -> None:
    import os
    _native_muse(tmp_path, os.getpid())
    _muse_index(tmp_path, "swift-auriga")
    step = lambda p: None
    assert us._muse_route(_SID, step) == us._core_module("adapters.muse").roster_row(_SID, {_SID: "swift-auriga"})["name"]
    assert us._muse_route("other-sid", step) == ""


def test_enqueue_state_no_native_receipt_is_unknown_and_a_plain_refusal_is_not_enqueued() -> None:
    unconfirmed = {"ok": False, "error": f"relay: delivery to p {us.NO_NATIVE_RECEIPT}"}
    assert us.enqueue_state(unconfirmed) == "unknown"
    assert us.enqueue_state({"ok": False, "error": "relay: refused by far router"}) == "not_handed"
    assert us.enqueue_state({"ok": False, "unconfirmed": True, "error": "ssh broke"}) == "unknown"
    assert us.enqueue_state({"ok": True}) == "handed"
    assert us.enqueue_state(None) == "unknown"


def test_no_native_receipt_literal_matches_the_router_refusal_text() -> None:
    router = (Path(__file__).resolve().parents[1] / "unimatrix-peer-router.py").read_text(encoding="utf-8")
    assert us.NO_NATIVE_RECEIPT in router


@pytest.mark.parametrize("reply", [
    {"ok": False, "error": "delivery failed: Codex steering acknowledgement unavailable; delivery is uncertain"},
    {"ok": False, "unconfirmed": True, "error": "receipt unavailable"},
])
def test_send_steer_receipt_loss_is_unconfirmed_and_does_not_signal_retry(monkeypatch, capsys, reply):
    monkeypatch.setattr(us, "_session_entries", lambda: [])
    monkeypatch.setattr(us, "own_target", lambda: "caller")
    monkeypatch.setattr(us, "own_session_name", lambda: "")
    monkeypatch.delenv("COORDINATOR_PARENT_SESSION_ID", raising=False)
    result, router = _run(monkeypatch, reply, ["--to", "codex-fixture", "offline probe"])
    captured = capsys.readouterr()
    assert len(router.reqs) == 1
    assert result == 0, captured.err
    assert "delivery unconfirmed" in captured.err and "check before resending" in captured.err
    assert "undelivered" not in captured.err
    assert not captured.out


_MACHINE_A_MIRROR = {"name": "codex-x.machine-a", "unimatrixMirror": True, "unimatrixFarName": "codex-x", "unimatrixBox": "mac"}
_OTHER_MIRROR = {"name": "codex-x.other", "unimatrixMirror": True, "unimatrixFarName": "codex-x", "unimatrixBox": "mac"}


def test_a_machine_a_suffixed_target_resolves_to_the_machine_a_mirror() -> None:
    assert us._mirror_name("codex-x.machine-a", [_OTHER_MIRROR, _MACHINE_A_MIRROR]) == "codex-x.machine-a"
    assert us._mirror_name("codex-x.machine-a.local", [_OTHER_MIRROR, _MACHINE_A_MIRROR]) == "codex-x.machine-a"


def test_a_machine_a_suffixed_target_never_resolves_to_another_boxs_mirror() -> None:
    assert us._mirror_name("codex-x.machine-a", [_OTHER_MIRROR]) == ""
    assert us._mirror_name("CODEX-X.MACHINE-A", [_OTHER_MIRROR]) == ""


def test_a_bare_target_still_resolves_to_its_mirror() -> None:
    assert us._mirror_name("codex-x", [_MACHINE_A_MIRROR]) == "codex-x.machine-a"


def test_a_machine_a_suffix_pins_lookup_even_when_another_boxs_mirror_carries_that_address() -> None:
    other = {**_OTHER_MIRROR, "unimatrixMirrorName": "codex-x.machine-a"}
    assert us._mirror_name("codex-x.machine-a", [other]) == ""


def _box_pin_send(monkeypatch: pytest.MonkeyPatch, to: str, resp: dict, entries: list) -> list:
    waited: list = []
    monkeypatch.setattr(us, "_session_entries", lambda: entries)
    monkeypatch.setattr(us, "own_target", lambda *a, **k: "caller")
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: "")
    monkeypatch.setattr(us, "_codex_route", lambda target: "")
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: waited.append(n) or {"ok": True, "injected": True, "reached_session": "s1"})
    rc, _ = _run(monkeypatch, resp, ["--to", to, "hi"])
    assert rc == 0
    return waited


def test_box_pin_machine_a_target_never_waits_on_a_gipsy_mirror_from_resolved_to_or_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    gipsy = {"name": "codex-x.gipsy", "unimatrixMirror": True, "unimatrixFarName": "codex-x", "unimatrixBox": "mac"}
    resp = {"ok": True, "msg_id": "m", "written": True, "resolved_to": "codex-x.gipsy",
            "wire_digest": "d", "reached": "codex-x.gipsy"}
    assert _box_pin_send(monkeypatch, "codex-x.machine-a", resp, [gipsy]) == []


def test_box_pin_machine_a_target_still_waits_on_its_own_machine_a_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    gipsy = {"name": "codex-x.gipsy", "unimatrixMirror": True, "unimatrixFarName": "codex-x", "unimatrixBox": "mac"}
    resp = {"ok": True, "msg_id": "m", "written": True, "resolved_to": "codex-x.gipsy",
            "wire_digest": "d", "reached": "codex-x.gipsy"}
    assert _box_pin_send(monkeypatch, "codex-x.machine-a", resp, [gipsy, _MACHINE_A_MIRROR]) == ["codex-x.machine-a"]


def test_box_pin_bare_target_still_takes_the_reached_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = {"ok": True, "msg_id": "m", "written": True, "wire_digest": "d", "reached": "codex-x.machine-a"}
    assert _box_pin_send(monkeypatch, "codex-x", resp, []) == ["codex-x.machine-a"]


@pytest.mark.parametrize("held", [True, False])
def test_send_to_a_far_dormant_mirror_says_held_not_taken(monkeypatch: pytest.MonkeyPatch,
                                                          capsys: pytest.CaptureFixture[str], held) -> None:
    row = {"ok": True, "queued": True, **({"held": True, "hold_expires_at": 1_800_000_000.0} if held else {})}
    monkeypatch.setattr(us, "_mirror_name", lambda n: n)
    monkeypatch.setattr(us, "relay_outcome", lambda n, since, receipt: row)
    rc, _ = _run(monkeypatch, {"ok": True, "msg_id": "m", "written": True}, ["--to", "fe", "hi"])
    out = capsys.readouterr().out
    assert rc == 0
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1_800_000_000.0))
    assert ("held for fe" in out and "not yet read" in out and f"hold expires {stamp}" in out) is held
    assert ("live inbox took it" in out) is not held
    assert "pending" not in out
