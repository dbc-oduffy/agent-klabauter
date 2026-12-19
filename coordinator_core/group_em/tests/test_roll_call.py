import json
import threading
import time

import pytest

from coordinator_core.group_em import remote_roster, roll_call
from coordinator_core.session import peer_roster


def _row(sid, name="em", kind="claude", is_self=False, role="em"):
    return peer_roster.PeerRow(
        session_id=sid, address=None, name=name, ref=None, cwd="/x", status="idle",
        running_seconds=1.0, is_self=is_self, self_determination="resolved",
        messaging_available=True, kind=kind, pid=1, role=role,
    )


@pytest.fixture
def roster(monkeypatch):
    rows = []
    monkeypatch.setattr(peer_roster, "build_roster", lambda *a, **k: list(rows))
    return rows


def _snapshot(tmp_path, box_id, sessions, ok=True):
    remote_roster._write_snapshot(tmp_path, box_id, ok, sessions, time.time())


def _sess(sid, name):
    return {"session_id": sid, "name": name, "cwd": None, "status": "idle", "address": None}


def test_codex_prefix_matches_watch():
    from coordinator_core.group_em import watch

    assert roll_call.CODEX_MIRROR_PREFIX == watch._TRANSIENT_CODEX_PREFIX


def test_resolve_excludes_mirrors_transport_self_and_workers(roster, tmp_path):
    roster.extend([
        _row("aaaa-1", "alpha"),
        _row("peer-codex-123", "codex"),
        _row("peer-ssh-box-456", "ssh-box"),
        _row("me-1", "me", is_self=True),
        _row("caller-1", "caller"),
        _row("codex:run1", "codex-exec", kind="codex", role="worker_leg"),
        _row("nameless-1", None),
    ])
    _snapshot(tmp_path, "boxB", [_sess("bbbb-2", "beta"), _sess("peer-codex-9", "c"), _sess("peer-t-8", "t")])
    out = roll_call.resolve_addressees(
        "/x", "caller-1", snapshot_dir=str(tmp_path), local_id="boxA"
    )
    assert out["local"] == [
        {"session_id": "aaaa-1", "name": "alpha", "kind": "claude", "unimatrix_address": None},
    ]
    assert out["far"] == [{"key": "boxB:bbbb-2", "box_id": "boxB", "name": "beta"}]
    reasons = {e["key"]: e["reason"] for e in out["excluded"]}
    assert reasons == {
        "peer-codex-123": "codex_mirror",
        "peer-ssh-box-456": "unimatrix_transport",
        "me-1": "self",
        "caller-1": "self",
        "nameless-1": "no_name",
        "codex:run1": "worker_leg",
        "boxB:peer-codex-9": "codex_mirror",
        "boxB:peer-t-8": "unimatrix_transport",
    }


def _face(sid, name, box=None, address="UNSET", role="em", kind="claude"):
    row = _row(sid, name, kind=kind, role=role)
    return peer_roster.PeerRow(
        **{**row.__dict__, "box": box, "unimatrix_address": name if address == "UNSET" else address}
    )


@pytest.fixture
def local_box(monkeypatch):
    monkeypatch.setattr(peer_roster, "_local_box", lambda: "uni-home")


def test_row_on_another_unimatrix_box_is_far_with_its_address(roster, tmp_path, local_box):
    roster.extend([
        _face("sess-claude-1", "example-stats-repo", box="uni-home"),
        _face("sess-claude-2", "mini-em", box="uni-mini", address="mini-em.uni-mini"),
        _face("sess-claude-3", "gipsy-em", box="uni-gipsy", address="gipsy-em.uni-gipsy"),
    ])
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert [r["session_id"] for r in out["local"]] == ["sess-claude-1"]
    assert out["local"][0]["unimatrix_address"] == "example-stats-repo"
    assert out["far"] == [
        {
            "key": "uni-mini:sess-claude-2", "box_id": "uni-mini", "name": "mini-em",
            "session_id": "sess-claude-2", "unimatrix_address": "mini-em.uni-mini", "kind": "claude", "via": "unimatrix",
        },
        {
            "key": "uni-gipsy:sess-claude-3", "box_id": "uni-gipsy", "name": "gipsy-em",
            "session_id": "sess-claude-3", "unimatrix_address": "gipsy-em.uni-gipsy", "kind": "claude", "via": "unimatrix",
        },
    ]
    assert out["excluded"] == []


def test_d1_every_router_face_is_excluded_and_the_session_behind_it_is_addressed_once(roster, tmp_path, local_box):
    roster.extend([
        _face("sid-reach", "reach", box="uni-home"),
        _face("peer-claude-1", "reach", box="uni-home"),
        _face("peer-ssh-2", "ssh", box="uni-home", address=None),
        _face("peer-codex-3", "cdx", box="uni-home"),
        _face("sid-far", "far-em", box="uni-mini", address="far-em.uni-mini"),
        _face("peer-claude-4", "far-em", box="uni-mini", address="far-em.uni-mini"),
    ])
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert [r["session_id"] for r in out["local"]] == ["sid-reach"]
    assert [r["key"] for r in out["far"]] == ["uni-mini:sid-far"]
    assert {e["key"]: e["reason"] for e in out["excluded"]} == {
        "peer-claude-1": "unimatrix_transport",
        "peer-ssh-2": "unimatrix_transport",
        "peer-codex-3": "codex_mirror",
        "peer-claude-4": "unimatrix_transport",
    }


def test_a_far_boxs_peer_row_is_a_far_session_addressed_over_unimatrix(roster, tmp_path, local_box):
    # rc-pm-59623e2660cb: the four Gipsy Grok rows (peer-grok-*.gipsy-<router pid>) all landed in excluded.
    roster.extend([
        _face("peer-grok-rag.gipsy-648897", "grok-rag-gipsy.gipsy-lan", box="uni-gipsy",
              address="grok-rag-gipsy.gipsy-lan.uni-gipsy"),
        _face("peer-unimatrix-transport-ab-on-gipsy-1", "unimatrix-transport-ab-on-gipsy.gipsy-lan", box="uni-gipsy",
              address="unimatrix-transport-ab-on-gipsy.gipsy-lan.uni-gipsy"),
        _face("peer-claude-local.gipsy-1", "claude-local", box="uni-home"),
    ])
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert [r["key"] for r in out["far"]] == ["uni-gipsy:peer-grok-rag.gipsy-648897"]
    assert out["far"][0]["via"] == "unimatrix" and out["far"][0]["unimatrix_address"].endswith(".uni-gipsy")
    assert {e["key"]: e["reason"] for e in out["excluded"]} == {
        "peer-unimatrix-transport-ab-on-gipsy-1": "unimatrix_transport",
        "peer-claude-local.gipsy-1": "unimatrix_transport",
    }


def test_a_local_grok_with_only_a_peer_row_is_addressed(roster, tmp_path, local_box):
    roster.extend([_face("peer-grok-local.gipsy-1", "grok-local", box="uni-home", kind="grok")])
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert out["local"] == [{
        "session_id": "peer-grok-local.gipsy-1", "name": "grok-local", "kind": "grok",
        "unimatrix_address": "grok-local",
    }]
    assert out["excluded"] == [] and out["far"] == []


