"""unimatrix-inbound-gate.py: one probe per far box, confirmed by receipts; stubs only, no live box."""
import importlib.util
import io
import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest

_spec = importlib.util.spec_from_file_location(
    "unimatrix_inbound_gate_t", Path(__file__).resolve().parents[1] / "unimatrix-inbound-gate.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


def gate_main(*args, **kw):
    """gate.main with os.environ restored on exit: main pins COORDINATOR_SETTINGS_HOME for its children."""
    with mock.patch.dict(os.environ):
        return gate.main(*args, **kw)


SID = "11111111-2222-3333-4444-555555555555"
MEMBERS = [{"box": "machine-a", "host": "machine-a.local", "user": "me"},
           {"box": "mini", "host": "mini.local", "user": "me"},
           {"box": "example-fleet", "host": "example-fleet.local", "user": "me"}]
ENTRIES = [{"name": "mirror-x", "sessionId": "m1", "unimatrixRemote": "me@mini"},
           {"name": "group-em-de", "sessionId": SID}]


class World:
    """Stub ssh + receipts: `behaviour[box]` is 'ok', 'late' (receipt on the 3rd read), 'silent' or 'ssh-down'."""

    def __init__(self, behaviour):
        self.behaviour, self.rows, self.reads, self.ssh, self.armed = behaviour, [], {}, [], {}

    def run_ssh(self, member, key, command):
        box = member["box"]
        self.ssh.append((box, key, command))
        mode = self.behaviour[box]
        if mode == "ssh-down":
            return subprocess.CompletedProcess([command], 255, b"", b"Connection refused")
        if mode == "ok":
            self.rows.append({"session": SID, "digest": f"d-{box}", "box": "machine-a"})
        else:
            self.reads[box] = 0
            self.armed = {**self.armed, box: mode}
        return subprocess.CompletedProcess([command], 0, b"sent", b"")

    def fetch(self, sid, since):
        for box, mode in list(self.armed.items()):
            if mode == "late":
                self.reads[box] += 1
                if self.reads[box] >= 3 and not any(r["digest"] == f"d-{box}" for r in self.rows):
                    self.rows.append({"session": SID, "digest": f"d-{box}", "box": "machine-a"})
        return list(self.rows)


def route(m):
    return f"unimatrix-control-{m['box']}", f"key-{m['box']}"


def run_main(world, **kw):
    out = io.StringIO()
    kw.setdefault("required", None)
    rc = gate_main(["--timeout", "5", "--interval", "1"], out=out, run_ssh=world.run_ssh, fetch_receipts=world.fetch,
                   route_for=kw.pop("route_for", route), members=MEMBERS, entries=ENTRIES, local_box=kw.pop("local_box", "machine-a"),
                   sleep=lambda s: None, **kw)
    return rc, out.getvalue()


@pytest.mark.parametrize("local_box", ["machine-a", "Machine-a"])
def test_every_far_box_arrives_exits_zero_and_skips_this_box(local_box):
    w = World({"mini": "ok", "example-fleet": "ok"})
    rc, out = run_main(w, local_box=local_box)
    assert rc == 0
    assert out.splitlines() == ["mini: arrived", "example-fleet: arrived"]
    assert [b for b, _, _ in w.ssh] == ["mini", "example-fleet"]
    assert all(" --to group-em-de.machine-a --engine-notice 'inbound-gate-probe from " in c for _, _, c in w.ssh)
    assert w.ssh[0][1] == "key-mini"


def test_a_receipt_after_the_first_poll_is_queued_then_arrived_and_still_passes():
    rc, out = run_main(World({"mini": "late", "example-fleet": "ok"}))
    assert rc == 0
    assert out.splitlines()[0] == "mini: queued-then-arrived"


def test_a_probe_that_never_lands_exits_nonzero_naming_the_box(capsys):
    rc, out = run_main(World({"mini": "silent", "example-fleet": "silent"}), required={"mini", "example-fleet"})
    assert rc == 1
    assert "mini: missing (hop relay-in" in out
    err = capsys.readouterr().err
    assert "mini" in err and "example-fleet" in err


def test_an_ssh_failure_is_missing_at_the_ssh_hop_and_every_missing_box_is_named(capsys):
    rc, out = run_main(World({"mini": "ssh-down", "example-fleet": "silent"}))
    assert rc == 1
    assert "mini: missing (hop ssh: Connection refused)" in out
    err = capsys.readouterr().err
    assert "mini" in err and "example-fleet" in err


TIMEOUT_ERR = b"ssh: connect to host 192.168.0.116 port 22: Connection timed out"


def _flaky_ssh(failures, stderr=TIMEOUT_ERR):
    calls = []

    def run_ssh(member, key, command):
        calls.append(command)
        if len(calls) <= failures:
            return subprocess.CompletedProcess([command], 255, b"", stderr)
        return subprocess.CompletedProcess([command], 0, b"sent", b"")
    return run_ssh, calls


def test_one_ssh_connect_timeout_is_retried_once_and_noted_on_the_box_line():
    run_ssh, calls = _flaky_ssh(1)
    out = io.StringIO()
    missing = gate.run_gate([{"box": "mini"}], ("n", SID), run_ssh=run_ssh, route_for=route, out=out,
                            fetch_receipts=lambda s, t: [{"digest": "d"}] if len(calls) > 1 else [])
    assert missing == [] and len(calls) == 2
    assert out.getvalue().strip() == f"mini: arrived ({gate.RETRY_NOTE})"


def test_a_box_that_times_out_twice_still_fails_after_exactly_one_retry():
    run_ssh, calls = _flaky_ssh(5)
    out = io.StringIO()
    missing = gate.run_gate([{"box": "mini"}], ("n", SID), run_ssh=run_ssh, route_for=route, out=out,
                            fetch_receipts=lambda s, t: [])
    assert missing == ["mini"] and len(calls) == 2
    assert "mini: missing (hop ssh: " in out.getvalue() and gate.RETRY_NOTE in out.getvalue()


@pytest.mark.parametrize("stderr", [b"Connection refused", b"TimeoutExpired: timed out after 60 seconds",
                                    b"Permission denied (publickey)"])
def test_only_an_ssh_connect_timeout_is_retried(stderr):
    run_ssh, calls = _flaky_ssh(5, stderr)
    _, status, hop, detail = gate.probe_box({"box": "mini"}, ("n", SID), run_ssh=run_ssh,
                                            fetch_receipts=lambda s, t: [], key="k")
    assert (status, hop, len(calls)) == (gate.MISSING, "ssh", 1)
    assert gate.RETRY_NOTE not in detail


@pytest.mark.parametrize("member_box,label", [("Machine-b", "machine-b"), ("Mac-mini", "mac-mini")])
def test_deployed_relay_shaped_rows_arrive_for_a_mixed_case_member(member_box, label):
    deployed = {"session": SID, "digest": "probe-d", "at": 100.0, "box": "machine-a", "ref": "n.machine-a",
                "name": "n", "pid": 7, "ts": "t", "label": label}
    stale = {"session": SID, "digest": "old-d", "at": 50.0, "box": "machine-a"}
    rows = [stale]

    def run_ssh(member, key, command):
        rows.append(deployed)
        return subprocess.CompletedProcess([command], 0, b"sent", b"")

    box, status, hop, _ = gate.probe_box({"box": member_box}, ("n", SID), run_ssh=run_ssh,
                                         fetch_receipts=lambda s, t: list(rows), key="k", timeout=2, interval=1,
                                         sleep=lambda s: None)
    assert (box, status) == (member_box, gate.ARRIVED)


def test_a_digest_already_in_the_baseline_is_not_the_probe():
    rows = [{"session": SID, "digest": "earlier"}]
    _, status, hop, _ = gate.probe_box({"box": "Machine-b"}, ("n", SID),
                                       run_ssh=lambda m, k, c: subprocess.CompletedProcess([c], 0, b"", b""),
                                       fetch_receipts=lambda s, t: list(rows), key="k", timeout=2, interval=1,
                                       sleep=lambda s: None)
    assert (status, hop) == (gate.MISSING, "relay-in")


def test_a_refused_qualified_name_falls_back_to_the_bare_name_in_one_ssh_call(tmp_path):
    import shutil
    bash = shutil.which("bash")
    if not bash or "system32" in bash.lower():
        pytest.skip("no bash on PATH")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "unimatrix-send").write_text('case "$2" in *.*) echo refused >&2; exit 1;; esac\necho SENT "$2"\n')
    (tmp_path / "bin" / "unimatrix-send").chmod(0o755)  # POSIX execs it directly: rc 126 without +x
    seen = []

    def run_ssh(member, key, command):
        seen.append(command)
        return subprocess.run([bash, "-c", command], capture_output=True,
                              env={**os.environ, "COORDINATOR_SETTINGS_HOME": tmp_path.as_posix()})

    gate.probe_box({"box": "mini"}, ("n", SID), run_ssh=run_ssh, fetch_receipts=lambda s, t: [], key="k",
                   timeout=1, interval=1, sleep=lambda s: None, local_box="machine-a")
    assert len(seen) == 1 and " --to n.machine-a " in seen[0] and " || s --to n " in seen[0]
    res = run_ssh({}, "k", seen[0])
    assert res.returncode == 0 and res.stdout.decode().strip() == "SENT n"


