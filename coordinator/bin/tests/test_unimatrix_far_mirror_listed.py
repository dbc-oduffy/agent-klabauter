"""Characterization of far Claude and Muse mirror rows: roster listing, router reachable set, `--list` ALIVE cell.

Each case builds one mirror entry in a tmp sessions registry and asks the three surfaces about it:
`roster.entry_listed`, the router's `roster_rows` reachable set, and `unimatrix-send.py :: _alive_cell`
over the router's own row. No spawn, no network, no real settings home.
"""
import importlib.util
import json
import os
import re
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


router = _load("unimatrix-peer-router.py", "far_mirror_listed_router")
roster = _load("unimatrix-roster.py", "far_mirror_listed_roster")
send = _load("unimatrix-send.py", "far_mirror_listed_send")

FAR_SOCK = "/tmp/cc-socks/cc-msg-086bf13a2ac11a310327603bcc2288c5.sock"
REMOTE = "example-operator@192.168.0.174"
FAR_BOX = "mac-mini"
STALE_SEEN_MS = int((time.time() - 10 * roster.FAR_SEEN_MAX_AGE_SECONDS) * 1000)
VENDORS = ("claude", "muse")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(router._contract(), "local_box", lambda: "machine-a")
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True)


def _base(vendor: str, name: str) -> dict:
    return {"pid": os.getpid(), "name": name, "vendor": vendor, "sessionId": f"sid-{name}", "startedAt": 1,
            "unimatrixBox": FAR_BOX, "box": FAR_BOX, "messagingSocketPath": f"/tmp/cc-socks/mirror-{name}.sock"}


def bridge_relayed(vendor, name="far-bridge", *, seen=True, live_at=None) -> dict:
    """A roster-made bridge mirror: far-socket field, host, roster supervisor, and a far-seen stamp."""
    row = {**_base(vendor, name), "macSocketPath": FAR_SOCK, "unimatrixRemote": REMOTE, **roster.supervisor_fields()}
    row.update(roster.far_seen_fields() if seen else {})
    if live_at is not None:
        row["unimatrixFarLiveAt"] = live_at
    return row


def hand_started(vendor, name="far-hand", *, seen=True) -> dict:
    """A hand-started relay row: names its host but carries no far-socket field."""
    row = {**_base(vendor, name), "unimatrixRemote": REMOTE}
    row.update(roster.far_seen_fields() if seen else {})
    return row


def push_only(vendor, name="far-push", *, live_at=None) -> dict:
    """A relay-pushed mirror: `unimatrixMirror`, no host and no far-socket field."""
    row = {**_base(vendor, name), "unimatrixMirror": True, "unimatrixClient": "far-relay"}
    if live_at is not None:
        row["unimatrixFarLiveAt"] = live_at
    return row


def surfaces(tmp_path: Path, row: dict) -> dict:
    """What the roster, the router and `--list` say about `row`: {listed, reachable, mirror_only, alive}."""
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    (sessions / f"{row['name']}.json").write_text(json.dumps(row), encoding="utf-8")
    r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps")
    reachable, rows = r.roster_rows()
    listed = f"{row['name']}-{FAR_BOX}" if row["vendor"] == "claude" else row["name"]
    agent = next((x for x in rows if x["name"] in (row["name"], listed)), None)
    return {"listed": roster.entry_listed(row), "reachable": row["name"] in reachable,
            "mirror_only": bool(agent and agent.get("mirror_only")),
            "alive": send._alive_cell(agent) if agent else None}


def _fresh() -> float:
    return time.time()


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_bridge_mirror_with_a_fresh_far_seen_stamp_is_listed_and_reachable(tmp_path, vendor):
    got = surfaces(tmp_path, bridge_relayed(vendor))
    assert got["listed"] is True and got["reachable"] is True
    assert got["mirror_only"] is False