def test_a_local_grok_with_a_real_row_is_addressed_once(roster, tmp_path, local_box):
    roster.extend([
        _face("grok-sid-1", "grok-local", box="uni-home", kind="grok"),
        _face("peer-grok-local.gipsy-1", "grok-local", box="uni-home", kind="grok"),
    ])
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert [r["session_id"] for r in out["local"]] == ["grok-sid-1"]
    assert {e["key"]: e["reason"] for e in out["excluded"]} == {"peer-grok-local.gipsy-1": "unimatrix_transport"}


def test_a_local_grok_face_with_no_address_is_addressed(roster, tmp_path, local_box):
    # a face shared by several sessions carries no address
    roster.append(_face("peer-grok-x-1", "grok-x", box="uni-home", address=None, kind="grok"))
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert [r["session_id"] for r in out["local"]] == ["peer-grok-x-1"]


def test_local_transport_codex_and_claude_faces_and_grok_helpers_stay_excluded(roster, tmp_path, local_box):
    roster.extend([
        _face("peer-unimatrix-transport-a-1", "unimatrix-transport-a", box="uni-home", kind="grok"),
        _face("peer-codex-5", "cdx", box="uni-home", kind="grok"),
        _face("peer-claude-6", "cl", box="uni-home"),
        _face("peer-grok-leg-7", "grok-leg", box="uni-home", kind="grok", role="worker_leg"),
        _face("peer-grok-sub-8", "grok-sub", box="uni-home", kind="grok", role="subagent"),
    ])
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert out["local"] == []
    assert {e["key"]: e["reason"] for e in out["excluded"]} == {
        "peer-unimatrix-transport-a-1": "unimatrix_transport",
        "peer-codex-5": "codex_mirror",
        "peer-claude-6": "unimatrix_transport",
        "peer-grok-leg-7": "worker_leg",
        "peer-grok-sub-8": "subagent",
    }


def test_a_reply_under_the_face_rows_name_leaves_missing(tmp_path):
    local = [{"session_id": "peer-grok-local.gipsy-1", "name": "grok-local", "kind": "grok",
              "unimatrix_address": "grok-local"}]
    roll_call.open_roll_call("rc-1", {"local": local, "far": [], "excluded": []}, "ask", home=tmp_path)
    assert [m["key"] for m in roll_call.status("rc-1", tmp_path)["missing"]] == ["peer-grok-local.gipsy-1"]
    _upsert("rc-1", "grok-local", _REPLY, now=1010.0, home=tmp_path)
    assert roll_call.status("rc-1", tmp_path)["missing"] == []


def test_a_local_rows_ip_label_address_is_stripped_to_the_registered_name(roster, tmp_path, local_box):
    roster.append(_face("sid-d8", "agent-klabauter-d8", box="uni-home", address="agent-klabauter-d8.192-168-0-243"))
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert out["local"][0]["unimatrix_address"] == "agent-klabauter-d8"


def test_rows_sharing_one_unimatrix_address_are_addressed_once(roster, tmp_path, local_box):
    roster.extend([
        _face("sid-1", "dup", box="uni-home", address="dup"),
        _face("sid-9", "dup", box="uni-home", address="dup"),
        _face("sid-2", "far-dup", box="uni-mini", address="far-dup.uni-mini"),
        _face("sid-8", "far-dup", box="uni-mini", address="far-dup.uni-mini"),
    ])
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert [r["session_id"] for r in out["local"]] == ["sid-1"]
    assert [r["key"] for r in out["far"]] == ["uni-mini:sid-2"]
    assert {e["key"]: e["reason"] for e in out["excluded"]} == {
        "sid-9": "duplicate_address",
        "sid-8": "duplicate_address",
    }


def _publish(tmp_path, box_id, sessions, at):
    remote_roster._write_snapshot(tmp_path, box_id, False, sessions, at)


def test_d2_published_sessions_older_than_the_liveness_window_are_not_addressed(roster, tmp_path):
    now = time.time()
    _publish(tmp_path, "boxC", [_sess("cccc-3", "dead")], now - remote_roster.SNAPSHOT_TTL_S - 1)
    _publish(tmp_path, "boxD", [_sess("dddd-4", "alive")], now - 1)
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA", now=now)
    assert [r["key"] for r in out["far"]] == ["boxD:dddd-4"]
    assert out["silent_boxes"] == ["boxC"]


def test_d3_ip_and_box_suffixed_names_are_normalised_and_one_session_is_one_addressee(roster, tmp_path, local_box):
    roster.extend([
        _face("sid-2", "mini-em.uni-mini", box="uni-mini", address="mini-em.uni-mini"),
        _face("sid-3", "gipsy-em-10.0.0.7", box="uni-gipsy", address="gipsy-em.uni-gipsy"),
    ])
    _snapshot(tmp_path, "boxC", [_sess("cccc-3", "gamma-boxC"), _sess("cccc-3", "gamma-boxC")])
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert {r["key"]: r["name"] for r in out["far"]} == {
        "uni-mini:sid-2": "mini-em",
        "uni-gipsy:sid-3": "gipsy-em",
        "boxC:cccc-3": "gamma",
    }
    assert [e["reason"] for e in out["excluded"]] == ["duplicate_address"]


def test_normalise_name_keeps_plain_and_all_suffix_names():
    assert roll_call.normalise_name("alpha", ["boxA"]) == "alpha"
    assert roll_call.normalise_name("boxA", ["boxA"]) == "boxA"
    assert roll_call.normalise_name("em.192.168.1.5", []) == "em"


def test_snapshot_box_already_reached_by_unimatrix_rows_is_not_double_addressed(roster, tmp_path, local_box):
    roster.append(_face("sid-2", "mini-em", box="uni-mini", address="mini-em.uni-mini"))
    _snapshot(tmp_path, "uni-mini", [_sess("sid-2", "mini-em")])
    _snapshot(tmp_path, "boxC", [_sess("cccc-3", "gamma")])
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert sorted(r["key"] for r in out["far"]) == ["boxC:cccc-3", "uni-mini:sid-2"]


def test_every_live_session_on_four_boxes_is_addressed_or_excluded_with_a_reason(roster, tmp_path, local_box):
    roster.extend([
        _face("machine-a-claude", "machine-a-em", box="uni-home"),
        _face("machine-a-grok", "machine-a-grok", box="uni-home", address="machine-a-grok"),
        _face("mac-claude", "mac-em", box="mac", address="mac-em.mac"),
        _face("mac-codex", "mac-codex", box="mac", address="mac-codex.mac"),
    ])
    _register(tmp_path, "mac", tmp_path / "far" / "mac")
    _register(tmp_path, "gipsy", tmp_path / "far" / "gipsy")
    _register(tmp_path, "machine-b", tmp_path / "far" / "machine-b")
    _register(tmp_path, "ghostbox", tmp_path / "far" / "ghostbox")
    _snapshot(tmp_path, "mac", [
        _sess("mac-claude", "mac-em"),
        _sess("mac-grok", "mac-grok"),
        _sess("mac-name-dup", "mac-codex"),
    ])
    _snapshot(tmp_path, "gipsy", [
        _sess("gip-grok-1", "grok-example-stats-repo-gipsy"),
        _sess("gip-grok-2", "grok-example-retrieval-repo-gipsy"),
        _sess("peer-grok-77", "grok-face"),
        {**_sess("gip-leg", "leg"), "role": "worker_leg"},
        {**_sess("gip-anon", None)},
    ])
    _snapshot(tmp_path, "machine-b", [_sess("dp-codex", "codex-example-fleet"), _sess("dp-claude", "example-fleet-em")], ok=False)
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    addressed = {r["key"] for r in out["far"]} | {r["session_id"] for r in out["local"]}
    reasons = {e["key"]: e["reason"] for e in out["excluded"]}
    assert addressed == {
        "machine-a-claude", "machine-a-grok", "mac:mac-claude", "mac:mac-codex", "mac:mac-grok",
        "gipsy:gip-grok-1", "gipsy:gip-grok-2", "machine-b:dp-codex", "machine-b:dp-claude",
    }
    assert reasons == {
        "mac:mac-claude": "duplicate_address",
        "mac:mac-name-dup": "duplicate_address",
        "gipsy:peer-grok-77": "unimatrix_transport",
        "gipsy:gip-leg": "worker_leg",
        "gipsy:gip-anon": "no_name",
        "ghostbox": "box_silent",
    }
    assert out["silent_boxes"] == ["ghostbox"]
    live = (
        {"machine-a-claude", "machine-a-grok", "mac-claude", "mac-codex", "mac-grok", "mac-name-dup",
         "gip-grok-1", "gip-grok-2", "peer-grok-77", "gip-leg", "gip-anon", "dp-codex", "dp-claude"}
    )
    accounted = {k.split(":", 1)[-1] for k in addressed | set(reasons) if k != "ghostbox"}
    assert accounted == live
    assert {r["key"] for r in out["far"] if r["box_id"] == "machine-b"} == {"machine-b:dp-codex", "machine-b:dp-claude"}
    assert all(r.get("unreachable") for r in out["far"] if r["box_id"] == "machine-b")