def test_the_default_target_prefers_a_session_name_no_other_session_shares():
    dup = [{"name": "dup", "sessionId": "a"}, {"name": "dup", "sessionId": "b", "unimatrixMirror": True},
           {"name": "solo", "sessionId": "c"}]
    assert gate.local_target(dup) == ("solo", "c")
    assert gate.local_target(dup[:2]) == ("dup", "a")


def test_the_default_target_is_the_publishing_session_then_the_group_em(monkeypatch):
    rows = [{"name": "example-game-repo-em", "sessionId": "h"}, {"name": "group-em-3d", "sessionId": "g"},
            {"name": "agent-klabauter-em", "sessionId": "me"}]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "me")
    assert gate.local_target(rows) == ("agent-klabauter-em", "me")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert gate.local_target(rows) == ("group-em-3d", "g")


def test_the_default_target_prefers_a_claude_session_over_an_external_vendor_leg():
    rows = [{"name": "agy-x-on-machine-a", "sessionId": "a", "vendor": "agy", "leg_mode": "pending"},
            {"name": "grok-y", "sessionId": "b", "vendor": "grok"},
            {"name": "em-z", "sessionId": "c"}]
    assert gate.local_target(rows) == ("em-z", "c")
    assert gate.local_target(rows[:2]) == ("grok-y", "b")


def test_a_retitled_claude_sink_is_addressed_by_its_minted_roster_name_never_its_title(monkeypatch):
    rows = [{"name": "Dlv-recovery codex parity session", "nameSource": "auto", "vendor": "claude",
             "sessionId": "b86aa73c-f65e-4c9b-b2b6-56e8231430ae", "cwd": "/Users/x/X/coordinator-content-repo"}]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "b86aa73c-f65e-4c9b-b2b6-56e8231430ae")
    name, sid = gate.local_target(rows)
    assert sid == "b86aa73c-f65e-4c9b-b2b6-56e8231430ae"
    assert name != "Dlv-recovery codex parity session" and " " not in name


def _clear_own_session_env(monkeypatch):
    for var in ("CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID",
                "COORDINATOR_SESSION_ID", "CODEX_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)


def test_local_target_excludes_transport_bridge_entries(monkeypatch):
    _clear_own_session_env(monkeypatch)
    transport_flag = {"name": "group-em-bridge", "sessionId": "t1", "unimatrixTransport": True}
    transport_vendor = {"name": "group-em-relay", "sessionId": "t2", "vendor": "transport"}
    live = {"name": "agy-agent-klabauter", "sessionId": "s1", "vendor": "agy", "unimatrixTransport": False}
    assert gate.local_target([transport_flag, transport_vendor]) is None
    assert gate.local_target([transport_flag, transport_vendor], name="group-em-bridge") is None
    assert gate.local_target([transport_flag, transport_vendor], name="group-em-relay") is None
    assert gate.local_target([transport_flag, transport_vendor, live]) == ("agy-agent-klabauter", "s1")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "t1")
    assert gate.local_target([transport_flag, transport_vendor, live]) == ("agy-agent-klabauter", "s1")


@pytest.mark.parametrize("env_var,vendor", [
    ("ANTIGRAVITY_CONVERSATION_ID", "agy"),
    ("COORDINATOR_SESSION_ID", "grok"),
    ("CODEX_SESSION_ID", "codex"),
])
@pytest.mark.parametrize("match_field", ["sessionId", "target"])
def test_local_target_recognizes_non_claude_publishing_session_env_vars(monkeypatch, env_var, vendor, match_field):
    _clear_own_session_env(monkeypatch)
    own_val = f"own-{vendor}-{match_field}"
    own_row = {"name": f"{vendor}-em", "sessionId": own_val if match_field == "sessionId" else "sid-own", "vendor": vendor}
    if match_field == "target":
        own_row["target"] = own_val
    rows = [
        {"name": "group-em-bridge", "sessionId": "t1", "unimatrixTransport": True},
        {"name": "group-em-3d", "sessionId": "g"},
        {"name": "claude-peer", "sessionId": "c1", "vendor": "claude"},
        {"name": "other-peer", "sessionId": "o1", "vendor": vendor, "target": ""},
        own_row,
    ]
    monkeypatch.setenv(env_var, own_val)
    assert gate.local_target(rows) == (own_row["name"], own_row["sessionId"])
    # No local Claude session running: still selects the publishing non-Claude EM over peers and skips transport.
    no_claude = [rows[0], rows[3], own_row]
    assert gate.local_target(no_claude) == (own_row["name"], own_row["sessionId"])
    # Empty env var does not match empty target; clearing falls back to group-em.
    monkeypatch.setenv(env_var, "")
    assert gate.local_target(rows) == ("group-em-3d", "g")


