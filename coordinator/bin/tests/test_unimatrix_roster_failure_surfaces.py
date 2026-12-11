"""A failed remote roster is named by the router's list reply and exact-send refusal, and unimatrix-send prints it."""
import json
import os
import re

import pytest

import test_unimatrix_send as send_tests
from test_unimatrix_box_suffix_spellings import mirror_row
from test_unimatrix_router_addressing import router, run

us = send_tests.us
BOX = "mac-mini"


def put_record(box=BOX, rc=255, reason="Permission denied", alias="Mac-mini-lan"):
    """Write one roster-failure record the way the roster supervisor does, under the harness's settings home."""
    path = router._roster().roster_state_path(alias)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"alias": alias, "box": box, "verb": "roster", "rc": rc, "reason": reason,
                                "since": "2026-12-11T14:05:17Z", "pid": os.getpid()}))
    return path


def list_reply(h):
    return h.router._dispatch({"op": "list", "as": "cli"})


def print_list(monkeypatch, capsys, resp):
    fake = send_tests._FakeRouter(resp)
    monkeypatch.setattr(us, "_router", lambda: fake)
    rc = us.main(["--list"])
    return rc, capsys.readouterr().out


def send_cli(monkeypatch, capsys, resp, to):
    fake = send_tests._FakeRouter(resp)
    monkeypatch.setattr(us, "_router", lambda: fake)
    rc = us.main(["--to", to, "hi"])
    return rc, capsys.readouterr().err


def test_list_reply_carries_the_record_and_send_prints_one_named_line(tmp_path, monkeypatch, capsys):
    out = {}

    async def body(h):
        put_record()
        out["resp"] = await list_reply(h)
    run(tmp_path, monkeypatch, body)
    assert out["resp"]["ok"] and [r["box"] for r in out["resp"]["roster_errors"]] == [BOX]
    rc, text = print_list(monkeypatch, capsys, out["resp"])
    assert rc == 0
    assert re.findall(r"^ROSTER-FAILED .*$", text, re.M) == ["ROSTER-FAILED mac-mini: verb=roster rc=255: Permission denied"]


def test_a_cleared_record_prints_no_roster_failed_line(tmp_path, monkeypatch, capsys):
    out = {}

    async def body(h):
        put_record().unlink()
        out["resp"] = await list_reply(h)
    run(tmp_path, monkeypatch, body)
    assert out["resp"]["roster_errors"] == []
    _, text = print_list(monkeypatch, capsys, out["resp"])
    assert "ROSTER-FAILED" not in text


def test_a_reply_without_the_key_prints_nothing(tmp_path, monkeypatch, capsys):
    resp = {"ok": True, "peers": [], "reachable": [], "agents": []}
    rc, text = print_list(monkeypatch, capsys, resp)
    assert rc == 0 and "ROSTER-FAILED" not in text


@pytest.mark.parametrize("typed", ["beta-one.mac-mini-lan", "beta-one.Mac-mini", "beta-one.MAC-MINI"])
def test_exact_to_on_a_failed_box_names_the_failure_and_lists_no_stem(tmp_path, monkeypatch, capsys, typed):
    out = {}

    async def body(h):
        await h.local("beta-two")
        put_record()
        out["resp"] = await h.send(typed)
    run(tmp_path, monkeypatch, body)
    resp = out["resp"]
    assert resp["ok"] is False and "same_stem" not in resp
    assert "roster of mac-mini failed (verb=roster rc=255: Permission denied)" in resp["error"]
    rc, err = send_cli(monkeypatch, capsys, resp, typed)
    assert rc == 1 and "verb=roster rc=255" in err and "sharing its stem" not in err


def test_an_address_on_another_box_keeps_the_plain_miss(tmp_path, monkeypatch):
    out = {}

    async def body(h):
        put_record()
        out["resp"] = await h.send("beta-one.other-box-lan")
    run(tmp_path, monkeypatch, body)
    assert out["resp"]["miss"] is True and "roster" not in out["resp"]["error"]


def test_a_bare_name_miss_names_the_failed_roster_and_drops_stems_on_that_box(tmp_path, monkeypatch):
    out = {}

    async def body(h):
        await h.local("beta-two")
        await mirror_row(h, "beta-one.Mac-mini", "beta-one", box_fields=True)
        put_record()
        out["failed"] = await h.send("beta-xx")
        os.remove(router._roster().roster_state_path("Mac-mini-lan"))
        out["healthy"] = await h.send("beta-xx")
    run(tmp_path, monkeypatch, body)
    assert out["failed"]["same_stem"] == ["beta-two"]
    assert "; roster failed for mac-mini (verb=roster rc=255)" in out["failed"]["error"]
    assert "beta-one.Mac-mini" in out["healthy"]["same_stem"]
    assert "roster failed" not in out["healthy"]["error"]