def test_far_row_replied_by_bare_session_id_or_address_is_not_missing(tmp_path):
    addressees = {
        "local": [],
        "far": [{
            "key": "uni-mini:sid-2", "box_id": "uni-mini", "name": "mini-em",
            "session_id": "sid-2", "unimatrix_address": "mini-em.uni-mini", "via": "unimatrix",
        }],
        "excluded": [],
    }
    roll_call.open_roll_call("rc-1", addressees, "ask", now=1000.0, home=tmp_path)
    assert [m["key"] for m in roll_call.status("rc-1", tmp_path)["missing"]] == ["uni-mini:sid-2"]
    _upsert("rc-1", "sid-2", _REPLY, now=1010.0, home=tmp_path)
    assert roll_call.status("rc-1", tmp_path)["missing"] == []


def test_status_reports_stale_handed_off_row_as_not_picked_up(tmp_path):
    _open(tmp_path)
    roll_call.record_deliveries(
        "rc-1",
        {"aaaa-1": {"ok": True, "state": "handed-off"}, "boxB:bbbb-2": {"ok": True, "state": "confirmed"}},
        now=1000.0,
        home=tmp_path,
    )
    inside = roll_call.status("rc-1", tmp_path, now=1000.0 + roll_call.CLAUDE_PICKUP_WINDOW_S - 1)
    assert inside["undelivered"] == [{"key": "aaaa-1", "name": "alpha", "state": "handed-off", "reason": None}]
    past = roll_call.status("rc-1", tmp_path, now=1000.0 + roll_call.CLAUDE_PICKUP_WINDOW_S + 1)
    assert past["undelivered"] == [{"key": "aaaa-1", "name": "alpha", "state": "failed", "reason": "not_picked_up"}]
    _upsert("rc-1", "aaaa-1", _REPLY, now=1000.0 + roll_call.CLAUDE_PICKUP_WINDOW_S + 2, home=tmp_path)
    assert roll_call.status("rc-1", tmp_path, now=1000.0 + roll_call.CLAUDE_PICKUP_WINDOW_S + 3)["undelivered"] == []


def test_only_em_sessions_are_addressed_local_and_far(roster, tmp_path):
    roster.extend([
        _row("em-local", "em-local"),
        _row("agy-leg-1", "agy-leg", kind="agy", role="worker_leg"),
        _row("sub-1", "sub", role="subagent"),
    ])
    for box in ("boxB", "boxC"):
        _snapshot(tmp_path, box, [
            {**_sess(f"{box}-em", f"{box}-em"), "role": "em"},
            {**_sess(f"{box}-leg", f"{box}-leg"), "role": "worker_leg"},
            {**_sess(f"{box}-sub", f"{box}-sub"), "role": "subagent"},
            _sess(f"{box}-old", f"{box}-old"),
        ])
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert [r["session_id"] for r in out["local"]] == ["em-local"]
    assert sorted(r["key"] for r in out["far"]) == [
        "boxB:boxB-em", "boxB:boxB-old", "boxC:boxC-em", "boxC:boxC-old",
    ]
    reasons = {e["key"]: e["reason"] for e in out["excluded"]}
    assert reasons == {
        "agy-leg-1": "worker_leg",
        "sub-1": "subagent",
        "boxB:boxB-leg": "worker_leg",
        "boxB:boxB-sub": "subagent",
        "boxC:boxC-leg": "worker_leg",
        "boxC:boxC-sub": "subagent",
    }


def test_unreachable_box_sessions_are_addressees_flagged_unreachable(roster, tmp_path):
    _snapshot(tmp_path, "boxC", [_sess("cccc-3", "gamma")], ok=False)
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert out["far"] == [{"key": "boxC:cccc-3", "box_id": "boxC", "name": "gamma", "unreachable": True}]
    assert out["excluded"] == []


def _register(tmp_path, box_id, root):
    from coordinator_core.group_em import box_registry

    box_registry.register(root, {}, directory=tmp_path, box_id=box_id)


def test_registered_boxes_without_a_snapshot_are_listed_silent(roster, tmp_path):
    for box in ("boxB", "boxC"):
        _register(tmp_path, box, tmp_path / "far" / box)
    _snapshot(tmp_path, "boxB", [_sess("bbbb-2", "beta")])
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert [r["key"] for r in out["far"]] == ["boxB:bbbb-2"]
    assert out["silent_boxes"] == ["boxC"]


def test_registered_box_with_down_snapshot_falls_back_to_its_published_roster(roster, tmp_path):
    far_root = tmp_path / "far" / "boxD"
    _register(tmp_path, "boxD", far_root)
    _snapshot(tmp_path, "boxD", [], ok=False)
    remote_roster._write_snapshot(
        far_root / "state" / "group-em", "boxD", True, [_sess("dddd-4", "delta")], time.time()
    )
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert out["far"] == [{"key": "boxD:dddd-4", "box_id": "boxD", "name": "delta", "unreachable": True}]
    assert out["silent_boxes"] == []


def test_registry_row_naming_this_box_is_not_far(roster, tmp_path):
    _register(tmp_path, "BoxA-lan", tmp_path / "far" / "a")
    _snapshot(tmp_path, "BoxA-lan", [_sess("self-1", "me")])
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxa")
    assert out["far"] == [] and out["silent_boxes"] == []


def test_registry_row_rooted_at_this_settings_home_is_not_far(roster, tmp_path, monkeypatch):
    from coordinator_core.group_em import box_registry

    home = tmp_path / "home"
    monkeypatch.setattr(roll_call, "settings_home", lambda: home)
    monkeypatch.setattr(box_registry, "local_box_id", lambda *a, **k: "box-own")
    _register(home / "state" / "group-em", "machine-a", home)
    _register(home / "state" / "group-em", "Mac-mini", tmp_path / "mac")
    out = roll_call.resolve_addressees("/x", None)
    assert out["far"] == []
    assert out["silent_boxes"] == ["Mac-mini"]