def test_the_far_snippet_runs_a_native_launcher_directly(tmp_path):
    import shutil
    bash = shutil.which("bash")
    if not bash or "system32" in bash.lower():
        pytest.skip("no bash on PATH")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "unimatrix-send").write_text("echo NATIVE \"$@\"\n")
    (tmp_path / "bin" / "unimatrix-send").chmod(0o755)  # POSIX execs it directly: rc 126 without +x
    res = subprocess.run([bash, "-c", f"{gate.far_send_command()} --to n.machine-a x"], capture_output=True, text=True,
                         env={**os.environ, "COORDINATOR_SETTINGS_HOME": tmp_path.as_posix()})
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "NATIVE --to n.machine-a x"


def test_a_receipt_predating_the_probe_does_not_count():
    w = World({"mini": "silent", "example-fleet": "ok"})
    w.rows.append({"session": SID, "digest": "stranger", "box": "machine-a"})
    box, status, hop, _ = gate.probe_box({"box": "mini"}, ("group-em-de", SID), run_ssh=w.run_ssh,
                                         fetch_receipts=w.fetch, key="k", timeout=2, interval=1, sleep=lambda s: None)
    assert status == gate.MISSING and hop == "relay-in"


def test_a_failed_send_with_no_receipt_is_missing_at_the_send_hop():
    def run_ssh(member, key, command):
        return subprocess.CompletedProcess([command], 1, b"", b"undelivered: group-em-de: router not reachable")

    _, status, hop, detail = gate.probe_box({"box": "mini"}, ("group-em-de", SID), run_ssh=run_ssh,
                                            fetch_receipts=lambda s, t: [], key="k", timeout=2, interval=1,
                                            sleep=lambda s: None)
    assert (status, hop) == (gate.MISSING, "send") and "router not reachable" in detail


def test_every_posix_probe_address_sends_as_an_engine_notice():
    seen = []

    def run_ssh(member, key, command):
        seen.append(command)
        return subprocess.CompletedProcess([command], 0, b"", b"")

    gate.probe_box({"box": "mini"}, ("n", SID), run_ssh=run_ssh, fetch_receipts=lambda s, t: [], key="k", timeout=1,
                   interval=1, sleep=lambda s: None, local_box="machine-a", send_command="my-send")
    assert seen[0].count("my-send --to ") == 4 and seen[0].count(" --engine-notice ") == 4


def test_the_windows_probe_carries_the_engine_notice_flag_for_every_recipient(monkeypatch):
    import base64
    mux = gate._sibling("lib/unimatrix_box_mux.py", "unimatrix_inbound_gate_mux")
    monkeypatch.setattr(mux, "far_platform", lambda box: "win32")
    seen = []

    def run_ssh(member, key, command):
        seen.append(command)
        return subprocess.CompletedProcess([command], 0, b"", b"")

    gate.probe_box({"box": "machine-a"}, ("n", SID), run_ssh=run_ssh, fetch_receipts=lambda s, t: [], key="k",
                   timeout=1, interval=1, sleep=lambda s: None, local_box="machine-b")
    script = base64.b64decode(seen[0].rsplit(" ", 1)[1]).decode("utf-16le")
    assert "--to $recipient --engine-notice '" in script


@pytest.mark.parametrize("stderr", [
    b"unimatrix-send: error: unrecognized arguments: --engine-notice",
    b"undelivered: agent-klabauter-engine is not a registered session, so a reply to it could not be delivered; not sent",
])
def test_a_far_install_that_predates_engine_notice_is_named_version_skew_at_the_send_hop(stderr):
    def run_ssh(member, key, command):
        return subprocess.CompletedProcess([command], 2, b"", stderr)

    _, status, hop, detail = gate.probe_box({"box": "mini"}, ("n", SID), run_ssh=run_ssh,
                                            fetch_receipts=lambda s, t: [], key="k", timeout=1, interval=1,
                                            sleep=lambda s: None)
    assert (status, hop) == (gate.MISSING, "send") and "version skew" in detail


def test_an_ordinary_send_failure_is_not_called_version_skew():
    def run_ssh(member, key, command):
        return subprocess.CompletedProcess([command], 1, b"", b"undelivered: n: no session is registered")

    _, _, _, detail = gate.probe_box({"box": "mini"}, ("n", SID), run_ssh=run_ssh,
                                     fetch_receipts=lambda s, t: [], key="k", timeout=1, interval=1,
                                     sleep=lambda s: None)
    assert "version skew" not in detail and "no session is registered" in detail


def test_the_poll_budget_is_receipts_reads_not_a_clock():
    reads = []
    gate.probe_box({"box": "mini"}, ("n", SID), run_ssh=lambda m, k, c: subprocess.CompletedProcess([c], 0, b"", b""),
                   fetch_receipts=lambda s, t: reads.append(1) or [], key="k", timeout=4, interval=1,
                   sleep=lambda s: None)
    assert len(reads) == 1 + 4


def test_no_local_target_session_is_a_usage_failure_not_a_pass(capsys):
    out = io.StringIO()
    rc = gate_main([], out=out, run_ssh=None, fetch_receipts=lambda s, t: [], route_for=route,
                   members=MEMBERS, entries=[ENTRIES[0]], local_box="machine-a", required=None)
    assert rc == 2
    assert "no live local session" in capsys.readouterr().err


def test_target_default_skips_mirrors_and_an_explicit_pair_wins():
    assert gate.local_target(ENTRIES) == ("group-em-de", SID)
    assert gate.local_target(ENTRIES, "other", "sid-9") == ("other", "sid-9")
    assert gate.local_target([ENTRIES[0]]) is None


TITLE = "Muse EM handoff and Unimatrix naming"
TITLED_SID = "abcd1234-2222-3333-4444-555555555555"
TITLED = {"name": TITLE, "sessionId": TITLED_SID, "nameSource": "auto", "cwd": "/work/agent-klabauter"}


def test_the_default_target_is_the_roster_name_not_the_display_title(monkeypatch):
    relay = gate._relay()
    monkeypatch.setattr(relay, "_minted_memo", lambda: {})
    assert gate.local_target([TITLED]) == ("agent-klabauter-abcd", TITLED_SID)
    monkeypatch.setattr(relay, "_minted_memo", lambda: {TITLED_SID: "agent-klabauter-em-9f"})
    assert gate.local_target([TITLED]) == ("agent-klabauter-em-9f", TITLED_SID)
    assert gate.local_target([TITLED], TITLE, "sid-x") == (TITLE, "sid-x")


def test_the_uniqueness_preference_counts_roster_names_not_titles(monkeypatch):
    for var in gate._OWN_SESSION_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    twin = {**TITLED, "name": "Another title", "sessionId": "ef561234-2222-3333-4444-555555555555"}
    loner = {**TITLED, "name": "Third title", "sessionId": "99991234-2222-3333-4444-555555555555"}
    # TITLED and twin have distinct titles but share one roster name; only loner's roster name is unique.
    memo = {TITLED_SID: "shared-name", twin["sessionId"]: "shared-name", loner["sessionId"]: "loner-name"}
    monkeypatch.setattr(gate._relay(), "_minted_memo", lambda: memo)
    assert gate.local_target([TITLED, twin, loner]) == ("loner-name", loner["sessionId"])