SEEN = re.compile(r"seen \d+s")


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_bridge_mirror_prints_how_recently_its_roster_poll_saw_it_never_yes(tmp_path, vendor):
    assert SEEN.fullmatch(surfaces(tmp_path, bridge_relayed(vendor))["alive"])


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_bridge_mirror_with_a_fresh_far_live_stamp_still_prints_its_seen_age(tmp_path, vendor):
    assert SEEN.fullmatch(surfaces(tmp_path, bridge_relayed(vendor, live_at=_fresh()))["alive"])


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_seen_age_counts_seconds_since_the_roster_poll(tmp_path, vendor):
    row = {**bridge_relayed(vendor), "unimatrixFarSeen": int((time.time() - 40) * 1000)}
    assert surfaces(tmp_path, row)["alive"] in ("seen 40s", "seen 41s")


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_bridge_mirror_without_a_fresh_far_seen_stamp_is_hidden_everywhere(tmp_path, vendor):
    row = bridge_relayed(vendor, seen=False)
    assert surfaces(tmp_path, row) == {"listed": False, "reachable": False, "mirror_only": False, "alive": None}
    row = {**bridge_relayed(vendor, name="far-stale"), "unimatrixFarSeen": STALE_SEEN_MS}
    assert surfaces(tmp_path, row) == {"listed": False, "reachable": False, "mirror_only": False, "alive": None}


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_bridge_mirror_whose_roster_supervisor_is_gone_is_hidden_everywhere(tmp_path, vendor):
    row = {**bridge_relayed(vendor), "unimatrixRosterPid": 2 ** 22 + 7}
    got = surfaces(tmp_path, row)
    assert got["listed"] is False and got["reachable"] is False


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_hand_started_relay_row_with_a_fresh_far_seen_stamp_is_listed_and_reachable(tmp_path, vendor):
    got = surfaces(tmp_path, hand_started(vendor))
    assert got["listed"] is True and got["reachable"] is True


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_hand_started_relay_row_prints_its_seen_age_never_yes(tmp_path, vendor):
    assert SEEN.fullmatch(surfaces(tmp_path, hand_started(vendor))["alive"])


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_hand_started_relay_row_without_a_far_seen_stamp_is_hidden_everywhere(tmp_path, vendor):
    got = surfaces(tmp_path, hand_started(vendor, seen=False))
    assert got == {"listed": False, "reachable": False, "mirror_only": False, "alive": None}


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_push_only_mirror_with_a_fresh_far_live_stamp_is_listed_reachable_and_alive_unknown(tmp_path, vendor):
    got = surfaces(tmp_path, push_only(vendor, live_at=_fresh()))
    assert got == {"listed": True, "reachable": True, "mirror_only": False, "alive": "unknown"}


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_push_only_mirror_without_a_far_live_stamp_is_listed_mirror_only_and_unknown(tmp_path, vendor):
    got = surfaces(tmp_path, push_only(vendor))
    assert got == {"listed": True, "reachable": True, "mirror_only": True, "alive": "unknown"}


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_push_only_mirror_with_an_expired_far_live_stamp_is_mirror_only_and_unknown(tmp_path, vendor):
    expired = _fresh() - router._contract().FAR_LIVE_TTL_S - 60
    got = surfaces(tmp_path, push_only(vendor, live_at=expired))
    assert got == {"listed": True, "reachable": True, "mirror_only": True, "alive": "unknown"}


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_push_only_mirror_whose_pid_is_dead_is_hidden_everywhere(tmp_path, vendor):
    row = {**push_only(vendor, live_at=_fresh()), "pid": 2 ** 22 + 11}
    got = surfaces(tmp_path, row)
    assert got["listed"] is False and got["reachable"] is False


def _mistral(row: dict) -> dict:
    return {**row, "vendor": "mistral"}


@pytest.mark.parametrize("make", [bridge_relayed, hand_started])
def test_a_far_mistral_row_without_a_live_stamp_is_not_listed(tmp_path, make):
    assert surfaces(tmp_path, _mistral(make("mistral")))["reachable"] is False


@pytest.mark.parametrize("make", [bridge_relayed, hand_started])
def test_a_far_mistral_row_with_a_fresh_live_stamp_is_listed(tmp_path, make):
    row = {**_mistral(make("mistral")), "unimatrixFarLiveAt": _fresh()}
    assert surfaces(tmp_path, row)["reachable"] is True


def test_a_far_mistral_row_with_an_expired_live_stamp_is_not_listed(tmp_path):
    expired = _fresh() - router._contract().FAR_LIVE_TTL_S - 60
    assert surfaces(tmp_path, _mistral(bridge_relayed("mistral", live_at=expired)))["reachable"] is False


def _pushed_mirror(name, mirror_name, held_by="machine-b") -> dict:
    return {"pid": os.getpid(), "name": name, "unimatrixMirrorName": mirror_name, "unimatrixBox": held_by,
            "unimatrixMirror": True, "unimatrixClient": "192.168.0.198"}


def test_a_mirror_held_by_one_box_for_a_session_on_another_lists_the_box_the_session_runs_on(tmp_path):
    entry = _pushed_mirror("example-retrieval-repo-75.Machine-b", "example-retrieval-repo-75.machine-a")
    assert send._owning_box(entry["name"], "machine-b", "mac-mini", entry) == "machine-a"
    assert send._owning_box(entry["name"], "machine-b", "mac-mini") == "machine-b"


def test_a_mirror_listing_reads_the_owning_box_from_the_sessions_registry(tmp_path):
    entry = _pushed_mirror("example-retrieval-repo-75.Machine-b", "example-retrieval-repo-75.machine-a.local")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "mirror.json").write_text(json.dumps(entry), encoding="utf-8")
    found = {e["name"]: e for e in send._session_entries()}[entry["name"]]
    assert send._owning_box(entry["name"], found.get("box", "-"), "mac-mini", found) == "machine-a"