def test_dead_pid_local_row_is_not_an_addressee(tmp_path, monkeypatch):
    from coordinator_core.session import harness_registry as hr

    def rec(name, pid):
        return hr.RegistryRecord(
            pid=pid, start_epoch=1000.0, cwd="/x", name=name,
            messaging_socket_path=None, status=None,
        )

    snap = {"live-sid": rec("live", 111), "dead-sid": rec("ghost", 222)}
    monkeypatch.setattr(hr, "snapshot", lambda: snap)
    monkeypatch.setattr(hr, "self_record", lambda: None)
    monkeypatch.setattr(peer_roster, "_process_alive", lambda pid, start_epoch: pid == 111)
    out = roll_call.resolve_addressees("/x", None, snapshot_dir=str(tmp_path), local_id="boxA")
    assert [r["session_id"] for r in out["local"]] == ["live-sid"]


def test_render_ask_carries_origin_box():
    assert "origin_box" not in roll_call.render_ask("rc-1")
    text = roll_call.render_ask("rc-1", origin_box="boxA")
    assert "origin_box" in text and "boxA" in text


def test_render_ask_names_every_required_part():
    text = roll_call.render_ask("rc-1", note="hurry")
    low = text.lower()
    assert "rc-1" in text
    for word in ("up to date", "tasks", "goals", "tbd", "eta", "blocked_on", "activity",
                 "priority_goal_id", *roll_call.GOAL_FIELDS):
        assert word in low
    assert "hurry" in text
    assert "hurry" not in roll_call.render_ask("rc-1")


def _step1(text):
    return next(ln for ln in text.splitlines() if ln.startswith("1. "))


def test_step_one_updates_the_task_list_and_an_empty_one_is_not_done():
    line = _step1(roll_call.render_ask("rc-1"))
    assert "TaskCreate" in line and "TaskUpdate" in line
    assert "empty list is not done while live work exists" in line
    assert "prune" not in line.lower()


def test_step_one_names_each_harness_own_tool_and_no_other():
    asks = {k: _step1(roll_call.localize_ask(roll_call.render_ask("rc-1"), k)) for k in
            ("claude", "codex", "grok", "mistral", "agy", None)}
    assert "update_plan" in asks["codex"] and "TaskCreate" not in asks["codex"]
    assert "todo_write" in asks["grok"] and "TaskCreate" not in asks["grok"]
    assert "todo" in asks["mistral"] and "TaskCreate" not in asks["mistral"]
    for kind in ("agy", None):
        assert "no task-list tool" in asks[kind] and "activity" in asks[kind]
        assert not any(t in asks[kind] for t in ("TaskCreate", "update_plan", "todo_write"))


def test_localize_changes_only_step_one():
    base = roll_call.render_ask("rc-1", origin_box="boxA", note="n")
    out = roll_call.localize_ask(base, "codex")
    assert [a for a, b in zip(base.splitlines(), out.splitlines()) if a != b] == [_step1(base)]
    assert len(base.splitlines()) == len(out.splitlines())


def test_far_unimatrix_row_carries_its_kind(roster, tmp_path, local_box):
    row = _face("g-1", "grok-em", box="uni-far", address="grok-em.uni-far")
    roster.append(peer_roster.PeerRow(**{**row.__dict__, "kind": "grok"}))
    out = roll_call.resolve_addressees("/x", "caller", snapshot_dir=str(tmp_path), local_id="boxA")
    assert [r.get("kind") for r in out["far"]] == ["grok"]


def test_render_ask_has_no_loop_step_and_steps_run_1_to_4():
    text = roll_call.render_ask("rc-1", origin_box="boxA", note="n")
    assert "/loop" not in text
    steps = [ln[0] for ln in text.splitlines() if ln[:3] in ("1. ", "2. ", "3. ", "4. ", "5. ")]
    assert steps == ["1", "2", "3", "4"]


def test_record_path_under_home_and_unsafe_id(tmp_path):
    assert roll_call.record_path("rc-1", tmp_path) == tmp_path / "roll-call" / "rc-1.json"
    for bad in ("../x", "a/b", "", "a b"):
        with pytest.raises(ValueError):
            roll_call.record_path(bad, tmp_path)


def test_record_path_defaults_to_resolved_home(monkeypatch, tmp_path):
    from coordinator_core.group_em import gem_home

    monkeypatch.setattr(gem_home, "resolve_home", lambda: tmp_path)
    assert roll_call.record_path("rc-1") == tmp_path / "roll-call" / "rc-1.json"


def _open(tmp_path, now=1000.0, deadline_minutes=None):
    addressees = {
        "local": [{"session_id": "aaaa-1", "name": "alpha"}],
        "far": [{"key": "boxB:bbbb-2", "box_id": "boxB", "name": "beta"}],
        "excluded": [],
    }
    return roll_call.open_roll_call("rc-1", addressees, "ask", deadline_minutes, now=now, home=tmp_path)


def _goal(**over):
    goal = {
        "goal_id": "g1", "target": "p95 < 200ms", "measured_now": "310ms", "gap": "110ms",
        "next_lever": "cache roster", "expected_gain": "-90ms", "owner": "alpha",
        "eta": "2026-12-01",
    }
    goal.update(over)
    return goal


_REPLY = [_goal()]


def _upsert(*args, **kwargs):
    kwargs.setdefault("priority_goal_id", "g1")
    return roll_call.upsert_reply(*args, **kwargs)


def test_open_writes_record_and_is_idempotent(tmp_path):
    rec = _open(tmp_path)
    assert rec["deadline"] == 1000.0 + 60 * 60
    assert roll_call.record_path("rc-1", tmp_path).is_file()
    again = roll_call.open_roll_call("rc-1", {"local": []}, "other", now=5000.0, home=tmp_path)
    assert again["text"] == "ask" and again["created"] == 1000.0


def test_open_once_reports_created_only_for_the_writer(tmp_path):
    first, created_first = roll_call.open_roll_call_once(
        "rc-1", {"local": []}, "ask", now=1000.0, home=tmp_path
    )
    second, created_second = roll_call.open_roll_call_once(
        "rc-1", {"local": []}, "other", now=5000.0, home=tmp_path
    )
    assert created_first is True and created_second is False
    assert second["text"] == first["text"] == "ask"


def test_deadline_minutes_is_honoured(tmp_path):
    assert _open(tmp_path, deadline_minutes=5)["deadline"] == 1000.0 + 300


def test_identical_reply_is_a_noop(tmp_path):
    _open(tmp_path)
    first = _upsert("rc-1", "aaaa-1", _REPLY, now=1010.0, home=tmp_path)
    second = _upsert("rc-1", "aaaa-1", _REPLY, now=1020.0, home=tmp_path)
    assert first["result"] == "stored" and second["result"] == "unchanged"
    replies = roll_call.load_record("rc-1", tmp_path)["replies"]
    assert list(replies) == ["aaaa-1"]
    assert replies["aaaa-1"]["checkin"]["received_at"] == 1010.0


def test_reply_stamps_origin_box_and_forwarded_by_only_when_given(tmp_path):
    _open(tmp_path)
    _upsert("rc-1", "boxB:bbbb-2", _REPLY, home=tmp_path, origin_box="boxA", forwarded_by="boxB")
    _upsert("rc-1", "aaaa-1", _REPLY, home=tmp_path)
    replies = roll_call.load_record("rc-1", tmp_path)["replies"]
    assert replies["boxB:bbbb-2"]["checkin"]["origin_box"] == "boxA"
    assert replies["boxB:bbbb-2"]["checkin"]["forwarded_by"] == "boxB"
    assert "origin_box" not in replies["aaaa-1"]["checkin"]
    assert "forwarded_by" not in replies["aaaa-1"]["checkin"]