def test_a_far_resolver_knowing_only_the_roster_name_receives_the_default_probe(monkeypatch):
    monkeypatch.setattr(gate._relay(), "_minted_memo", lambda: {})
    sent, rows = [], []

    def run_ssh(member, key, command):
        assert TITLE not in command
        known = {"agent-klabauter-abcd"}
        ok = any(f"--to {a} " in command + " " for a in known)
        if ok:
            rows.append({"digest": "d-new"})
        sent.append(command)
        return subprocess.CompletedProcess([command], 0 if ok else 1, b"", b"" if ok else b"no session is registered")

    out = io.StringIO()
    rc = gate_main([], out=out, run_ssh=run_ssh, fetch_receipts=lambda s, t: list(rows), route_for=route,
                   members=[MEMBERS[0], MEMBERS[1]], entries=[TITLED], local_box="machine-a", required=None)
    assert rc == 0 and "mini: arrived" in out.getvalue()
    assert len(sent) == 1 and sent[0].index("--to agent-klabauter-abcd.machine-a") < sent[0].index(TITLED_SID)
    assert "--to agent-klabauter-abcd " in sent[0] and "--to agent-klabauter-abcd-machine-a " in sent[0]


def test_unusable_membership_exits_two(monkeypatch, capsys):
    mem = gate._sibling("unimatrix-membership.py", "unimatrix_inbound_gate_membership")

    def boom(home):
        raise mem.MembershipError("snapshot present but no signer pin")

    monkeypatch.setattr(mem, "verified_members", boom)
    assert gate_main([], out=io.StringIO(), entries=ENTRIES, local_box="machine-a", required=None) == 2
    assert "membership unusable" in capsys.readouterr().err


def test_the_ssh_argv_dials_the_control_alias_with_the_pinned_key_and_no_agent(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    gate._ssh_runner()({"box": "mini", "alias": "unimatrix-control-mini"}, "/k/id", "unimatrix-send --to a b")
    argv = seen["argv"]
    assert argv[0] == "ssh" and argv[-2:] == ["unimatrix-control-mini", "unimatrix-send --to a b"]
    assert argv[argv.index("-i") + 1] == "/k/id"
    assert "IdentitiesOnly=yes" in argv and "IdentityAgent=none" in argv and "BatchMode=yes" in argv
    assert not any(a.startswith("HostKeyAlias") for a in argv)


def test_route_comes_from_the_control_alias_and_key_never_unimatrix_zero(tmp_path):
    (tmp_path / "unimatrix_control_macmini").write_text("k")
    (tmp_path / "unimatrix_control_gipsy").write_text("k")
    assert gate.control_route("Mac-mini", tmp_path) == ("unimatrix-control-macmini", str(tmp_path / "unimatrix_control_macmini"))
    assert gate.control_route("gipsy", tmp_path) == ("unimatrix-control-gipsy", str(tmp_path / "unimatrix_control_gipsy"))
    assert "zero" not in "".join(gate.control_route("gipsy", tmp_path))


def test_the_alias_takes_the_key_files_own_spelling_on_a_case_insensitive_filesystem(tmp_path):
    (tmp_path / "unimatrix_control_machine-b").write_text("k")
    assert gate.control_route("Machine-b", tmp_path) == (
        "unimatrix-control-machine-b", str(tmp_path / "unimatrix_control_machine-b"))


def test_a_box_with_no_control_key_is_missing_at_the_route_hop_never_a_fake_arrive(tmp_path):
    reason = gate.control_route("Machine-b", tmp_path)
    assert isinstance(reason, str) and "no control key" in reason and "--control-key Machine-b" in reason
    w = World({"mini": "ok", "example-fleet": "ok"})
    rc, out = run_main(w, required={"mini", "example-fleet"},
                       route_for=lambda m: reason if m["box"] == "example-fleet" else route(m))
    assert rc == 0 and "example-fleet: missing (hop route: no control key" in out and "mini: arrived" in out
    assert [b for b, _, _ in w.ssh] == ["mini"]


def test_the_probe_command_runs_unimatrix_send_by_path_over_the_control_route():
    w = World({"mini": "ok", "example-fleet": "ok"})
    run_main(w)
    cmd = w.ssh[0][2]
    assert w.ssh[0][1] == "key-mini"
    assert 'exec "$PY" "$F" "$@"' in cmd and "/bin/unimatrix-send" in cmd and "; s --to group-em-de.machine-a " in cmd
    assert not cmd.startswith("unimatrix-send")
    assert cmd.index("/opt/homebrew/bin/python3") < cmd.index("/usr/bin/python3")


def test_an_explicit_send_command_override_is_used_verbatim_and_unqualified_without_a_local_box():
    seen = []

    def run_ssh(member, key, command):
        seen.append(command)
        return subprocess.CompletedProcess([command], 0, b"", b"")

    gate.probe_box({"box": "mini"}, ("n", SID), run_ssh=run_ssh, fetch_receipts=lambda s, t: [], key="k",
                   send_command="my-send", timeout=1, interval=1, sleep=lambda s: None)
    assert seen[0].startswith("my-send --to n ")


def _bash_with_python():
    import shutil
    bash = shutil.which("bash")
    if not bash or "system32" in bash.lower():
        return None
    probe = subprocess.run([bash, "-c", 'command -v python3 >/dev/null 2>&1 && python3 -c "import sys; sys.exit(sys.version_info < (3, 11))"'],
                           capture_output=True)
    return bash if probe.returncode == 0 else None


def test_the_far_snippet_resolves_an_interpreter_and_runs_the_script_by_path(tmp_path):
    bash = _bash_with_python()
    if not bash:
        pytest.skip("no bash with python >= 3.11 on PATH")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "unimatrix-send").write_text("#!/usr/bin/env python3\nimport sys\nprint('ARGS', *sys.argv[1:])\n")
    cmd = f"{gate.far_send_command()} --to n.machine-a 'a b'"
    res = subprocess.run([bash, "-c", cmd], capture_output=True, text=True,
                         env={**os.environ, "COORDINATOR_SETTINGS_HOME": tmp_path.as_posix()})
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "ARGS --to n.machine-a a b"


