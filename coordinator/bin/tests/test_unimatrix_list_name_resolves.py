"""Every name `unimatrix-send.py --list` prints, and every roster box-alias form, resolves with --to to that session.

Printed names come from unimatrix-send.py's listing_rows over the router's own list reply; each is resolved as
--to does (resolve_send_target, then the fold a missed name is retried through), over a tmp_path registry.
"""
import asyncio
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


router = _load("unimatrix-peer-router.py", "list_name_router")
roster = _load("unimatrix-roster.py", "list_name_roster")
send = _load("unimatrix-send.py", "list_name_send")

# A row in one of these states is printed as a diagnosis: --to may refuse it.
UNSENDABLE_STATES = {"stale", "unreachable", "unregistered"}

CODEX_STEM = "coordinator-content-repo-codex-machine-b-lo-25"
CODEX_SID = "01a1fab0-66ce-7073-b564-27f8c32fc2a7"


def mirror(name, far, remote, box_field, box_id, sock, ep, sid, **extra):
    return {"pid": os.getpid(), "name": name, "unimatrixFarName": far, "messagingSocketPath": ep,
            "macSocketPath": sock, "farPid": 4242, "unimatrixRemote": remote, "box": box_field,
            "unimatrixBox": box_id, "vendor": "claude", "sessionId": sid, "target": None,
            "startedAt": 1, **roster.supervisor_fields(), **roster.far_seen_fields(), **extra}


def codex_row(stem, box_label):
    pid = os.getpid()
    return mirror(f"{stem}.{box_label}", stem, "example-operator@Machine-b.local", "Machine-b.local", "machine-b",
                  "/tmp/cc-socks/codex.sock", "/tmp/cc-socks/mirror-codex.sock", f"peer-{stem}-1",
                  vendor="codex", target=CODEX_SID, session_id=CODEX_SID, provider="codex", schema_version=1,
                  address_version=1, aliases=[], codexHolder="live", farPidDomain="darwin",
                  procStart=roster.proc_start(pid), pidDomain=roster.pid_domain())


def make_router(tmp_path, rows):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    for key, row in rows.items():
        (sessions / f"{key}.json").write_text(json.dumps(row), encoding="utf-8")
    return router.Router([], sessions_dir=sessions, state_dir=tmp_path / "home" / "unimatrix" / "router",
                         endpoint_dir=tmp_path / "eps")


def listing(r):
    """The rows `--list` prints over the router's own list reply."""
    rows, _ = send.listing_rows(asyncio.run(r._list_reply("cli")))
    return rows


def listed(r):
    return [row["name"] for row in listing(r)]


def resolve_as_to(r, query):
    """`--to query`: the direct resolution, then the fold a missed name is retried through."""
    got = r.resolve_send_target(query)
    if got["ok"] or not got.get("miss"):
        return got
    canonical, refusal = asyncio.run(r._fold_send_miss("cli", query))
    return r.resolve_send_target(canonical) if canonical else (refusal or got)


def reaches(r, query, endpoint):
    got = resolve_as_to(r, query)
    return got["ok"] and got["endpoint"] == endpoint


def use_box(monkeypatch, box):
    monkeypatch.setattr(router._contract(), "local_box", lambda: box)
    monkeypatch.setattr(send._sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send"),
                        "local_box", lambda: box)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(router.Router, "mirror_stale_dir", str(tmp_path / "stale"))
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True)
    use_box(monkeypatch, "machine-a")


LOCAL_START = "Tue Dec 22 21:30:00 2026"  # EST+5 rendering of the faked process start
UTC_START = "Wed Dec 23 02:30:00 2026"
DEAD_START = "Mon Jan  1 00:00:00 2001"