def test_changed_reply_replaces(tmp_path):
    _open(tmp_path)
    _upsert("rc-1", "aaaa-1", _REPLY, now=1010.0, home=tmp_path)
    out = _upsert(
        "rc-1", "aaaa-1", [_goal(measured_now="250ms")], now=1020.0, home=tmp_path
    )
    assert out["result"] == "stored"
    got = roll_call.load_record("rc-1", tmp_path)["replies"]["aaaa-1"]["checkin"]
    assert got["goals"][0]["measured_now"] == "250ms" and got["received_at"] == 1020.0


def test_late_reply_is_flagged_and_on_time_is_not(tmp_path):
    _open(tmp_path)
    on_time = _upsert("rc-1", "aaaa-1", _REPLY, now=1000.0 + 3600, home=tmp_path)
    late = _upsert("rc-1", "boxB:bbbb-2", _REPLY, now=1000.0 + 3601, home=tmp_path)
    assert on_time["late"] is False and late["late"] is True
    replies = roll_call.load_record("rc-1", tmp_path)["replies"]
    assert replies["aaaa-1"]["checkin"]["late"] is False
    assert replies["boxB:bbbb-2"]["checkin"]["late"] is True


def test_unknown_roll_call_is_refused_not_created(tmp_path):
    assert _upsert("rc-9", "s", _REPLY, home=tmp_path) == {
        "ok": False, "reason": "unknown_roll_call"
    }
    assert not roll_call.record_path("rc-9", tmp_path).exists()
    assert roll_call.status("rc-9", tmp_path)["ok"] is False


def test_concurrent_replies_all_survive(tmp_path):
    _open(tmp_path)
    keys = [f"s{i}" for i in range(8)]
    errors = []

    def go(k):
        try:
            _upsert("rc-1", k, [_goal(goal_id=k)], priority_goal_id=k, now=1001.0, home=tmp_path)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=go, args=(k,)) for k in keys]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert sorted(roll_call.load_record("rc-1", tmp_path)["replies"]) == sorted(keys)


def test_status_lists_missing_and_replied(tmp_path):
    _open(tmp_path)
    before = roll_call.status("rc-1", tmp_path)
    assert {m["key"] for m in before["missing"]} == {"aaaa-1", "boxB:bbbb-2"}
    _upsert("rc-1", "aaaa-1", _REPLY, now=1010.0, home=tmp_path)
    after = roll_call.status("rc-1", tmp_path)
    assert after["missing"] == [{"key": "boxB:bbbb-2", "name": "beta"}]
    assert after["replied"] == ["aaaa-1"]
    assert after["deliveries"] == {}


def test_reply_by_name_counts_as_replied(tmp_path):
    _open(tmp_path)
    _upsert("rc-1", "alpha", _REPLY, now=1010.0, home=tmp_path)
    assert [m["key"] for m in roll_call.status("rc-1", tmp_path)["missing"]] == ["boxB:bbbb-2"]


def test_record_deliveries_merges_and_survives_replies(tmp_path):
    _open(tmp_path)
    _upsert("rc-1", "aaaa-1", _REPLY, now=1010.0, home=tmp_path)
    roll_call.record_deliveries(
        "rc-1", {"boxB:bbbb-2": {"ok": False, "reason": "unknown_box"}}, now=1011.0, home=tmp_path
    )
    st = roll_call.status("rc-1", tmp_path)
    assert st["deliveries"]["boxB:bbbb-2"] == {"ok": False, "reason": "unknown_box", "state": "failed", "at": 1011.0}
    assert st["replied"] == ["aaaa-1"]


def test_record_deliveries_persists_explicit_state_and_defaults_it(tmp_path):
    _open(tmp_path)
    roll_call.record_deliveries(
        "rc-1",
        {"aaaa-1": {"ok": True}, "boxB:bbbb-2": {"ok": True, "state": "queued"}},
        now=1011.0,
        home=tmp_path,
    )
    deliveries = roll_call.status("rc-1", tmp_path)["deliveries"]
    assert deliveries["aaaa-1"]["state"] == "confirmed"
    assert deliveries["boxB:bbbb-2"]["state"] == "queued"


def test_status_undelivered_lists_unconfirmed_addressees_without_a_reply(tmp_path):
    _open(tmp_path)
    st = roll_call.status("rc-1", tmp_path)
    assert {u["key"]: u["state"] for u in st["undelivered"]} == {"aaaa-1": "unsent", "boxB:bbbb-2": "unsent"}
    roll_call.record_deliveries(
        "rc-1",
        {"aaaa-1": {"ok": True}, "boxB:bbbb-2": {"ok": False, "reason": "no_route"}},
        now=1011.0,
        home=tmp_path,
    )
    assert roll_call.status("rc-1", tmp_path)["undelivered"] == [
        {"key": "boxB:bbbb-2", "name": "beta", "state": "failed", "reason": "no_route"}
    ]
    _upsert("rc-1", "boxB:bbbb-2", _REPLY, now=1012.0, home=tmp_path)
    assert roll_call.status("rc-1", tmp_path)["undelivered"] == []


def _refusals(goals):
    return {(r["goal_id"], r["field"], r["reason"]) for r in roll_call.validate_reply(goals)}


def test_validate_accepts_a_complete_goal_and_blocked_on():
    assert roll_call.validate_reply([_goal()]) == []
    blocked = {"what": "review", "owner": "bob", "date": "2026-12-02"}
    assert roll_call.validate_reply([_goal(blocked_on=blocked)]) == []


@pytest.mark.parametrize("field", roll_call.GOAL_FIELDS)
def test_validate_refuses_each_missing_or_empty_field(field):
    for bad in (None, "", "   "):
        got = _refusals([_goal(**{field: bad})])
        assert got == {(("g1" if field != "goal_id" else None), field, "missing")}
    absent = _goal()
    del absent[field]
    assert [r["field"] for r in roll_call.validate_reply([absent])] == [field]


def test_validate_refuses_tbd_in_any_field_case_insensitively():
    for field in roll_call.GOAL_FIELDS[1:7]:
        assert _refusals([_goal(**{field: "tBd"})]) == {("g1", field, "tbd")}
    assert _refusals([_goal(eta="TBD")]) == {("g1", "eta", "tbd")}
    assert _refusals([_goal(gap="TBD next week")]) == {("g1", "gap", "tbd")}
    assert roll_call.validate_reply([_goal(gap="a tbdx widget")]) == []


def test_validate_eta_must_be_an_iso_date():
    for bad in ("next week", "2026-13-01", "2026-12-1", "20261201", "2026-12-01T10:00"):
        assert _refusals([_goal(eta=bad)]) == {("g1", "eta", "not_iso_date")}, bad
    assert _refusals([_goal(eta=None)]) == {("g1", "eta", "missing")}


def test_validate_blocked_on_needs_owner_and_iso_date():
    got = _refusals([_goal(blocked_on={"what": "review"})])
    assert got == {
        ("g1", "blocked_on.owner", "missing"),
        ("g1", "blocked_on.date", "missing"),
    }
    got = _refusals([_goal(blocked_on={"what": "x", "owner": "TBD", "date": "soon"})])
    assert got == {("g1", "blocked_on.owner", "tbd"), ("g1", "blocked_on.date", "not_iso_date")}
    assert _refusals([_goal(blocked_on="review")]) == {("g1", "blocked_on", "not_an_object")}