def test_the_far_snippet_with_no_python_311_is_a_typed_refusal_not_an_old_python_run(tmp_path):
    import shutil
    bash = shutil.which("bash")
    if not bash or "system32" in bash.lower():
        pytest.skip("no bash on PATH")
    if any(os.path.exists(p) for p in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3")):
        pytest.skip("an absolute interpreter candidate exists on this box")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "unimatrix-send").write_text("#!/usr/bin/env python3\nprint('RAN')\n")
    (tmp_path / "py").mkdir()
    fake = tmp_path / "py" / "python3"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": tmp_path.as_posix(), "HOME": tmp_path.as_posix(),
           "PATH": tmp_path.joinpath("py").as_posix() + os.pathsep + os.environ.get("PATH", "")}
    res = subprocess.run([bash, "-c", f"{gate.far_send_command()} --to n.machine-a x"], capture_output=True, text=True,
                         env=env)
    assert res.returncode == 127 and "no python3>=3.11" in res.stderr and "RAN" not in res.stdout

    def run_ssh(member, key, command):
        return subprocess.CompletedProcess([command], 127, b"", b"no python3>=3.11 on this box")

    _, status, hop, detail = gate.probe_box({"box": "mini"}, ("n", SID), run_ssh=run_ssh,
                                            fetch_receipts=lambda s, t: [], key="k", timeout=1, interval=1,
                                            sleep=lambda s: None, local_box="machine-a")
    assert (status, hop) == (gate.MISSING, "send") and "no python3>=3.11" in detail


def test_the_target_suffix_is_the_lowercased_local_box_id():
    seen = []

    def run_ssh(member, key, command):
        seen.append(command)
        return subprocess.CompletedProcess([command], 0, b"", b"")

    gate.probe_box({"box": "mini"}, ("n", SID), run_ssh=run_ssh, fetch_receipts=lambda s, t: [], key="k",
                   timeout=1, interval=1, sleep=lambda s: None, local_box="Machine-a")
    assert "; s --to n.machine-a " in seen[0] and "n.Machine-a" not in seen[0]


def test_only_required_boxes_count_and_one_delivering_required_box_passes(capsys):
    rc, out = run_main(World({"mini": "ok", "example-fleet": "silent"}), required={"mini"})
    assert rc == 0
    assert "example-fleet: missing (hop relay-in: no receipt for " in out and out.splitlines()[-1].endswith("[not required]")
    rc, out = run_main(World({"mini": "ok", "example-fleet": "silent"}), required={"mini", "example-fleet"})
    err = capsys.readouterr().err
    assert rc == 0 and "example-fleet: missing (hop relay-in" in out and "missing required: example-fleet" in err
    rc, _ = run_main(World({"mini": "silent", "example-fleet": "silent"}), required={"mini", "example-fleet"})
    assert rc == 1 and "FAILED" in capsys.readouterr().err


def test_a_required_box_absent_from_the_roster_is_printed_but_a_delivering_box_still_passes(capsys):
    rc, out = run_main(World({"mini": "ok", "example-fleet": "ok"}), required={"mini", "ghost"})
    assert rc == 0 and "ghost: missing (hop roster" in out
    assert "ghost" in capsys.readouterr().err
    rc, out = run_main(World({"mini": "ok", "example-fleet": "ok"}), required={"ghost"})
    assert rc == 1 and "ghost: missing (hop roster" in out
    assert "FAILED" in capsys.readouterr().err


def test_with_four_required_boxes_only_one_delivering_passes_and_names_the_rest(capsys):
    members = [{"box": b, "host": f"{b}.local", "user": "me"} for b in ("Mac-mini", "machine-a", "Machine-c", "gipsy-windows", "machine-b")]
    keyless = {"machine-c", "gipsy-windows"}
    world = World({"Mac-mini": "silent", "machine-a": "ok", "Machine-c": "ok", "gipsy-windows": "ok"})
    out = io.StringIO()
    rc = gate_main(["--timeout", "2", "--interval", "1"], out=out, run_ssh=world.run_ssh, fetch_receipts=world.fetch,
                   route_for=lambda m: "no control key" if m["box"].lower() in keyless else route(m), members=members,
                   entries=ENTRIES, local_box="machine-b", sleep=lambda s: None,
                   required={"mac-mini", "machine-a", "machine-c", "gipsy-windows"})
    err = capsys.readouterr().err
    assert rc == 0
    assert "machine-a: arrived" in out.getvalue() and "Machine-c: missing (hop route" in out.getvalue()
    assert all(b in err for b in ("Mac-mini", "Machine-c", "gipsy-windows"))
    world = World({"Mac-mini": "silent", "machine-a": "silent", "Machine-c": "ok", "gipsy-windows": "ok"})
    rc = gate_main(["--timeout", "2", "--interval", "1"], out=io.StringIO(), run_ssh=world.run_ssh,
                   fetch_receipts=world.fetch,
                   route_for=lambda m: "no control key" if m["box"].lower() in keyless else route(m), members=members,
                   entries=ENTRIES, local_box="machine-b", sleep=lambda s: None,
                   required={"mac-mini", "machine-a", "machine-c", "gipsy-windows"})
    assert rc == 1


class FarResolver:
    """Runs the probe command under bash against a far `unimatrix-send` that knows only `known` names."""

    def __init__(self, tmp_path, known):
        import shutil
        self.bash = shutil.which("bash")
        if not self.bash or "system32" in self.bash.lower():
            pytest.skip("no bash on PATH")
        (tmp_path / "bin").mkdir()
        send = tmp_path / "bin" / "unimatrix-send"
        accepted = "|".join(f"'{k}'" for k in known)
        send.write_text(f'case "$2" in {accepted}) echo SENT "$2";; '
                        f'*) echo "no session is registered under the name $2" >&2; exit 1;; esac\n')
        send.chmod(0o755)
        self.home, self.commands, self.rows = tmp_path, [], []

    def run_ssh(self, member, key, command):
        self.commands.append(command)
        res = subprocess.run([self.bash, "-c", command], capture_output=True,
                             env={**os.environ, "COORDINATOR_SETTINGS_HOME": self.home.as_posix()})
        if res.returncode == 0:
            self.rows.append({"digest": "probe"})
        return res


@pytest.mark.parametrize("known", [[SID], ["Muse EM handoff.machine-a"], ["Muse EM handoff"]], ids=["session-id", "legacy-qualified", "legacy-bare"])
def test_a_far_resolver_that_knows_one_spelling_receives_the_probe_in_one_ssh_call(tmp_path, known):
    far = FarResolver(tmp_path, known)
    _, status, hop, _ = gate.probe_box({"box": "mini"}, ("Muse EM handoff", SID), run_ssh=far.run_ssh,
                                       fetch_receipts=lambda s, t: list(far.rows), key="k", timeout=1, interval=1,
                                       sleep=lambda s: None, local_box="machine-a")
    assert (status, hop) == (gate.ARRIVED, "relay-in")
    assert len(far.commands) == 1


def test_a_far_resolver_that_knows_none_of_the_spellings_is_missing_at_the_send_hop(tmp_path):
    far = FarResolver(tmp_path, ["something-else"])
    _, status, hop, detail = gate.probe_box({"box": "mini"}, ("n", SID), run_ssh=far.run_ssh,
                                            fetch_receipts=lambda s, t: list(far.rows), key="k", timeout=1,
                                            interval=1, sleep=lambda s: None, local_box="machine-a")
    assert (status, hop) == (gate.MISSING, "send") and "no session is registered" in detail