@pytest.fixture
def mac_in_est(monkeypatch):
    """A macOS box named machine-b, five hours west of UTC, whose every pid started at LOCAL_START."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset() is POSIX-only; the rule applies to macOS alone")
    monkeypatch.setenv("TZ", "EST+5")
    time.tzset()
    monkeypatch.setattr(sys, "platform", "darwin")
    use_box(monkeypatch, "machine-b")
    core = importlib.import_module("_unimatrix.proc")
    monkeypatch.setattr(core, "proc_start", lambda pid, platform=None: LOCAL_START)
    yield
    monkeypatch.undo()
    time.tzset()


def native(name, sid, stamp, **extra):
    return {"pid": os.getpid(), "name": name, "sessionId": sid, "procStart": stamp, "cwd": "/w/proj",
            "messagingSocketPath": f"/tmp/cc-socks/{sid[:8]}.sock", "kind": "interactive", "startedAt": 1, **extra}


def far(name, sid, **extra):
    stem = name.partition(".")[0]
    return mirror(name, stem, "example-operator@Mac-mini.local", "mac-mini", "mac-mini", f"/tmp/cc-socks/far-{sid}.sock",
                  f"/tmp/cc-socks/{sid}.sock", sid, **extra)


def test_every_printed_name_is_accepted_by_to_and_reaches_its_own_session(tmp_path, mac_in_est):
    rows = {
        "utc": native("proj-a1", "11111111-1111-1111-1111-111111111111", UTC_START),
        "local": native("proj-b2", "22222222-2222-2222-2222-222222222222", LOCAL_START),
        "retitled": native("My title", "33333333-3333-3333-3333-333333333333", UTC_START, nameSource="user",
                           cwd="/w/other"),
        "far": far("far-c3.Mac-mini", "sid-c3"),
        "reused": native("proj-z9", "44444444-4444-4444-4444-444444444444", DEAD_START),
    }
    stale_dir = tmp_path / "stale"
    stale_dir.mkdir()
    (stale_dir / "gone.stale.json").write_text(json.dumps(
        {"name": "gone-d4.Mac-mini", "box": "mac-mini", "until": int(time.time()) + 600}), encoding="utf-8")
    r = make_router(tmp_path, rows)
    printed = {row["name"]: row["state"] for row in listing(r)}
    expected = {"proj-a1-machine-b": "utc", "proj-b2-machine-b": "local", "other-3333-machine-b": "retitled",
                "far-c3-mac-mini": "far"}
    sendable = {name for name, state in printed.items() if state not in UNSENDABLE_STATES}
    assert sendable == set(expected), printed
    assert set(printed) - sendable, "the stale mark is printed as a diagnosis"
    for name, key in expected.items():
        assert reaches(r, name, rows[key]["messagingSocketPath"]), (name, resolve_as_to(r, name))


def test_did_you_mean_offers_only_names_a_send_takes(tmp_path, mac_in_est):
    rows = {
        "live": native("alpha-live", "11111111-1111-1111-1111-111111111111", UTC_START),
        "dead": native("bravo-dead", "22222222-2222-2222-2222-222222222222", DEAD_START),
        "hidden": far("charlie-hidden.Mac-mini", "sid-hidden", unimatrixFarSeen=1),
        "one": far("delta-twin.Mac-mini", "sid-one"),
        "two": far("delta-twin.Mac-mini", "sid-two"),
    }
    r = make_router(tmp_path, rows)
    for typed in ("ravo-dead", "harlie-hidden", "elta-twin"):
        for out in (r.resolve_send_target(typed), r.resolve_relay_target(typed)):
            assert not out["ok"] and "did you mean" not in out["error"], (typed, out)

    r.last_refusal, r.last_resolved_far = "kept", True
    r.last_resolved_row, r.last_transport_identity = ("row", "box"), ("identity",)
    hint = r._did_you_mean("lpha-live", r._session_rows())
    assert hint == "; did you mean alpha-live"
    assert (r.last_refusal, r.last_resolved_far, r.last_resolved_row, r.last_transport_identity) == (
        "kept", True, ("row", "box"), ("identity",))
    assert "did you mean alpha-live" in r.resolve_send_target("lpha-live")["error"]
    assert reaches(r, "alpha-live", rows["live"]["messagingSocketPath"])

    r.transport_sources["echo-face"] = None
    assert not r._send_accepts("echo-face", r._session_rows()), "a face with no origin is refused by --to"


def test_folded_miss_reply_hint_offers_only_names_a_send_takes(tmp_path, mac_in_est):
    rows = {
        "live": native("alpha-live", "11111111-1111-1111-1111-111111111111", UTC_START),
        "one": far("delta-twin.Mac-mini", "sid-one"),
        "two": far("delta-twin.Mac-mini", "sid-two"),
    }
    r = make_router(tmp_path, rows)
    r._roster_failures = lambda: [{"box": "other-box", "verb": "roster", "rc": 255}]

    async def bare_miss(req):
        return {"ok": False, "miss": True}

    r._dispatch_once = bare_miss

    def reply(typed):
        return asyncio.run(r._dispatch_folded({"op": "send", "to": typed, "as": "cli", "text": "x"}))["error"]

    assert "did you mean alpha-live" in reply("lpha-live")
    assert "did you mean" not in reply("elta-twin")


def test_machine_b_listed_name_and_roster_alias_forms_reach_the_listed_session(tmp_path):
    row = codex_row(CODEX_STEM, "Machine-b")
    r = make_router(tmp_path, {"d": row})
    (name,) = listed(r)
    assert name == f"{CODEX_STEM}.Machine-b"
    for query in (name, CODEX_STEM, f"{CODEX_STEM}.Machine-b.local", f"{CODEX_STEM}.machine-b",
                  f"{CODEX_STEM}.machine-b-lan", f"{CODEX_STEM}.machine-b.local"):
        assert reaches(r, query, row["messagingSocketPath"]), query


def test_mac_mini_listed_name_reaches_the_live_session_past_a_hidden_lan_twin(tmp_path):
    """The `-lan` alias row of the same far session is hidden from the listing; both its name and the listed one reach the live row."""
    sock = "/tmp/cc-socks/388.sock"
    live = mirror("holo-7e.Mac-mini", "holo-7e", "example-operator@Mac-mini.local", "mac-mini", "mac-mini", sock,
                  "/tmp/cc-socks/live.sock", "sid-7e")
    stale = mirror("holo-7e.mac-mini-lan", "holo-7e", "mac-mini-lan", "mac-mini", "mac-mini", sock,
                   "/tmp/cc-socks/stale.sock", "sid-7e", unimatrixFarSeen=1)
    r = make_router(tmp_path, {"live": live, "stale": stale})
    assert listed(r) == ["holo-7e-mac-mini"]
    for query in ("holo-7e-mac-mini", "holo-7e.Mac-mini", "holo-7e.mac-mini-lan", "holo-7e.mac-mini", "holo-7e"):
        assert reaches(r, query, live["messagingSocketPath"]), query
        assert r.last_resolved_row[0] == "holo-7e.Mac-mini"


def test_mac_mini_lan_alias_form_reaches_a_row_listed_under_the_local_name(tmp_path):
    live = mirror("proj-f3.Mac-mini", "proj-f3", "example-operator@Mac-mini.local", "mac-mini", "mac-mini",
                  "/tmp/cc-socks/1.sock", "/tmp/cc-socks/f3.sock", "sid-f3")
    r = make_router(tmp_path, {"live": live})
    for query in (listed(r)[0], "proj-f3.mac-mini-lan", "proj-f3.Mac-mini.local", "proj-f3.mac-mini"):
        assert reaches(r, query, live["messagingSocketPath"]), query


def test_gipsy_linux_lan_label_resolves_by_its_listed_name_and_box_forms(tmp_path):
    row = mirror("proj-dc.gipsy-lan", "proj-dc", "gipsy-lan", "gipsy", "gipsy", "/tmp/cc-socks/2.sock",
                 "/tmp/cc-socks/dc.sock", "sid-dc")
    r = make_router(tmp_path, {"g": row})
    for query in (listed(r)[0], "proj-dc.gipsy", "proj-dc.gipsy.local", "proj-dc"):
        assert reaches(r, query, row["messagingSocketPath"]), query


def test_every_listed_far_name_resolves_to_its_own_session(tmp_path):
    rows = {
        "d": codex_row(CODEX_STEM, "Machine-b"),
        "m": mirror("a-1.Mac-mini", "a-1", "example-operator@Mac-mini.local", "mac-mini", "mac-mini", "/tmp/cc-socks/3.sock",
                    "/tmp/cc-socks/a.sock", "sid-a"),
        "g": mirror("b-2.gipsy-lan", "b-2", "gipsy-lan", "gipsy", "gipsy", "/tmp/cc-socks/4.sock",
                    "/tmp/cc-socks/b.sock", "sid-b"),
    }
    r = make_router(tmp_path, rows)
    printed_by_key = {"d": f"{CODEX_STEM}.Machine-b", "m": "a-1-mac-mini", "g": "b-2.gipsy-lan"}
    by_name = {row["name"]: row["messagingSocketPath"] for row in rows.values()}
    shown = {rows[key]["name"]: printed for key, printed in printed_by_key.items()}
    assert sorted(listed(r)) == sorted(shown.values())
    for name, endpoint in by_name.items():
        assert reaches(r, name, endpoint), name
        assert reaches(r, shown[name], endpoint), shown[name]


def test_two_live_sessions_behind_one_name_still_refuse(tmp_path):
    one = mirror("dup-1.Mac-mini", "dup-1", "example-operator@Mac-mini.local", "mac-mini", "mac-mini", "/tmp/cc-socks/5.sock",
                 "/tmp/cc-socks/one.sock", "sid-one")
    two = mirror("dup-1.Mac-mini", "dup-1", "example-operator@Mac-mini.local", "mac-mini", "mac-mini", "/tmp/cc-socks/6.sock",
                 "/tmp/cc-socks/two.sock", "sid-two")
    r = make_router(tmp_path, {"one": one, "two": two})
    for query in ("dup-1.Mac-mini", "dup-1.mac-mini-lan"):
        got = r.resolve_send_target(query)
        assert not got["ok"] and "no unique live session" in got["error"], query


def test_a_hidden_row_of_a_different_session_is_never_redirected_to_a_listed_one(tmp_path):
    live = mirror("x-1.Mac-mini", "x-1", "example-operator@Mac-mini.local", "mac-mini", "mac-mini", "/tmp/cc-socks/7.sock",
                  "/tmp/cc-socks/live.sock", "sid-live")
    other = mirror("x-1.mac-mini-lan", "x-1", "mac-mini-lan", "mac-mini", "mac-mini", "/tmp/cc-socks/8.sock",
                   "/tmp/cc-socks/other.sock", "sid-other", unimatrixFarSeen=1)
    r = make_router(tmp_path, {"live": live, "other": other})
    got = r.resolve_send_target("x-1.mac-mini-lan")
    assert not got["ok"]


@pytest.mark.parametrize("query", ["a-1.otherbox", "a-1.Mac", "a-", "a-1.Mac-mini.extra"])
def test_unknown_or_partial_names_are_never_matched_loosely(tmp_path, query):
    row = mirror("a-1.Mac-mini", "a-1", "example-operator@Mac-mini.local", "mac-mini", "mac-mini", "/tmp/cc-socks/9.sock",
                 "/tmp/cc-socks/a.sock", "sid-a")
    r = make_router(tmp_path, {"a": row})
    assert not r.resolve_send_target(query)["ok"]