def test_validate_names_every_problem_across_goals():
    got = _refusals([_goal(), _goal(goal_id="g2", owner="", eta="TBD"), _goal(goal_id="g1")])
    assert got == {
        ("g2", "owner", "missing"),
        ("g2", "eta", "tbd"),
        ("g1", "goal_id", "duplicate_goal_id"),
    }


def test_validate_refuses_no_goals_and_non_objects():
    for bad in (None, [], "goals", {"goal_id": "g1"}):
        assert _refusals(bad) == {(None, "goals", "missing")}
    assert _refusals(["x"]) == {(None, "goals", "not_an_object")}


def test_refused_reply_stores_and_logs_nothing(tmp_path):
    _open(tmp_path)
    path = roll_call.record_path("rc-1", tmp_path)
    before = path.read_bytes()
    with pytest.raises(roll_call.RollCallReplyRefused) as err:
        _upsert(
            "rc-1", "aaaa-1", [_goal(eta="TBD")], activity={"done": "x"}, home=tmp_path
        )
    assert err.value.as_dict() == {
        "roll_call_id": "rc-1",
        "session_key": "aaaa-1",
        "refusals": [{"goal_id": "g1", "field": "eta", "reason": "tbd"}],
    }
    assert path.read_bytes() == before
    assert not roll_call.log_path("rc-1", tmp_path).exists()


def test_activity_lands_in_log_only(tmp_path):
    _open(tmp_path)
    act = {"done": "shipped X", "next": "ship Y"}
    _upsert("rc-1", "aaaa-1", _REPLY, activity=act, now=1010.0, home=tmp_path)
    lines = roll_call.log_path("rc-1", tmp_path).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["session_key"] == "aaaa-1" and entry["activity"] == act
    assert "shipped X" not in roll_call.record_path("rc-1", tmp_path).read_text(encoding="utf-8")
    assert "shipped X" not in json.dumps(roll_call.status("rc-1", tmp_path))
    _upsert("rc-1", "aaaa-1", _REPLY, activity=act, now=1020.0, home=tmp_path)
    assert len(roll_call.log_path("rc-1", tmp_path).read_text(encoding="utf-8").splitlines()) == 1


def test_status_brief_is_one_row_per_goal_without_activity(tmp_path):
    _open(tmp_path)
    blocked = {"what": "review", "owner": "bob", "date": "2026-12-02"}
    _upsert(
        "rc-1", "aaaa-1", [_goal(), _goal(goal_id="g2", blocked_on=blocked)],
        activity={"done": "d"}, now=1010.0, home=tmp_path,
    )
    st = roll_call.status("rc-1", tmp_path)
    assert [g["goal_id"] for g in st["goals"]] == ["g1", "g2"]
    row = st["goals"][0]
    assert {"goal_id", "owner", "target", "measured_now", "gap", "next_lever", "expected_gain",
            "eta", "blocked_on"} <= set(row)
    assert row["blocked_on"] is None and st["goals"][1]["blocked_on"] == blocked
    assert "activity" not in json.dumps(st)


def test_priority_goal_is_required_and_must_name_a_reply_goal(tmp_path):
    _open(tmp_path)
    path = roll_call.record_path("rc-1", tmp_path)
    before = path.read_bytes()
    for bad, reason in ((None, "missing"), ("", "missing"), ("  ", "missing"), ("g9", "not_a_reply_goal")):
        with pytest.raises(roll_call.RollCallReplyRefused) as err:
            roll_call.upsert_reply(
                "rc-1", "aaaa-1", _REPLY, priority_goal_id=bad, home=tmp_path
            )
        assert err.value.refusals == [
            {"goal_id": None, "field": "priority_goal_id", "reason": reason}
        ]
    with pytest.raises(roll_call.RollCallReplyRefused):
        roll_call.upsert_reply("rc-1", "aaaa-1", _REPLY, home=tmp_path)
    assert path.read_bytes() == before


def test_priority_refusal_joins_goal_refusals(tmp_path):
    _open(tmp_path)
    with pytest.raises(roll_call.RollCallReplyRefused) as err:
        roll_call.upsert_reply(
            "rc-1", "aaaa-1", [_goal(eta="TBD")], priority_goal_id="g9", home=tmp_path
        )
    assert {(r["field"], r["reason"]) for r in err.value.refusals} == {
        ("eta", "tbd"), ("priority_goal_id", "not_a_reply_goal"),
    }


def test_status_marks_the_priority_goal_and_a_changed_priority_replaces(tmp_path):
    _open(tmp_path)
    goals = [_goal(), _goal(goal_id="g2")]
    assert _upsert("rc-1", "aaaa-1", goals, priority_goal_id="g2", now=1010.0, home=tmp_path)[
        "result"
    ] == "stored"
    rows = {g["goal_id"]: g["priority"] for g in roll_call.status("rc-1", tmp_path)["goals"]}
    assert rows == {"g1": False, "g2": True}
    same = _upsert("rc-1", "aaaa-1", goals, priority_goal_id="g2", now=1020.0, home=tmp_path)
    assert same["result"] == "unchanged"
    moved = _upsert("rc-1", "aaaa-1", goals, priority_goal_id="g1", now=1030.0, home=tmp_path)
    assert moved["result"] == "stored"
    rows = {g["goal_id"]: g["priority"] for g in roll_call.status("rc-1", tmp_path)["goals"]}
    assert rows == {"g1": True, "g2": False}


def test_status_never_writes(tmp_path):
    _open(tmp_path)
    path = roll_call.record_path("rc-1", tmp_path)
    before = path.read_bytes()
    roll_call.status("rc-1", tmp_path)
    assert path.read_bytes() == before


def _report(**over):
    report = {
        "goal": "ship roll call", "slice_evidence": "C0 green", "remaining_distance": "3 rows",
        "next_action": "start C1", "blocker_owner": "none", "pause_changed": "nothing",
    }
    report.update(over)
    return report


def test_open_sets_per_phase_deadlines_and_scout_default_is_double(tmp_path):
    rec = _open(tmp_path, deadline_minutes=5)
    assert rec["deadline"] == rec["deadlines"]["checkin"] == 1000.0 + 300
    assert rec["deadlines"]["scout"] == 1000.0 + 600
    other = roll_call.open_roll_call(
        "rc-2", {"local": []}, "ask", 5, now=1000.0, home=tmp_path, scout_deadline_minutes=7
    )
    assert other["deadlines"]["scout"] == 1000.0 + 420


def test_checkin_then_scout_from_one_key_are_both_stored(tmp_path):
    _open(tmp_path)
    assert _upsert("rc-1", "aaaa-1", _REPLY, now=1010.0, home=tmp_path)["result"] == "stored"
    out = roll_call.upsert_reply(
        "rc-1", "aaaa-1", None, now=1020.0, home=tmp_path, phase="scout", report=_report()
    )
    assert out["result"] == "stored"
    slots = roll_call.load_record("rc-1", tmp_path)["replies"]["aaaa-1"]
    assert slots["checkin"]["goals"][0]["goal_id"] == "g1" and slots["checkin"]["received_at"] == 1010.0
    assert slots["scout"]["report"] == _report() and slots["scout"]["received_at"] == 1020.0