def test_the_probe_chain_orders_qualified_name_bare_name_then_session_id_without_duplicates():
    seen = []

    def run_ssh(member, key, command):
        seen.append(command)
        return subprocess.CompletedProcess([command], 0, b"", b"")

    gate.probe_box({"box": "mini"}, ("n", SID), run_ssh=run_ssh, fetch_receipts=lambda s, t: [], key="k", timeout=1,
                   interval=1, sleep=lambda s: None, local_box="machine-a", send_command="my-send")
    import re
    assert re.findall(r"--to (\S+) ", seen[0]) == ["n.machine-a", "n", "n-machine-a", SID]
    assert seen[0].count("my-send --to ") == 4
    seen.clear()
    gate.probe_box({"box": "mini"}, (SID, SID), run_ssh=run_ssh, fetch_receipts=lambda s, t: [], key="k", timeout=1,
                   interval=1, sleep=lambda s: None, send_command="my-send")
    assert seen[0].count("my-send --to ") == 1


def test_the_windows_probe_tries_the_session_id_after_the_legacy_names(monkeypatch):
    import base64
    mux = gate._sibling("lib/unimatrix_box_mux.py", "unimatrix_inbound_gate_mux")
    monkeypatch.setattr(mux, "far_platform", lambda box: "win32")
    seen = []

    def run_ssh(member, key, command):
        seen.append(command)
        return subprocess.CompletedProcess([command], 0, b"", b"")

    gate.probe_box({"box": "machine-a"}, ("n", SID), run_ssh=run_ssh, fetch_receipts=lambda s, t: [], key="k", timeout=1,
                   interval=1, sleep=lambda s: None, local_box="machine-b")
    script = base64.b64decode(seen[0].rsplit(" ", 1)[1]).decode("utf-16le")
    assert f"@('n.machine-b', 'n', 'n-machine-b', '{SID}')" in script


def _main_with_unset_key(monkeypatch, world):
    mux = gate._sibling("lib/unimatrix_box_mux.py", "unimatrix_inbound_gate_mux")
    monkeypatch.setattr(mux, "machine_local_value", lambda name: "")
    return gate_main(["--timeout", "5", "--interval", "1"], out=io.StringIO(), run_ssh=world.run_ssh,
                     fetch_receipts=world.fetch, route_for=route, members=MEMBERS, entries=ENTRIES,
                     local_box="machine-a", sleep=lambda s: None)


@pytest.mark.parametrize("behaviour, rc", [
    ({"mini": "ok", "example-fleet": "ok"}, 0),
    ({"mini": "ok", "example-fleet": "silent"}, 0),
    ({"mini": "ssh-down", "example-fleet": "late"}, 0),
    ({"mini": "ssh-down", "example-fleet": "silent"}, 1),
])
def test_an_unset_required_key_passes_on_any_one_far_box_and_names_the_key(monkeypatch, capsys, behaviour, rc):
    world = World(behaviour)
    assert _main_with_unset_key(monkeypatch, world) == rc
    err = capsys.readouterr().err
    assert "unimatrix.inbound_gate_boxes" in err
    assert ("mini, example-fleet" in err) is bool(rc)
    assert [b for b, _, _ in world.ssh] == ["mini", "example-fleet"]


def test_the_required_key_parses_commas_and_spaces_case_folded():
    assert gate.required_boxes(lambda n: "Mac-mini, gipsy Machine-b" if n == gate.REQUIRED_KEY else "") == {
        "mac-mini", "gipsy", "machine-b"}
    assert gate.required_boxes(lambda n: "") is None


def test_the_oracle_ignores_any_sender_field_a_row_may_or_may_not_carry():
    def probe(extra):
        rows = []

        def run_ssh(member, key, command):
            rows.append({"session": SID, "digest": "new", **extra})
            return subprocess.CompletedProcess([command], 0, b"", b"")

        return gate.probe_box({"box": "mini"}, ("n", SID), run_ssh=run_ssh, fetch_receipts=lambda s, t: list(rows),
                              key="k", timeout=2, interval=1, sleep=lambda s: None)[1]

    assert probe({}) == gate.ARRIVED
    assert probe({"label": "10.0.0.5"}) == gate.ARRIVED


@pytest.mark.parametrize("first_exit, expected", [(0, 1), (1, 2)])
def test_windows_probe_runs_the_installed_sender_under_powershell(tmp_path, monkeypatch, first_exit, expected):
    import json
    import shutil
    import sys
    host = shutil.which("pwsh")
    if not host:
        pytest.skip("PowerShell is required to execute the Windows SSH command")
    root = tmp_path / "profile with spaces"
    scripts = root / "unimatrix"
    scripts.mkdir(parents=True)
    (scripts / "unimatrix-send.py").write_text(
        "import json, os, sys\n"
        "with open(os.environ['PROBE_ARGS'], 'a') as f: print(json.dumps(sys.argv[1:]), file=f)\n"
        f"sys.exit({first_exit} if sys.argv[2].endswith('.machine-b') else 0)\n")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(root))
    monkeypatch.setenv("PROBE_ARGS", str(tmp_path / "args"))
    mux = gate._sibling("lib/unimatrix_box_mux.py", "unimatrix_inbound_gate_mux")
    monkeypatch.setattr(mux, "far_platform", lambda box: "win32")
    name = "probe 'A B'"
    seen = []
    def run_ssh(member, key, command):
        parts = command.split()
        assert parts[0] == "powershell.exe"
        p = subprocess.run([host, *parts[1:]], capture_output=True)
        seen.append(p)
        return p
    _, status, _, _ = gate.probe_box({"box": "machine-a"}, (name, SID), run_ssh=run_ssh,
        fetch_receipts=lambda *_: [{"digest":"new"}] if seen and seen[-1].returncode == 0 else [],
        key="fixture", interval=1, timeout=1, local_box="machine-b")
    assert status == gate.ARRIVED
    calls = [json.loads(line) for line in (tmp_path/"args").read_text().splitlines()]
    assert len(calls) == expected
    assert [args[1] for args in calls] == [name + ".machine-b", name][:expected]
    assert all(args[0] == "--to" and args[2] == calls[0][2] for args in calls)


PINNED = "192.168.0.9"
MACHINE_A_AND_MINI = [{"box": "machine-a", "host": "machine-a.local", "user": "me"},
                    {"box": "mini", "host": "mini.local", "user": "me"}]
STALE_ERR = b"ssh: connect to host 192.168.0.9 port 22: Connection timed out"
WRONG_KEY_ERR = b"Host key verification failed."


