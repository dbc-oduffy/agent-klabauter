"""gem_holder.resolve: who holds Group EM and how to reach them, from the verified record then the live roster."""
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BIN))
from _unimatrix import gem_holder  # noqa: E402

pytestmark = pytest.mark.complete

NOW = 1_800_000_000.0
FRESH = int(NOW * 1000) - 5000
STALE = int(NOW * 1000) - 600_000
SID = "11111111-1111-4111-8111-111111111111"
SID2 = "22222222-2222-4222-8222-222222222222"


def _mirror(name="group-em-9d.machine-a", far="group-em-9d", sid=SID, seen=FRESH, **over):
    row = {"name": name, "unimatrixFarName": far, "sessionId": sid, "unimatrixRemote": "me@machine-a-lan",
           "unimatrixBox": "machine-a", "unimatrixFarSeen": seen}
    row.update(over)
    return row


def _local(name="group-em-3a", sid=SID, **over):
    row = {"name": name, "sessionId": sid, "pid": 1, "status": "idle"}
    row.update(over)
    return row


def _resolve(rows, holder=False):
    return gem_holder.resolve(rows, holder=holder, now=NOW)


def test_live_local_record_wins_and_maps_its_row_address() -> None:
    holder = {"session_id": SID, "peer_name": "group-em-3a", "live": True, "box_id": "mini", "remote": False}
    got = _resolve([_local(name="group-em-3a.mini"), _mirror(sid=SID2)], holder)
    assert got["state"] == "live"
    assert got["candidates"] == [{"name": "group-em-3a", "box": "mini", "address": "group-em-3a.mini",
                                  "session_id": SID, "evidence": "record"}]


def test_live_local_record_without_a_row_answers_with_its_peer_name() -> None:
    holder = {"session_id": SID, "peer_name": "group-em-3a", "live": True, "box_id": "mini", "remote": False}
    assert _resolve([], holder)["candidates"][0]["address"] == "group-em-3a"
    nameless = {**holder, "peer_name": None}
    assert _resolve([], nameless)["candidates"][0]["address"] == ""


def test_codex_router_row_matches_holder_by_native_session_id() -> None:
    holder = {"session_id": SID, "peer_name": "codex-group-em", "live": True, "box_id": "mini", "remote": False}
    row = _local(name="codex-group-em.mini", sid="peer-group-abc", session_id=SID)
    got = _resolve([row], holder)
    assert got["state"] == "live"
    assert got["candidates"][0]["address"] == "codex-group-em.mini"
    assert got["candidates"][0]["evidence"] == "record"
    by_target = _local(name="codex-group-em.mini", sid="peer-group-abc", target=SID)
    assert _resolve([by_target], holder)["candidates"][0]["address"] == "codex-group-em.mini"
    unrelated = _resolve([_local(name="codex-group-em.mini", sid="peer-group-abc")], holder)["candidates"][0]
    assert (unrelated["address"], unrelated["evidence"]) == ("codex-group-em.mini", "roster-name")
    assert _resolve([], holder)["candidates"][0]["address"] == "codex-group-em"


def test_addressless_record_hit_falls_to_the_roster() -> None:
    holder = {"session_id": SID, "peer_name": None, "live": True, "box_id": "mini", "remote": False}
    got = _resolve([_mirror(sid=SID2)], holder)
    assert got["candidates"][0]["address"] == "group-em-9d.machine-a"
    assert got["candidates"][0]["evidence"] == "roster-name"


def test_remote_record_with_a_row_names_the_row_address() -> None:
    holder = {"session_id": SID, "peer_name": "group-em-9d", "live": True, "box_id": "machine-a", "remote": True}
    got = _resolve([_mirror()], holder)
    assert got["candidates"][0]["address"] == "group-em-9d.machine-a"
    assert got["candidates"][0]["evidence"] == "record"


def test_remote_record_without_a_row_falls_to_the_roster() -> None:
    holder = {"session_id": SID2, "peer_name": "group-em-x", "live": True, "box_id": "far", "remote": True}
    got = _resolve([_mirror()], holder)
    assert got["state"] == "live"
    assert got["candidates"][0]["address"] == "group-em-9d.machine-a"


def test_fresh_roster_mirror_with_no_record_is_named_with_address_and_box() -> None:
    got = _resolve([_mirror()])
    assert got["state"] == "live"
    assert got["candidates"] == [{"name": "group-em-9d", "box": "machine-a", "address": "group-em-9d.machine-a",
                                  "session_id": SID, "evidence": "roster-name"}]