def test_repeat_of_either_phase_is_unchanged_and_default_phase_is_checkin(tmp_path):
    _open(tmp_path)
    _upsert("rc-1", "aaaa-1", _REPLY, now=1010.0, home=tmp_path)
    scout = dict(phase="scout", report=_report(), home=tmp_path)
    roll_call.upsert_reply("rc-1", "aaaa-1", None, now=1020.0, **scout)
    assert _upsert("rc-1", "aaaa-1", _REPLY, now=1030.0, home=tmp_path)["result"] == "unchanged"
    assert roll_call.upsert_reply("rc-1", "aaaa-1", None, now=1040.0, **scout)["result"] == "unchanged"
    changed = dict(scout, report=_report(next_action="start C2"))
    assert roll_call.upsert_reply("rc-1", "aaaa-1", None, now=1050.0, **changed)["result"] == "stored"


def test_report_only_scout_reply_is_not_refused_as_missing(tmp_path):
    _open(tmp_path)
    out = roll_call.upsert_reply(
        "rc-1", "aaaa-1", None, home=tmp_path, phase="scout", report=_report()
    )
    assert out["ok"] is True
    with pytest.raises(roll_call.RollCallReplyRefused) as err:
        roll_call.upsert_reply("rc-1", "aaaa-1", None, home=tmp_path, phase="scout")
    assert err.value.refusals == [{"goal_id": None, "field": "reply", "reason": "missing"}]


def test_report_is_all_or_refused_and_stores_nothing(tmp_path):
    _open(tmp_path)
    bad = _report(next_action="TBD", pause_changed=" ")
    del bad["goal"]
    with pytest.raises(roll_call.RollCallReplyRefused) as err:
        roll_call.upsert_reply("rc-1", "aaaa-1", None, home=tmp_path, phase="scout", report=bad)
    assert {(r["field"], r["reason"]) for r in err.value.refusals} == {
        ("report.goal", "missing"), ("report.next_action", "tbd"), ("report.pause_changed", "missing"),
    }
    with pytest.raises(roll_call.RollCallReplyRefused):
        roll_call.upsert_reply("rc-1", "aaaa-1", None, home=tmp_path, phase="scout", report="text")
    assert roll_call.load_record("rc-1", tmp_path)["replies"] == {}


def test_unknown_phase_is_a_value_error(tmp_path):
    _open(tmp_path)
    with pytest.raises(ValueError):
        _upsert("rc-1", "aaaa-1", _REPLY, home=tmp_path, phase="later")


def test_late_is_judged_against_that_phases_deadline(tmp_path):
    _open(tmp_path, deadline_minutes=1)
    at = 1000.0 + 90
    assert _upsert("rc-1", "aaaa-1", _REPLY, now=at, home=tmp_path)["late"] is True
    scout = roll_call.upsert_reply(
        "rc-1", "aaaa-1", None, now=at, home=tmp_path, phase="scout", report=_report()
    )
    assert scout["late"] is False
    late_scout = roll_call.upsert_reply(
        "rc-1", "boxB:bbbb-2", None, now=1000.0 + 121, home=tmp_path, phase="scout", report=_report()
    )
    assert late_scout["late"] is True


def test_status_phases_list_replied_missing_and_late_per_phase(tmp_path):
    _open(tmp_path, deadline_minutes=1)
    _upsert("rc-1", "aaaa-1", _REPLY, now=1090.0, home=tmp_path)
    roll_call.upsert_reply(
        "rc-1", "boxB:bbbb-2", None, now=1121.0, home=tmp_path, phase="scout", report=_report()
    )
    phases = roll_call.status("rc-1", tmp_path)["phases"]
    assert set(phases) == {"checkin", "scout"}
    assert phases["checkin"]["replied"] == ["aaaa-1"] and phases["checkin"]["late"] == ["aaaa-1"]
    assert phases["checkin"]["missing"] == [{"key": "boxB:bbbb-2", "name": "beta"}]
    assert phases["scout"]["replied"] == ["boxB:bbbb-2"] and phases["scout"]["late"] == ["boxB:bbbb-2"]
    assert phases["scout"]["missing"] == [{"key": "aaaa-1", "name": "alpha"}]
    assert phases["scout"]["deadline"] == 1000.0 + 120


def test_v1_record_reads_as_checkin(tmp_path):
    from coordinator_core.group_em import atomic_record

    _open(tmp_path)
    path = roll_call.record_path("rc-1", tmp_path)
    record = roll_call.load_record("rc-1", tmp_path)
    del record["deadlines"]
    record["replies"] = {"aaaa-1": {"goals": [], "jobs": [], "received_at": 1010.0, "late": False}}
    atomic_record.write_json_atomic(path, record)
    out = roll_call.status("rc-1", tmp_path)
    assert out["replied"] == ["aaaa-1"]
    assert out["phases"]["checkin"]["replied"] == ["aaaa-1"]
    assert out["phases"]["scout"]["replied"] == []
    roll_call.upsert_reply(
        "rc-1", "aaaa-1", None, now=1020.0, home=tmp_path, phase="scout", report=_report()
    )
    slots = roll_call.load_record("rc-1", tmp_path)["replies"]["aaaa-1"]
    assert slots["checkin"]["received_at"] == 1010.0 and "scout" in slots


def test_render_ask_names_both_phases_and_report_fields():
    ask = roll_call.render_ask("rc-1")
    assert "phase=checkin" in ask and "phase=scout" in ask
    assert all(f in ask for f in roll_call.REPORT_FIELDS)


def _orphan(tmp_path, rc="rc-o", key="box-65fdb5b0:s1", **kw):
    kw.setdefault("origin_box", "machine-a")
    kw.setdefault("forwarded_by", "box-65fdb5b0")
    return _upsert(rc, key, _REPLY, home=tmp_path, create_if_missing=True, **kw)


def test_is_orphan_is_true_only_for_a_dict_marked_orphan(tmp_path):
    _orphan(tmp_path)
    assert roll_call.is_orphan(roll_call.load_record("rc-o", tmp_path)) is True
    assert roll_call.is_orphan({"orphan": False}) is False
    assert roll_call.is_orphan({}) is False
    assert roll_call.is_orphan(None) is False
    assert roll_call.is_orphan(["orphan"]) is False