class StaleWorld:
    """The default ssh runner and live_routes against a subprocess.run stub: `ssh -G` gives the pinned HostName,
    a dial without HostName= times out, and HostName=<a> dials by `answers[a]` ('ok' or 'wrong-machine')."""

    def __init__(self, monkeypatch, answers, mdns=(), listed="", lan=None, live_tcp=None, stale_err=STALE_ERR,
                 healthy=False):
        self.healthy = healthy
        self.answers, self.dials, self.fields_calls, self.mdns_calls, self.rows = answers, [], 0, [], []
        self.stale_err = stale_err
        self.tcp_asked = []
        autolink = gate._sibling("unimatrix-autolink.py", "unimatrix_inbound_gate_autolink")
        far = gate._sibling("lib/unimatrix_far_addresses.py", "unimatrix_inbound_gate_far")
        mux = gate._sibling("lib/unimatrix_box_mux.py", "unimatrix_inbound_gate_mux")

        def mdns_a_records(name):
            self.mdns_calls.append(name)
            return list(mdns)

        def tcp_connect(address, port=22, timeout=1.0):
            self.tcp_asked.append(address)
            return address in (live_tcp if live_tcp is not None else answers)

        monkeypatch.setattr(autolink, "mdns_a_records", mdns_a_records)
        monkeypatch.setattr(autolink, "ssh_hostname", lambda roster, alias: lan)
        monkeypatch.setattr(far, "tcp_connect", tcp_connect)
        monkeypatch.setattr(mux, "machine_local_value", lambda name: listed if name == "unimatrix.addresses.mini" else "")
        monkeypatch.setattr(mux, "far_platform", lambda box: "darwin")
        monkeypatch.setattr(gate.subprocess, "run", self.run)

    def run(self, argv, **kw):
        if argv[:2] == ["ssh", "-G"]:
            self.fields_calls += 1
            return subprocess.CompletedProcess(argv, 0, f"hostname {PINNED}\nport 22\n".encode(), b"")
        if argv[0] != "ssh":
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        self.dials.append(argv)
        opts = [argv[i + 1] for i, a in enumerate(argv) if a == "-o"]
        host = next((o.split("=", 1)[1] for o in opts if o.startswith("HostName=")), None)
        if host is None and self.healthy:
            self.rows.append({"digest": "d-healthy"})
            return subprocess.CompletedProcess(argv, 0, b"sent", b"")
        if host is None:
            return subprocess.CompletedProcess(argv, 255, b"", self.stale_err)
        if self.answers.get(host) == "ok":
            self.rows.append({"digest": f"d{len(self.dials)}"})
            return subprocess.CompletedProcess(argv, 0, b"sent", b"")
        return subprocess.CompletedProcess(argv, 255, b"", WRONG_KEY_ERR)

    def main(self, required=None, **kw):
        out = io.StringIO()
        rc = gate_main(["--timeout", "1", "--interval", "1"], out=out, fetch_receipts=lambda sid, since: list(self.rows),
                       route_for=route, members=MACHINE_A_AND_MINI, entries=ENTRIES, local_box="machine-a",
                       sleep=lambda s: None, required=required, **kw)
        return rc, out.getvalue()


def _redial(world):
    return [d for d in world.dials if any(a.startswith("HostName=") for a in d)]


def test_stale_hostname_reaches_the_box_at_its_live_mdns_address(monkeypatch):
    w = StaleWorld(monkeypatch, {"10.0.0.5": "ok"}, mdns=["10.0.0.5"])
    rc, out = w.main()
    assert rc == 0
    assert out.splitlines() == [f"mini: arrived (reached at 10.0.0.5 (pinned HostName {PINNED} stale))"]
    argv = _redial(w)[0]
    assert argv[-2] == "unimatrix-control-mini"
    opts = [argv[i + 1] for i, a in enumerate(argv) if a == "-o"]
    assert {"HostName=10.0.0.5", "StrictHostKeyChecking=yes", f"HostKeyAlias={PINNED}"} <= set(opts)
    assert "mini.local" in w.mdns_calls
    assert len(w.dials) == 2 and w.fields_calls == 1


def test_stale_hostname_reaches_the_box_at_a_listed_address(monkeypatch):
    w = StaleWorld(monkeypatch, {"10.0.0.7": "ok"}, mdns=[], listed="10.0.0.6, 10.0.0.7, fe80::1")
    rc, out = w.main()
    assert rc == 0 and "reached at 10.0.0.7" in out
    assert w.tcp_asked == ["10.0.0.6", "10.0.0.7"]


def test_stale_hostname_reaches_the_box_by_its_dot_local_name(monkeypatch):
    w = StaleWorld(monkeypatch, {"mini.local": "ok"}, mdns=[])
    rc, out = w.main()
    assert rc == 0 and "reached at mini.local" in out


def test_stale_hostname_reaches_the_box_at_its_lan_alias_hostname(monkeypatch):
    w = StaleWorld(monkeypatch, {"10.0.0.9": "ok"}, mdns=[], lan="10.0.0.9")
    rc, out = w.main()
    assert rc == 0 and "reached at 10.0.0.9" in out


def test_stale_hostname_address_held_by_another_machine_is_skipped_for_the_live_one(monkeypatch):
    w = StaleWorld(monkeypatch, {"10.0.0.5": "wrong-machine", "10.0.0.8": "ok"}, mdns=["10.0.0.5", "10.0.0.8"])
    rc, out = w.main()
    assert rc == 0 and "reached at 10.0.0.8" in out
    assert [a for d in _redial(w) for a in d if a.startswith("HostName=")] == ["HostName=10.0.0.5", "HostName=10.0.0.8"]


def test_stale_hostname_never_accepts_an_address_whose_host_key_does_not_verify(monkeypatch, capsys):
    w = StaleWorld(monkeypatch, {"10.0.0.5": "wrong-machine"}, mdns=["10.0.0.5"], live_tcp={"10.0.0.5"})
    rc, out = w.main(required={"mini"})
    assert rc == 1
    assert "mini: missing (hop ssh: " in out and "live addresses tried: 10.0.0.5" in out
    assert w.rows == []
    assert all("StrictHostKeyChecking=yes" in d for d in _redial(w))
    assert not any("StrictHostKeyChecking=no" in d or "StrictHostKeyChecking=accept-new" in d for d in w.dials)


def test_stale_hostname_a_box_answering_at_its_alias_costs_no_lookup(monkeypatch):
    w = StaleWorld(monkeypatch, {}, mdns=["10.0.0.5"], healthy=True)
    rc, out = w.main()
    assert rc == 0 and out.splitlines() == ["mini: arrived"]
    assert len(w.dials) == 1 and w.fields_calls == 0 and w.mdns_calls == [] and w.tcp_asked == []


def test_stale_hostname_with_no_live_address_is_missing_at_ssh_and_still_retries_once(monkeypatch):
    w = StaleWorld(monkeypatch, {}, mdns=["10.0.0.5"], live_tcp=set())
    rc, out = w.main(required={"mini"})
    assert rc == 1
    assert "mini: missing (hop ssh: " in out and gate.RETRY_NOTE in out
    assert len(w.dials) == 2 and not _redial(w)


def test_stale_hostname_not_required_box_with_no_live_address_still_exits_zero_when_another_passes(monkeypatch):
    w = StaleWorld(monkeypatch, {}, mdns=[], live_tcp=set())
    rc, out = w.main(required=set())
    assert rc == 0 and "mini: missing (hop ssh: " in out


def test_stale_hostname_redials_are_capped(monkeypatch):
    addrs = [f"10.0.1.{n}" for n in range(1, 8)]
    w = StaleWorld(monkeypatch, {a: "wrong-machine" for a in addrs}, mdns=addrs)
    rc, _ = w.main(required={"mini"})
    assert rc == 1 and len(_redial(w)) == gate.ROUTES_TRIED