def test_bridge_mirror_carrying_the_role_is_attested_and_outranks_a_name() -> None:
    attested = _mirror(name="worker.machine-a", far="worker", sid=SID2, unimatrixSenderRole="group-em")
    got = _resolve([_mirror(), attested])
    assert got["state"] == "live"
    assert [(c["address"], c["evidence"]) for c in got["candidates"]] == [("worker.machine-a", "attested")]


def test_a_pushed_mirror_claim_is_never_attested() -> None:
    pushed = _mirror(name="worker.machine-a", far="worker", unimatrixMirror=True, unimatrixSenderRole="group-em")
    assert _resolve([pushed])["state"] == "vacant"
    fresh_named = _mirror(unimatrixMirror=True, unimatrixSenderRole="group-em")
    assert _resolve([fresh_named])["candidates"][0]["evidence"] == "roster-name"


@pytest.mark.parametrize("row", [
    _mirror(seen=STALE),
    _mirror(seen=None),
    _mirror(name="group-em-assistant.machine-a", far="group-em-assistant"),
    _mirror(unimatrixSenderRole="none"),
    _local(status="ended"),
    _local(name="worker-1"),
])
def test_stale_assistant_none_ended_and_unrelated_rows_never_answer(row) -> None:
    assert _resolve([row]) == {"state": "vacant", "candidates": []}


def test_a_multi_hyphen_roster_name_resolves() -> None:
    got = _resolve([_mirror(name="group-em-codex-machine-a-3093.machine-a", far="group-em-codex-machine-a-3093")])
    assert got["state"] == "live"
    assert got["candidates"][0]["name"] == "group-em-codex-machine-a-3093"


def test_a_vendor_prefixed_group_em_resolves() -> None:
    got = _resolve([_local(name="grok-group-em")])
    assert got["state"] == "live"
    assert got["candidates"][0]["name"] == "grok-group-em"
    assert got["candidates"][0]["address"] == "grok-group-em"


def test_a_name_not_starting_group_em_never_resolves_however_many_segments() -> None:
    assert _resolve([_mirror(name="worker-group-em-1.machine-a", far="worker-group-em-1")]) == {"state": "vacant", "candidates": []}


def test_stale_attested_mirror_does_not_answer() -> None:
    stale = _mirror(name="worker.machine-a", far="worker", unimatrixSenderRole="group-em", seen=STALE)
    assert _resolve([stale])["state"] == "vacant"


def test_two_candidates_are_both_listed_and_none_is_chosen() -> None:
    got = _resolve([_mirror(), _local(name="group-em-3a.mini", sid=SID2)])
    assert got["state"] == "ambiguous"
    assert sorted(c["name"] for c in got["candidates"]) == ["group-em-3a", "group-em-9d"]


def test_one_session_seen_twice_is_one_candidate() -> None:
    got = _resolve([_mirror(), _mirror(name="group-em-9d.machine-a.local")])
    assert got["state"] == "live"
    assert len(got["candidates"]) == 1


REMOTE = {"session_id": SID, "peer_name": "group-em-d1", "live": True, "box_id": "machine-a", "remote": True}
OLD = "group-em-d1.machine-a-lan"
NEW = "group-em-d1.192-168-0-243"


def _far(name, seen, sid=SID, far="group-em-d1", **over):
    return _mirror(name=name, far=far, sid=sid, seen=seen, **over)


@pytest.mark.parametrize("stale_first", [True, False])
def test_a_stale_row_never_beats_a_fresh_row_for_the_holder_session(stale_first) -> None:
    rows = [_far(OLD, STALE), _far(NEW, FRESH)]
    got = _resolve(rows if stale_first else rows[::-1], REMOTE)
    assert got["state"] == "live"
    assert [(c["address"], c["evidence"]) for c in got["candidates"]] == [(NEW, "record")]


def test_the_most_recently_seen_live_row_supplies_the_address() -> None:
    older = _far(OLD, FRESH - 20_000)
    for rows in ([older, _far(NEW, FRESH)], [_far(NEW, FRESH), older]):
        assert _resolve(rows, REMOTE)["candidates"][0]["address"] == NEW