def test_held_replies_lists_unsettled_orphan_entries_oldest_first_and_skips_junk(tmp_path):
    _open(tmp_path)
    _upsert("rc-1", "aaaa-1", _REPLY, now=1.0, home=tmp_path)
    _orphan(tmp_path, rc="rc-o", key="boxB:s2", now=30.0)
    _orphan(tmp_path, rc="rc-p", key="boxB:s1", now=10.0, phase="scout")
    (tmp_path / "roll-call" / "rc-bad.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "roll-call" / "rc-list.json").write_text("[1]", encoding="utf-8")
    held = roll_call.held_replies(tmp_path)
    assert [(h["roll_call_id"], h["session_key"], h["phase"], h["origin_box"]) for h in held] == [
        ("rc-p", "boxB:s1", "scout", "machine-a"), ("rc-o", "boxB:s2", "checkin", "machine-a"),
    ]
    assert held[0]["entry"]["received_at"] == 10.0
    assert roll_call.held_replies(tmp_path / "missing") == []


def test_settle_held_stamps_forwarded_and_drops_it_from_held(tmp_path):
    _orphan(tmp_path, now=10.0)
    assert roll_call.settle_held("rc-o", "box-65fdb5b0:s1", "checkin", now=50.0, home=tmp_path) is True
    entry = roll_call.load_record("rc-o", tmp_path)["replies"]["box-65fdb5b0:s1"]["checkin"]
    assert entry["forwarded_at"] == 50.0 and "forward_refused" not in entry
    assert roll_call.held_replies(tmp_path) == []


def test_settle_held_refused_stamps_reason_and_unmatched_phase_is_false(tmp_path):
    _orphan(tmp_path, now=10.0)
    assert roll_call.settle_held("rc-o", "box-65fdb5b0:s1", "scout", home=tmp_path) is False
    assert roll_call.settle_held("rc-o", "box-65fdb5b0:s1", "checkin", refused="not_an_addressee", home=tmp_path)
    entry = roll_call.load_record("rc-o", tmp_path)["replies"]["box-65fdb5b0:s1"]["checkin"]
    assert entry["forward_refused"] == "not_an_addressee" and "forwarded_at" not in entry
    assert roll_call.held_replies(tmp_path) == []


def test_settle_held_leaves_a_replaced_entry_and_a_non_orphan_record_alone(tmp_path):
    _orphan(tmp_path, now=10.0)
    assert roll_call.settle_held("rc-o", "box-65fdb5b0:s1", "checkin", received_at=9.0, home=tmp_path) is False
    entry = roll_call.load_record("rc-o", tmp_path)["replies"]["box-65fdb5b0:s1"]["checkin"]
    assert "forwarded_at" not in entry
    assert roll_call.settle_held("rc-o", "box-65fdb5b0:s1", "checkin", received_at=10.0, home=tmp_path) is True
    _open(tmp_path)
    _upsert("rc-1", "aaaa-1", _REPLY, now=1.0, home=tmp_path)
    assert roll_call.settle_held("rc-1", "aaaa-1", "checkin", home=tmp_path) is False
    assert roll_call.settle_held("rc-none", "aaaa-1", "checkin", home=tmp_path) is False


def test_settle_held_matches_by_session_id_across_key_forms(tmp_path):
    _orphan(tmp_path, key="box-65fdb5b0:s1", now=10.0)
    _orphan(tmp_path, key="s1", now=20.0)
    _orphan(tmp_path, key="box-65fdb5b0:s2", now=30.0)
    assert roll_call.settle_held("rc-o", "s1", "checkin", received_at=20.0, home=tmp_path) is True
    assert [h["session_key"] for h in roll_call.held_replies(tmp_path)] == ["box-65fdb5b0:s1", "box-65fdb5b0:s2"]
    assert roll_call.settle_held("rc-o", "box-65fdb5b0:s1", "checkin", home=tmp_path) is True
    assert [h["session_key"] for h in roll_call.held_replies(tmp_path)] == ["box-65fdb5b0:s2"]


def test_unchanged_repeat_clears_forward_refused_and_keeps_forwarded_at(tmp_path):
    _orphan(tmp_path, now=10.0)
    roll_call.settle_held("rc-o", "box-65fdb5b0:s1", "checkin", refused="no", home=tmp_path)
    out = _upsert("rc-o", "box-65fdb5b0:s1", _REPLY, now=20.0, home=tmp_path)
    assert out["result"] == "unchanged"
    assert [h["session_key"] for h in roll_call.held_replies(tmp_path)] == ["box-65fdb5b0:s1"]
    roll_call.settle_held("rc-o", "box-65fdb5b0:s1", "checkin", now=30.0, home=tmp_path)
    assert _upsert("rc-o", "box-65fdb5b0:s1", _REPLY, now=40.0, home=tmp_path)["result"] == "unchanged"
    entry = roll_call.load_record("rc-o", tmp_path)["replies"]["box-65fdb5b0:s1"]["checkin"]
    assert entry["forwarded_at"] == 30.0 and entry["received_at"] == 10.0


def test_changed_reply_writes_a_fresh_unstamped_entry(tmp_path):
    _orphan(tmp_path, now=10.0)
    roll_call.settle_held("rc-o", "box-65fdb5b0:s1", "checkin", now=15.0, home=tmp_path)
    changed = [_goal(next_lever="other lever")]
    assert _upsert("rc-o", "box-65fdb5b0:s1", changed, now=20.0, home=tmp_path)["result"] == "stored"
    held = roll_call.held_replies(tmp_path)
    assert [h["entry"]["received_at"] for h in held] == [20.0]
    assert "forwarded_at" not in held[0]["entry"]


@pytest.fixture
def members(monkeypatch):
    """Stub the cached membership: signed box ids and aliases for two members."""
    by_signed = {"box-1301cee8": "machine-a", "machine-a": "machine-a", "mac-mini": "mac-mini"}
    by_alias = {"box-65fdb5b0": "mac-mini", "mac-mini": "mac-mini", "machine-a": "machine-a"}
    monkeypatch.setattr(roll_call.member_box, "member_for_issuer", lambda b, *a, **k: by_signed.get(b))
    monkeypatch.setattr(roll_call.member_box, "member_box_id", lambda t, *a, **k: by_alias.get(t))


def _issuer_record(*rows):
    return {"addressees": {"local": [], "far": list(rows), "excluded": []}}


def _far(box, sid, **extra):
    return {"key": f"{box}:{sid}", "box_id": box, "name": sid, "session_id": sid, **extra}


def test_far_addressee_key_maps_an_opaque_replier_id_to_the_member_keyed_row(members):
    record = _issuer_record(_far("mac-mini", "s1"), _far("machine-a", "s1"))
    assert roll_call.far_addressee_key(record, "box-65fdb5b0:s1", "box-65fdb5b0") == "mac-mini:s1"
    assert roll_call.far_addressee_key(record, "s1", "box-65fdb5b0") == "mac-mini:s1"
    assert roll_call.far_addressee_key(record, "box-1301cee8:s1", "box-1301cee8") == "machine-a:s1"


def test_far_addressee_key_refuses_another_members_session(members):
    record = _issuer_record(_far("mac-mini", "s1"))
    assert roll_call.far_addressee_key(record, "box-65fdb5b0:s1", "machine-a") is None
    assert roll_call.far_addressee_key(record, "mac-mini:s1", "machine-a") is None
    assert roll_call.far_addressee_key(record, "box-65fdb5b0:s9", "box-65fdb5b0") is None
    assert roll_call.far_addressee_key(record, "machine-a:s1", "box-65fdb5b0") == "mac-mini:s1"


def test_far_addressee_key_exact_match_wins_when_the_sender_is_unresolved_or_agrees(members):
    record = _issuer_record(_far("mac-mini", "s1"))
    assert roll_call.far_addressee_key(record, "mac-mini:s1", "mac-mini") == "mac-mini:s1"
    assert roll_call.far_addressee_key(record, "mac-mini:s1", "nobody") == "mac-mini:s1"


def test_far_addressee_key_uses_row_session_id_over_key_tail_and_ignores_junk(members):
    row = {"key": "mac-mini:legacy", "box_id": "mac-mini", "session_id": "real"}
    record = _issuer_record(row, "junk", {"no": "key"})
    assert roll_call.far_addressee_key(record, "box-65fdb5b0:real", "box-65fdb5b0") == "mac-mini:legacy"
    assert roll_call.far_addressee_key(record, "box-65fdb5b0:legacy", "box-65fdb5b0") is None
    assert roll_call.far_addressee_key({}, "x", "y") is None
    assert roll_call.far_addressee_key(None, "x", "y") is None
    assert roll_call.far_addressee_key(record, "", "y") is None