def test_stale_hostname_a_failing_source_drops_only_itself(monkeypatch):
    w = StaleWorld(monkeypatch, {"10.0.0.7": "ok"}, listed="10.0.0.7")
    autolink = gate._sibling("unimatrix-autolink.py", "unimatrix_inbound_gate_autolink")
    monkeypatch.setattr(autolink, "mdns_a_records", lambda name: (_ for _ in ()).throw(UnicodeError("bad")))
    rc, out = w.main()
    assert rc == 0 and "reached at 10.0.0.7" in out


@pytest.mark.parametrize("stderr", [b"Permission denied (publickey).", b"Connection reset by 192.168.0.9 port 22",
                                    b"client_loop: send disconnect: Broken pipe", b"Connection refused",
                                    b"TimeoutExpired: timed out after 60 seconds"])
def test_stale_hostname_a_fault_after_connect_causes_no_fallback(monkeypatch, stderr):
    w = StaleWorld(monkeypatch, {"10.0.0.5": "ok"}, mdns=["10.0.0.5"], stale_err=stderr)
    rc, out = w.main(required={"mini"})
    assert rc == 1 and w.fields_calls == 0 and w.mdns_calls == [] and not _redial(w)


@pytest.mark.parametrize("stderr, matches", [
    (b"ssh: connect to host 1.2.3.4 port 22: Connection timed out", True),
    (b"ssh: Could not resolve hostname mini.local: nodename nor servname provided", True),
    (b"Connection timed out during banner exchange", True),
    (b"Host key verification failed.", True),
    (b"Warning: x\nHost key verification failed.", True),
    (b"Permission denied (publickey).", False),
    (b"Connection reset by 1.2.3.4 port 22", False),
    (b"remote said: ssh: connect to host x", False)])
def test_not_connected_matches_only_ssh_pre_command_lines(stderr, matches):
    assert bool(gate._NOT_CONNECTED.search(stderr.decode())) is matches


def test_the_ssh_argv_carries_the_redial_options_before_the_alias(monkeypatch):
    seen = {}
    monkeypatch.setattr(gate.subprocess, "run", lambda argv, **kw: seen.update(argv=argv) or subprocess.CompletedProcess(argv, 0, b"", b""))
    gate._ssh_runner()({"box": "mini", "alias": "unimatrix-control-mini", "ssh_options": ["HostName=10.0.0.5", "HostKeyAlias=h"]},
                       "/k/id", "cmd")
    argv = seen["argv"]
    assert argv[-2:] == ["unimatrix-control-mini", "cmd"]
    assert argv[argv.index("HostName=10.0.0.5") - 1] == "-o" and argv.index("HostName=10.0.0.5") < len(argv) - 2


def test_live_routes_yields_nothing_when_ssh_g_fails(monkeypatch):
    roster = gate._sibling("unimatrix-roster.py", "unimatrix_inbound_gate_roster")
    monkeypatch.setattr(roster, "ssh_fields", lambda alias: (_ for _ in ()).throw(OSError("no ssh")))
    assert list(gate.live_routes({"box": "mini", "alias": "a"})) == []


def test_live_routes_identity_is_the_configured_host_key_alias_else_the_bracketed_port_form(monkeypatch):
    w = StaleWorld(monkeypatch, {"10.0.0.5": "ok"}, mdns=["10.0.0.5"])
    roster = gate._sibling("unimatrix-roster.py", "unimatrix_inbound_gate_roster")
    monkeypatch.setattr(roster, "ssh_fields", lambda alias: {"hostname": "Mini.Example", "port": "2222"})
    (_, opts), = list(gate.live_routes({"box": "mini", "alias": "a", "host": ""}))[:1]
    assert "HostKeyAlias=[mini.example]:2222" in opts
    monkeypatch.setattr(roster, "ssh_fields", lambda alias: {"hostname": "x", "port": "22", "hostkeyalias": "mini-key"})
    (_, opts), = list(gate.live_routes({"box": "mini", "alias": "a", "host": ""}))[:1]
    assert "HostKeyAlias=mini-key" in opts


CLIXML = (b'#< CLIXML\r\n<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">'
          b'<Obj S="progress" RefId="0"><TN RefId="0"><T>System.Management.Automation.PSCustomObject</T></TN><MS>'
          b'<I64 N="SourceId">1</I64><PR N="Record"><AV>Preparing modules for first use.</AV></PR></MS></Obj>'
          b'<S S="Error">unimatrix router not reachable: no router is listening_x000D__x000A_</S></Objs>')


def test_a_clixml_wrapped_windows_reply_is_decoded_to_its_text_at_the_send_hop():
    def run_ssh(member, key, command):
        return subprocess.CompletedProcess([command], 1, b"", CLIXML)

    _, status, hop, detail = gate.probe_box({"box": "mini"}, ("n", SID), run_ssh=run_ssh,
                                            fetch_receipts=lambda s, t: [], key="k", timeout=1, interval=1,
                                            sleep=lambda s: None)
    assert (status, hop) == (gate.MISSING, "send")
    assert detail == "unimatrix router not reachable: no router is listening"
    assert "CLIXML" not in detail
    assert gate.decode_clixml("plain text") == "plain text"
    assert gate.decode_clixml("#< CLIXML\n<broken") == "#< CLIXML\n<broken"


def test_the_windows_probe_silences_progress_and_asks_for_text_output(monkeypatch):
    import base64
    mux = gate._sibling("lib/unimatrix_box_mux.py", "unimatrix_inbound_gate_mux")
    monkeypatch.setattr(mux, "far_platform", lambda box: "win32")
    seen = []

    def run_ssh(member, key, command):
        seen.append(command)
        return subprocess.CompletedProcess([command], 0, b"", b"")

    gate.probe_box({"box": "machine-a"}, ("n", SID), run_ssh=run_ssh, fetch_receipts=lambda s, t: [], key="k",
                   timeout=1, interval=1, sleep=lambda s: None, local_box="machine-b")
    assert " -OutputFormat Text -EncodedCommand " in seen[0]
    script = base64.b64decode(seen[0].rsplit(" ", 1)[1]).decode("utf-16le")
    assert script.lstrip().startswith("$ProgressPreference = 'SilentlyContinue'")


def test_the_failed_line_names_enrollable_boxes_and_the_required_key_without_a_second_route_lookup(capsys):
    calls = []

    def route_for(m):
        calls.append(m["box"])
        return "no control key" if m["box"] == "example-fleet" else route(m)

    rc, _ = run_main(World({"mini": "silent", "example-fleet": "silent"}), route_for=route_for)
    err = capsys.readouterr().err
    assert rc == 1 and "FAILED" in err
    assert "enrollable far boxes (control route present): mini;" in err and "example-fleet:" not in err.split("enrollable")[1]
    assert "set unimatrix.inbound_gate_boxes" in err
    assert calls == ["mini", "example-fleet"]