def test_a_mirror_whose_session_runs_on_the_holding_box_keeps_that_box():
    entry = _pushed_mirror("tmp-mistral-machine-b-lo-13.Machine-b", "tmp-mistral-machine-b-lo-13")
    assert send._owning_box(entry["name"], "machine-b", "mac-mini", entry) == "machine-b"


def test_a_roster_poll_stamps_origin_liveness_only_for_mistral():
    assert roster.far_live_fields({"vendor": "mistral"}) == {}
    assert roster.far_live_fields({"vendor": "mistral"}, {"unimatrixFarLiveAt": 5.0}) == {"unimatrixFarLiveAt": 5.0}
    assert roster.far_live_fields({"vendor": "claude"}) == {}


def _list_rows(tmp_path: Path, monkeypatch, capsys) -> dict:
    """`unimatrix-send.py --list` over the router's own list reply for the tmp sessions registry: {printed NAME: cells}."""
    r = router.Router([], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                      endpoint_dir=tmp_path / "eps")
    reachable, rows = r.roster_rows()

    class _Router:
        ROUTER_ENDPOINT_SEED = "seed"

        @staticmethod
        def endpoint_path(seed, endpoint_dir):
            return "ctl"

        @staticmethod
        def request_line(ctl, req):
            return {"ok": True, "reachable": reachable, "agents": rows, "peers": []}

    monkeypatch.setattr(send, "_router", lambda: _Router)
    monkeypatch.setattr(send, "_print_down_bridges", lambda: None)
    assert send.main(["--list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    cells = [line.split("\t") for line in lines[1:] if "\t" in line]
    return {c[0]: c for c in cells}


def test_a_far_claude_mirror_with_a_non_derived_registry_name_lists_its_box_vendor_and_seen_age(
        tmp_path, monkeypatch, capsys):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    row = {**bridge_relayed("claude", name="far display title"), "nameSource": "user", "cwd": "/work/unreal-example-game-repo",
           "sessionId": "39ab-0000"}
    (sessions / "far.json").write_text(json.dumps(row), encoding="utf-8")
    listed = _list_rows(tmp_path, monkeypatch, capsys)
    assert len(listed) == 1
    cells = next(iter(listed.values()))
    assert cells[1] == FAR_BOX and cells[2] == "no" and cells[3] == "claude"
    assert SEEN.fullmatch(cells[5])


def test_a_far_claude_mirror_with_a_derived_registry_name_keeps_its_metadata(tmp_path, monkeypatch, capsys):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "far.json").write_text(json.dumps(bridge_relayed("claude", name="far-bridge")), encoding="utf-8")
    cells = next(iter(_list_rows(tmp_path, monkeypatch, capsys).values()))
    assert cells[1] == FAR_BOX and cells[3] == "claude" and SEEN.fullmatch(cells[5])


MIXED_HOST = "Mac-mini.local"


def _mixed_case_mirror(name="far-mixed.Mac-mini") -> dict:
    """A bridge mirror whose box fields keep the host's mixed-case spelling."""
    row = bridge_relayed("claude", name=name)
    row.update({"unimatrixBox": f"example-operator@{MIXED_HOST}", "box": f"example-operator@{MIXED_HOST}",
                "unimatrixRemote": f"example-operator@{MIXED_HOST}"})
    return row


def _router_for(tmp_path: Path, *rows: dict):
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    for index, row in enumerate(rows):
        (sessions / f"{index}-{row['name']}.json").write_text(json.dumps(row), encoding="utf-8")
    return router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps")


@pytest.mark.parametrize("label", ["mac-mini", "Mac-mini", "MAC-MINI", "mac-mini-lan", "Mac-mini-LAN", "mac-mini.local",
                                   "Mac-mini.local", "MAC-MINI.LOCAL", "Mac-mini.Local"])
def test_a_mixed_case_far_mirror_resolves_under_every_probe_form_of_its_box(tmp_path, label):
    got = _router_for(tmp_path, _mixed_case_mirror()).resolve_send_target(f"far-mixed.{label}")
    assert got["ok"], got


def test_a_far_mirror_stem_never_case_folds(tmp_path):
    got = _router_for(tmp_path, _mixed_case_mirror()).resolve_send_target("Far-Mixed.mac-mini")
    assert not got["ok"], got


def test_two_far_mirrors_equal_after_box_normalisation_still_refuse_as_ambiguous(tmp_path):
    other = _mixed_case_mirror("far-mixed.mac-mini")
    other["messagingSocketPath"] = "/tmp/cc-socks/mirror-other.sock"
    other["sessionId"] = "sid-other"
    other["macSocketPath"] = "/tmp/cc-socks/cc-msg-other.sock"
    got = _router_for(tmp_path, _mixed_case_mirror(), other).resolve_send_target("far-mixed.MAC-MINI")
    assert not got["ok"] and "ambiguous" in got["error"], got
