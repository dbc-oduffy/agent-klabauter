"""Every spelling of a far box suffix (display form, any case, `-lan` route alias) reaches the same mirrored session, and a miss never stem-matches a session on another box."""
import json
import os
import secrets

import pytest

from test_unimatrix_router_addressing import router, run

MIRROR = "beta-one.Mac-mini"
SPELLINGS = ["beta-one.Mac-mini", "beta-one.mac-mini", "beta-one.MAC-MINI", "beta-one.mac-mini-lan",
             "BETA-ONE.Mac-Mini-LAN", "beta-one.mac-mini.local"]


@pytest.fixture(autouse=True)
def _box_under_test_is_not_the_typed_box(monkeypatch):
    """A host named like the mirrored box would make every typed suffix the local one."""
    monkeypatch.setattr(router._contract(), "local_box", lambda: "machine-a")


def reached(resp):
    """True when the send found the mirror row and wrote to its endpoint."""
    return resp.get("ok") is True and resp.get("written") is True and "same_stem" not in resp


async def mirror_row(h, name, far_name, *, box_fields):
    """A live far mirror row named `name`; `box_fields` False leaves only the name and the remote to say which box."""
    endpoint = router.endpoint_path(f"far-{len(h.servers)}", h.endpoints)
    h.servers.append(await router.start_private_server(h.receive, endpoint))
    roster = router._roster()
    row = {"pid": os.getpid(), "name": name, "unimatrixFarName": far_name, "messagingSocketPath": endpoint,
           "macSocketPath": "/far/cc-msg-1.sock", "farPid": 1, "vendor": "claude",
           "sessionId": f"far-{len(h.servers)}", **roster.supervisor_fields(), **roster.far_seen_fields()}
    row["unimatrixRemote"] = "Mac-mini-lan"
    if box_fields:
        row.update({"box": "Mac-mini", "unimatrixBox": "Mac-mini"})
    (h.sessions / f"{len(h.servers)}.json").write_text(json.dumps(row))
    # trap: a Windows recipient_token raises on a missing key.
    roster.write_peer_key(str(h.sessions / roster.key_name(row["pid"], endpoint)), {"peerToken": secrets.token_hex(16)})


@pytest.mark.parametrize("box_fields", [True, False])
@pytest.mark.parametrize("typed", SPELLINGS)
def test_every_spelling_reaches_the_one_mirrored_session(tmp_path, monkeypatch, typed, box_fields):
    async def body(h):
        await mirror_row(h, MIRROR, "beta-one", box_fields=box_fields)
        resp = await h.send(typed)
        assert reached(resp), resp
        assert resp.get("resolved_to", MIRROR) == MIRROR, resp
        assert len(await h.delivered()) == 1
    run(tmp_path, monkeypatch, body)


def test_every_spelling_resolves_to_the_one_row_name(tmp_path, monkeypatch):
    async def body(h):
        await mirror_row(h, MIRROR, "beta-one", box_fields=True)
        for typed in SPELLINGS:
            resp = await h.send(typed)
            assert reached(resp), (typed, resp)
            assert resp.get("resolved_to", MIRROR) == MIRROR, (typed, resp)
        assert len(await h.delivered()) == len(SPELLINGS)
    run(tmp_path, monkeypatch, body)


def test_a_spelling_of_another_box_is_not_folded_onto_the_row(tmp_path, monkeypatch):
    async def body(h):
        await mirror_row(h, MIRROR, "beta-one", box_fields=True)
        resp = await h.send("beta-one.other-box-lan")
        assert resp["miss"] is True and not reached(resp)
    run(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("typed", ["gamma-23.mac-mini-lan", "gamma-23.Mac-mini", "GAMMA-23.MAC-MINI"])
def test_a_far_box_miss_never_stem_matches_a_session_on_another_box(tmp_path, monkeypatch, typed):
    async def body(h):
        await h.local("gamma-be")
        await mirror_row(h, "gamma-be.Mac-mini", "gamma-be", box_fields=True)
        await h.local("delta-one")
        resp = await h.send(typed)
        assert not resp["ok"] and resp["miss"] is True
        assert "gamma-be" not in resp["same_stem"] and not await h.delivered()
    run(tmp_path, monkeypatch, body)


def test_a_far_box_miss_with_no_row_on_that_box_lists_nothing(tmp_path, monkeypatch):
    async def body(h):
        await h.local("gamma-be")
        resp = await h.send("gamma-23.mac-mini-lan")
        assert not resp["ok"] and resp["miss"] is True and resp["same_stem"] == []
    run(tmp_path, monkeypatch, body)


def test_a_bare_miss_still_lists_the_stem_sharing_sessions(tmp_path, monkeypatch):
    async def body(h):
        await h.local("theta-one")
        resp = await h.send("theta-nine")
        assert not resp["ok"] and resp["miss"] is True and resp["same_stem"] == ["theta-one"]
    run(tmp_path, monkeypatch, body)


def test_a_typed_local_box_suffix_still_lists_local_stem_sharers(tmp_path, monkeypatch):
    async def body(h):
        await h.local("theta-one")
        resp = await h.send(f"theta-two.{router._contract().local_box()}")
        assert not resp["ok"] and resp["miss"] is True and resp["same_stem"] == ["theta-one"]
    run(tmp_path, monkeypatch, body)