@pytest.mark.parametrize("rows,reason", [
    ([_far(OLD, STALE)], "not seen recently on this box"),
    ([_far(OLD, None)], "never seen on this box"),
    ([], "never seen on this box"),
    ([_far(OLD, int(NOW * 1000) + 900_000)], "its last-seen stamp is 900s ahead of this box's clock; check both clocks"),
])
def test_a_live_remote_holder_with_no_live_row_is_unknown_and_named_never_vacant(rows, reason) -> None:
    got = _resolve(rows, REMOTE)
    assert got["state"] == "unknown"
    assert got["candidates"] == [{"name": "group-em-d1", "box": "machine-a", "address": "group-em-d1",
                                  "session_id": SID, "evidence": "record", "reason": reason}]


def test_an_unseen_remote_holder_carries_the_address_its_record_gives() -> None:
    assert _resolve([], {**REMOTE, "address": NEW})["candidates"][0]["address"] == NEW


def test_an_ended_row_for_the_holder_session_does_not_supply_the_address() -> None:
    rows = [_far(OLD, FRESH, status="ended"), _far(NEW, FRESH - 1000)]
    assert _resolve(rows, REMOTE)["candidates"][0]["address"] == NEW


def test_a_renamed_holder_is_reported_under_the_row_name_not_the_recorded_one() -> None:
    holder = {**REMOTE, "peer_name": "group-em-old"}
    got = _resolve([_far(NEW, FRESH, far="group-em-new")], holder)
    assert (got["candidates"][0]["name"], got["candidates"][0]["address"]) == ("group-em-new", NEW)


def test_a_remote_holder_with_only_a_stale_row_falls_to_a_fresh_roster_candidate() -> None:
    got = _resolve([_far(OLD, STALE), _far("group-em-9d.machine-a", FRESH, sid=SID2, far="group-em-9d")], REMOTE)
    assert [c["address"] for c in got["candidates"]] == ["group-em-9d.machine-a"]
    assert got["candidates"][0]["evidence"] == "roster-name"


def test_a_local_holder_with_no_live_row_uses_a_roster_candidate_before_its_recorded_name() -> None:
    holder = {"session_id": SID, "peer_name": "group-em-3a", "live": True, "box_id": "mini", "remote": False}
    got = _resolve([_local(status="ended"), _far("group-em-9d.machine-a", FRESH, sid=SID2, far="group-em-9d")], holder)
    assert [(c["address"], c["evidence"]) for c in got["candidates"]] == [("group-em-9d.machine-a", "roster-name")]
    bare = _resolve([_local(status="ended")], holder)
    assert [(c["address"], c["evidence"]) for c in bare["candidates"]] == [("group-em-3a", "record")]


def test_the_roster_prefers_the_most_recently_seen_row_for_one_session() -> None:
    for rows in ([_far(OLD, FRESH - 20_000), _far(NEW, FRESH)], [_far(NEW, FRESH), _far(OLD, FRESH - 20_000)]):
        got = _resolve(rows)
        assert [c["address"] for c in got["candidates"]] == [NEW]


def test_a_dead_record_does_not_answer() -> None:
    holder = {"session_id": SID, "peer_name": "group-em-3a", "live": False, "box_id": "mini", "remote": False}
    assert _resolve([], holder) == {"state": "vacant", "candidates": []}


def test_a_read_fault_says_unknown_never_vacant(monkeypatch) -> None:
    monkeypatch.setattr(gem_holder, "_read_holder", lambda: (None, True))
    assert gem_holder.resolve([], now=NOW) == {"state": "unknown", "candidates": []}
    got = gem_holder.resolve([_mirror()], now=NOW)
    assert got["state"] == "live" and got["candidates"][0]["evidence"] == "roster-name"


def test_a_clean_read_with_no_holder_is_vacant(monkeypatch) -> None:
    monkeypatch.setattr(gem_holder, "_read_holder", lambda: (None, False))
    assert gem_holder.resolve([], now=NOW)["state"] == "vacant"


def test_the_default_read_imports_the_engine_after_the_bootstrap(monkeypatch) -> None:
    calls = []

    class _Nomination:
        @staticmethod
        def fleet_holder():
            calls.append("read")
            return {"session_id": SID, "peer_name": "group-em-3a", "live": True, "box_id": "mini", "remote": False}

    import types

    group_em = types.ModuleType("coordinator_core.group_em")
    group_em.nomination = _Nomination
    monkeypatch.setitem(sys.modules, "coordinator_core.group_em", group_em)
    monkeypatch.setitem(sys.modules, "coordinator_core.group_em.nomination", _Nomination)
    got = gem_holder.resolve([], now=NOW)
    assert calls == ["read"]
    assert got["candidates"][0]["evidence"] == "record"
