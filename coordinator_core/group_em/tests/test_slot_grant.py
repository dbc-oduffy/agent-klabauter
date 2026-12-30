from __future__ import annotations

import json
import os

import pytest

from coordinator_core.group_em import nomination, session_registry, slot_grant
from pathlib import Path

NOW = 1_800_000_000.0
HOLDER, PEER = "sid-holder", "sid-peer"
RUN = "run-1"


def _row(sid, name, cwd):
    return session_registry.RegistryRow(session_id=sid, name=name, pid=1, cwd=cwd, status="")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    records = tmp_path / "group-em"
    records.mkdir()
    live = {HOLDER, PEER}
    monkeypatch.setattr(nomination, "entry_status", lambda *a, **k: {"status": "verified"})
    monkeypatch.setattr(
        nomination, "is_live", lambda rec: nomination.LivenessResult(rec.get("session_id") in live, "live")
    )
    monkeypatch.setattr(slot_grant, "session_live", lambda sid, cwd=None: sid in live)
    monkeypatch.setattr(
        session_registry,
        "read_rows",
        lambda directory=None: [_row(HOLDER, "holder-name", str(repo)), _row(PEER, "peer-name", str(repo))],
    )
    monkeypatch.setenv("COORDINATOR_SESSION_ID", HOLDER)
    nomination.claim(str(repo), HOLDER, directory=records, prompt_id="p-1")
    return {"dir": records, "live": live, "mp": monkeypatch}


def _issue(env, grantee=PEER, run=RUN, peak: int = 4096, **kw):
    return slot_grant.issue_slot_grant(grantee, run, peak, "slot ruled", directory=env["dir"], now=NOW, **kw)


def _check(env, sid=PEER, run=RUN, now=NOW + 60):
    return slot_grant.check_slot_grant(sid, run, env["dir"], now)


def _files(env):
    return list((env["dir"] / "slot-grants").rglob("*.json"))


def test_issue_then_check_granted(env) -> None:
    result = _issue(env)
    assert result.ok and result.record["kind"] == slot_grant.KIND
    assert result.record["run"] == RUN and result.record["declared_peak_mb"] == 4096.0
    granted, record = _check(env)
    assert granted and record["grantee_session_id"] == PEER


def test_no_record_fails_closed(env) -> None:
    assert _check(env) == (False, None)


def test_grant_smaller_than_requested_peak_not_granted(env) -> None:
    _issue(env, peak=4096)
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 60, peak_mb=4096)[0] is True
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 60, peak_mb=8192)[0] is False


def test_other_run_not_granted(env) -> None:
    _issue(env)
    assert _check(env, run="run-2")[0] is False


def test_non_holder_issue_refused_writes_nothing(env) -> None:
    env["mp"].setenv("COORDINATOR_SESSION_ID", PEER)
    result = _issue(env)
    assert (result.ok, result.reason) == (False, slot_grant.NOT_GROUP_EM)
    assert _files(env) == []


@pytest.mark.parametrize("peak", [-1, True, "big", float("nan"), 10**12])
def test_invalid_peak_refused(env, peak) -> None:
    result = _issue(env, peak=peak)
    assert (result.ok, result.reason) == (False, slot_grant.PEAK_INVALID)


def test_issue_round_trips_declared_vram_mb_on_the_record(env) -> None:
    result = _issue(env, declared_vram_mb=10240)
    assert result.ok and result.record["declared_vram_mb"] == 10240.0
    assert json.loads(_files(env)[0].read_text(encoding="utf-8"))["declared_vram_mb"] == 10240.0
    assert _check(env)[1]["declared_vram_mb"] == 10240.0
    assert "declared_vram_mb" not in _issue(env, run="run-2").record


@pytest.mark.parametrize("vram", [0, -1, True, "big", float("nan"), 10**12])
def test_invalid_vram_refused_and_writes_nothing(env, vram) -> None:
    result = _issue(env, declared_vram_mb=vram)
    assert (result.ok, result.reason) == (False, slot_grant.VRAM_INVALID)
    assert _files(env) == []


def test_reissue_without_vram_keeps_the_recorded_figure(env) -> None:
    _issue(env, declared_vram_mb=8192)
    assert _issue(env).record["declared_vram_mb"] == 8192.0
    assert _issue(env, declared_vram_mb=4096).record["declared_vram_mb"] == 4096.0


def test_bad_run_refused(env) -> None:
    assert _issue(env, run="a/b").reason == slot_grant.RUN_INVALID


def test_expired_not_granted_but_record_returned(env) -> None:
    _issue(env, ttl_minutes=1)
    granted, record = _check(env, now=NOW + 61)
    assert granted is False and record is not None


def _as_grantee(env) -> None:
    env["mp"].setenv("COORDINATOR_SESSION_ID", PEER)


def _receipts(env):
    return list((env["dir"] / "slot-receipts").rglob("*.json"))


def test_issue_carries_slot_id(env) -> None:
    first, other = _issue(env).record["slot_id"], _issue(env, run="run-2").record["slot_id"]
    assert first and other and first != other


def test_late_delivered_grant_still_starts_slot(env) -> None:
    _issue(env, ttl_minutes=1)
    _as_grantee(env)
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 120)[0] is True
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 120 + slot_grant.START_WINDOW_S - 1)[0] is True


def test_receipt_window_elapsed_ungranted(env) -> None:
    _issue(env, ttl_minutes=1)
    _as_grantee(env)
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 120)[0] is True
    env["live"].discard(PEER)
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 120 + slot_grant.START_WINDOW_S)[0] is False


def test_first_read_past_ttl_ceiling_ungranted(env) -> None:
    _issue(env, ttl_minutes=1)
    _as_grantee(env)
    late = NOW + slot_grant.TTL_CEILING_MINUTES * 60 + 1
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], late)[0] is False
    assert _receipts(env) == []


def test_non_grantee_caller_writes_no_receipt_and_nominal_applies(env) -> None:
    _issue(env, ttl_minutes=1)
    assert _check(env, now=NOW + 120)[0] is False
    assert _receipts(env) == []
    _as_grantee(env)
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 30)[0] is True
    assert len(_receipts(env)) == 1


def test_other_session_env_writes_no_receipt(env) -> None:
    _issue(env, ttl_minutes=1)
    env["mp"].setenv("COORDINATOR_SESSION_ID", "intruder-sid")
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 120)[0] is False
    assert _receipts(env) == []


def test_issue_sweeps_expired_receipts(env) -> None:
    _issue(env)
    _as_grantee(env)
    slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 10)
    stale = _receipts(env)[0]
    env["mp"].setenv("COORDINATOR_SESSION_ID", HOLDER)
    later = NOW + slot_grant.TTL_CEILING_MINUTES * 60 + slot_grant.START_WINDOW_S + 100
    slot_grant.issue_slot_grant(PEER, "run-b", 4096, "slot ruled", directory=env["dir"], now=later)
    assert stale.exists()  # a live grantee's receipt is never swept
    env["live"].discard(PEER)
    slot_grant._sweep_receipts(PEER, later, env["dir"])
    assert not stale.exists()


def test_first_receipt_wins(env) -> None:
    _issue(env, ttl_minutes=1)
    _as_grantee(env)
    slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 10)
    slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 500)
    assert json.loads(_receipts(env)[0].read_text())["received_at"] == slot_grant._iso(NOW + 10)


def test_malformed_receipt_ungranted_never_raises(env) -> None:
    _issue(env)
    _as_grantee(env)
    slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 10)
    _receipts(env)[0].write_text("{not json")
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 20)[0] is False


def test_receipt_write_failure_falls_back_to_nominal(env, monkeypatch) -> None:
    _issue(env, ttl_minutes=1)
    _as_grantee(env)
    slot_id = json.loads(_files(env)[0].read_text())["slot_id"]
    folder = slot_grant._receipt_path(PEER, slot_id, env["dir"]).parent
    folder.mkdir(parents=True)
    real_open, refused = os.open, []

    def denied(path, *a, **k):  # a mode bit stops neither root nor Windows
        if os.path.dirname(os.fspath(path)) == os.fspath(folder):
            refused.append(path)
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_open(path, *a, **k)

    monkeypatch.setattr(slot_grant.os, "open", denied)
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 30)[0] is True
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 120)[0] is False
    assert refused and not list(folder.iterdir())


def test_pre_change_record_without_slot_id_keeps_nominal_rule(env) -> None:
    _issue(env, ttl_minutes=1)
    path = _files(env)[0]
    rec = json.loads(path.read_text())
    rec.pop("slot_id")
    path.write_text(json.dumps(rec))
    _as_grantee(env)
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 30)[0] is True
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 120)[0] is False
    assert _receipts(env) == []


def test_revoke_and_reissue_remove_receipt(env) -> None:
    _issue(env)
    _as_grantee(env)
    slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 10)
    assert len(_receipts(env)) == 1
    env["mp"].setenv("COORDINATOR_SESSION_ID", HOLDER)
    _issue(env)  # amends in place: the receipt survives
    assert len(_receipts(env)) == 1
    env["mp"].setenv("COORDINATOR_SESSION_ID", HOLDER)
    slot_grant.revoke_slot_grant(PEER, RUN, directory=env["dir"])
    assert _receipts(env) == []


def test_ttl_above_ceiling_refused_at_issue(env) -> None:
    assert _issue(env, ttl_minutes=slot_grant.TTL_CEILING_MINUTES + 1).reason == slot_grant.TTL_OUT_OF_RANGE


def test_hand_edited_ttl_beyond_ceiling_ungranted(env) -> None:
    _issue(env)
    path = _files(env)[0]
    rec = json.loads(path.read_text())
    rec["expires_at"] = slot_grant._iso(NOW + 10 * 3600)
    path.write_text(json.dumps(rec))
    assert _check(env)[0] is False


def test_malformed_record_ungranted_never_raises(env) -> None:
    _issue(env)
    _files(env)[0].write_text("{not json")
    assert _check(env) == (False, None)


def test_grantee_not_live_ungranted(env) -> None:
    _issue(env)
    env["live"].discard(PEER)
    assert _check(env)[0] is False


def test_displaced_holder_grant_stops_authorizing(env) -> None:
    _issue(env)
    env["live"].discard(HOLDER)
    assert _check(env)[0] is False


def test_revoke_removes_and_is_idempotent(env) -> None:
    _issue(env)
    assert slot_grant.revoke_slot_grant(PEER, RUN, directory=env["dir"]).reason == "revoked"
    assert _check(env) == (False, None)
    assert slot_grant.revoke_slot_grant(PEER, RUN, directory=env["dir"]).reason == "absent"


def test_unsafe_session_id_ungranted(env) -> None:
    assert _check(env, sid="../x") == (False, None)


def _stamp(env, box_id) -> None:
    path = _files(env)[0]
    rec = json.loads(path.read_text())
    if box_id is None:
        rec.pop("box_id", None)
    else:
        rec["box_id"] = box_id
    path.write_text(json.dumps(rec))


def test_issue_stamps_local_box_id(env) -> None:
    env["mp"].setattr(slot_grant.box_registry, "local_box_id", lambda home=None: "box-aaaa1111")
    assert _issue(env).record["box_id"] == "box-aaaa1111"
    assert _check(env)[0] is True


def test_grant_from_another_box_ungranted_but_record_returned(env) -> None:
    env["mp"].setattr(slot_grant.box_registry, "local_box_id", lambda home=None: "box-aaaa1111")
    _issue(env)
    _stamp(env, "box-bbbb2222")
    granted, record = _check(env)
    assert granted is False and record["box_id"] == "box-bbbb2222"


@pytest.mark.parametrize("stamped", [None, "local"])
def test_unstamped_or_local_grant_stays_valid_after_identity_minted(env, stamped) -> None:
    _issue(env)
    _stamp(env, stamped)
    env["mp"].setattr(slot_grant.box_registry, "local_box_id", lambda home=None: "box-aaaa1111")
    assert _check(env)[0] is True


def test_default_issue_records_a_non_test_slot(env) -> None:
    record = _issue(env).record
    assert record["test_slot"] is False
    assert record["headless"] is None and record["render_reason"] is None


def test_rendering_test_slot_without_reason_refused_and_writes_nothing(env) -> None:
    result = _issue(env, test_slot=True, headless=False)
    assert result.ok is False
    assert result.reason == slot_grant.RENDER_REASON_REQUIRED
    assert "render_reason" in result.reason
    assert _files(env) == []


def test_headless_unset_test_slot_is_the_same_refusal(env) -> None:
    env["mp"].setenv("COORDINATOR_SESSION_ID", PEER)
    result = _issue(env, test_slot=True, headless=None, render_reason="  ")
    assert result.ok is False and result.reason == slot_grant.RENDER_REASON_REQUIRED
    assert _files(env) == []


def test_headless_test_slot_issues_without_a_reason(env) -> None:
    result = _issue(env, test_slot=True, headless=True)
    assert result.ok and result.record["headless"] is True
    assert result.record["render_reason"] is None
    assert _check(env)[0] is True


def test_rendering_test_slot_with_reason_is_recorded(env) -> None:
    result = _issue(env, test_slot=True, headless=False, render_reason=" screenshot ")
    assert result.ok
    assert result.record["test_slot"] is True
    assert result.record["headless"] is False
    assert result.record["render_reason"] == "screenshot"
    assert _check(env)[0] is True


def test_op_issue_refuses_rendering_test_slot_without_reason() -> None:
    from coordinator_core.ops.group_em_slot_grant import _groupem_slot_grant

    result = _groupem_slot_grant({
        "grantee": PEER,
        "run": RUN,
        "declared_peak_mb": 4096,
        "note": "slot ruled",
        "test_slot": True,
        "headless": False,
    })
    assert result["ok"] is False
    assert "render_reason" in result["reason"]
    assert result["record"] is None


def test_wrapper_session_admitted_under_the_runs_grant(env) -> None:
    wrapper = "sid-wrapper"
    env["live"].add(wrapper)
    _issue(env)
    env["mp"].setenv("COORDINATOR_SESSION_ID", wrapper)
    granted, record = slot_grant.check_slot_grant(wrapper, RUN, env["dir"], NOW + 60)
    assert granted and record["grantee_session_id"] == PEER and record["run"] == RUN
    receipts = _receipts(env)
    assert len(receipts) == 1 and receipts[0].parent.name == PEER


def test_wrapper_session_admitted_when_only_the_grantee_is_live(env) -> None:
    wrapper = "sid-wrapper"
    _issue(env)
    env["mp"].setenv("COORDINATOR_SESSION_ID", wrapper)
    assert slot_grant.check_slot_grant(wrapper, RUN, env["dir"], NOW + 60)[0] is True


def test_run_without_a_grant_stays_ungranted_for_a_wrapper_session(env) -> None:
    wrapper = "sid-wrapper"
    env["live"].add(wrapper)
    _issue(env, run="run-2")
    env["mp"].setenv("COORDINATOR_SESSION_ID", wrapper)
    assert slot_grant.check_slot_grant(wrapper, RUN, env["dir"], NOW + 60) == (False, None)
    assert _receipts(env) == []


def _capacity_files(env):
    return list((env["dir"] / slot_grant.CAPACITY_DIR).glob("*.json"))


def _measure(env, fits=True, headroom=8192.0, reason="capacity: nope"):
    env["mp"].setattr(slot_grant, "_measure_capacity", lambda peak: (fits, headroom, "" if fits else reason))


def test_vacant_seat_admits_independent_work_with_no_grant(env) -> None:
    """No live Group EM: a fitting run is admitted on measured capacity with an unsigned record."""
    env["live"].discard(HOLDER)
    _measure(env)
    admitted, basis, record = slot_grant.check_admission(PEER, RUN, env["dir"], NOW + 60)
    assert (admitted, basis) == (True, slot_grant.VACANT_SEAT)
    assert record["kind"] == slot_grant.CAPACITY_KIND
    assert record["headroom_mb"] == 8192.0 and record["fifo_position"] == 1
    assert "signature" not in record and "issuer_session_id" not in record
    assert _check(env) == (False, None)
    assert _files(env) == [] and len(_capacity_files(env)) == 1


def test_vacant_seat_admits_a_keep_warm_run_with_a_uuid_grantee(env) -> None:
    """Mac keep-warm witness: ask-20261115T152323-c274be, uuid grantee, slot_check false, still admitted unsigned."""
    keep_warm_run = "ask-20261115T152323-c274be"
    grantee = "01a26ac0-6b6c-7c60-a413-f7a657d857b0"
    env["live"].discard(HOLDER)
    env["live"].add(grantee)
    _measure(env)
    assert slot_grant.check_slot_grant(grantee, keep_warm_run, env["dir"], NOW + 60) == (False, None)
    admitted, basis, record = slot_grant.check_admission(grantee, keep_warm_run, env["dir"], NOW + 60)
    assert (admitted, basis) == (True, slot_grant.VACANT_SEAT)
    assert record["kind"] == slot_grant.CAPACITY_KIND and record["fifo_position"] == 1
    assert "signature" not in record and "issuer_session_id" not in record


def test_vacant_seat_waits_when_capacity_does_not_fit(env) -> None:
    env["live"].discard(HOLDER)
    _measure(env, fits=False, headroom=100.0, reason="capacity: 4096 MB does not fit")
    admitted, basis, record = slot_grant.check_admission(PEER, RUN, env["dir"], NOW + 60)
    assert (admitted, basis) == (False, slot_grant.VACANT_SEAT)
    assert record["kind"] == slot_grant.CAPACITY_WAIT_KIND and "capacity" in record["reason"]
    _measure(env)
    admitted, _, record = slot_grant.check_admission(PEER, RUN, env["dir"], NOW + 120)
    assert admitted and record["queued_at"] == slot_grant._iso(NOW + 60)


def test_vacant_seat_orders_concurrent_admissions_fifo(env) -> None:
    env["live"].discard(HOLDER)
    other = "sid-other"
    env["live"].update({PEER, other})
    _measure(env, fits=False, reason="capacity: full")
    slot_grant.check_admission(PEER, RUN, env["dir"], NOW + 10)
    _measure(env)
    admitted, _, record = slot_grant.check_admission(other, RUN, env["dir"], NOW + 20)
    assert admitted is False and "position 2" in record["reason"] and record["fifo_position"] == 2
    admitted, _, record = slot_grant.check_admission(PEER, RUN, env["dir"], NOW + 30)
    assert admitted is True and record["fifo_position"] == 1
    admitted, _, _ = slot_grant.check_admission(other, RUN, env["dir"], NOW + 40)
    assert admitted is True


def test_vacant_seat_ignores_a_dead_or_lapsed_waiter_ahead(env) -> None:
    env["live"].discard(HOLDER)
    _measure(env, fits=False)
    slot_grant.check_admission(PEER, RUN, env["dir"], NOW)
    _measure(env)
    env["live"].add("sid-other")
    env["live"].discard(PEER)
    assert slot_grant.check_admission("sid-other", RUN, env["dir"], NOW + 5)[0] is True


def _selector_world(env, tmp_path, vacant: bool):
    home = tmp_path / "home"
    env["mp"].setattr(slot_grant, "settings_home", lambda: home)
    env["mp"].setattr(slot_grant.time, "time", lambda: NOW + 60)
    env["mp"].setattr(slot_grant, "check_slot_grant", lambda *a, **k: (False, None))
    env["mp"].setattr(slot_grant, "seat_vacant", lambda directory=None, now=None: vacant)
    return home / "state" / "group-em"


def test_own_admission_selector_accepts_a_vacant_seat_capacity_admission(env, tmp_path) -> None:
    store = _selector_world(env, tmp_path, vacant=True)
    with pytest.raises(ValueError):
        slot_grant.own_admission_selector(PEER, RUN, 4096)
    _measure(env)
    assert slot_grant.check_admission(PEER, RUN, store, NOW + 60)[0] is True
    picked = slot_grant.own_admission_selector(PEER, RUN, 4096)
    assert picked["kind"] == "own-capacity" and picked["grant"]["issuer_session_id"] is None
    with pytest.raises(ValueError):
        slot_grant.own_admission_selector(PEER, RUN, 99999)


def test_own_admission_selector_refuses_with_a_live_holder_and_no_grant(env, tmp_path) -> None:
    store = _selector_world(env, tmp_path, vacant=True)
    _measure(env)
    slot_grant.check_admission(PEER, RUN, store, NOW + 60)
    env["mp"].setattr(slot_grant, "seat_vacant", lambda directory=None, now=None: False)
    with pytest.raises(ValueError):
        slot_grant.own_admission_selector(PEER, RUN, 4096)


def test_live_holder_without_a_grant_still_refuses_admission(env) -> None:
    assert slot_grant.check_admission(PEER, RUN, env["dir"], NOW + 60) == (False, "ungranted", None)


def test_live_holder_grant_admits_on_grant_basis_and_other_run_still_refuses(env) -> None:
    _issue(env)
    admitted, basis, record = slot_grant.check_admission(PEER, RUN, env["dir"], NOW + 60)
    assert (admitted, basis) == (True, "grant") and record["run"] == RUN
    assert slot_grant.check_admission(PEER, "run-2", env["dir"], NOW + 60)[:2] == (False, "ungranted")


def test_vacant_seat_never_admits_an_unsafe_session_or_run(env) -> None:
    env["live"].discard(HOLDER)
    _measure(env)
    assert slot_grant.check_admission("../x", RUN, env["dir"], NOW)[0] is False
    assert slot_grant.check_admission(PEER, "a/b", env["dir"], NOW)[0] is False


def test_vacant_seat_issue_is_still_refused_and_writes_nothing(env) -> None:
    env["live"].discard(HOLDER)
    result = _issue(env)
    assert result.ok is False and _files(env) == []


def test_a_grant_stays_under_the_holders_key_across_vacancy_checks(env) -> None:
    _issue(env)
    before = {p: p.read_bytes() for p in _files(env)}
    slot_grant.check_admission(PEER, RUN, env["dir"], NOW + 60)
    assert before == {p: p.read_bytes() for p in _files(env)}


BOX_A, BOX_B = "box-aaaa0001", "box-bbbb0002"


@pytest.fixture
def two_boxes(env, tmp_path: Path):
    """Box A: home-a, issuer and live holder at ``env['dir']``. Box B: home-b, registered in A's boxes/
    with 8192 MB, no Group EM of its own; B's remote-roster snapshot shows A's Group EM live."""
    from coordinator_core.group_em import box_registry, remote_roster

    home_a, home_b = tmp_path / "home-a", tmp_path / "home-b"
    for home, bid in ((home_a, BOX_A), (home_b, BOX_B)):
        box_registry._write(box_registry._identity_path(home), {"schema_version": 1, "box_id": bid, "minted_at": 0})
    dir_b = home_b / "state" / "group-em"
    box_registry.register(home_b, {"ram_mb": 8192}, directory=env["dir"], box_id=BOX_B)
    snap = remote_roster.snapshot_path(dir_b, BOX_A)
    snap.parent.mkdir(parents=True, exist_ok=True)
    snap.write_text(
        json.dumps({
            "box_id": BOX_A, "fetched_at": NOW, "ok": True,
            "sessions": [{"session_id": HOLDER, "name": "group-em-a", "status": "running"}],
        }),
        encoding="utf-8",
    )
    env["mp"].setenv("COORDINATOR_SETTINGS_HOME", str(home_a))
    return {**env, "home_a": home_a, "home_b": home_b, "dir_b": dir_b}


def _as_box(two, which: str) -> Path:
    two["mp"].setenv("COORDINATOR_SETTINGS_HOME", str(two[f"home_{which}"]))
    return two["dir"] if which == "a" else two["dir_b"]


def _issue_for_b(two, peak: int = 4096, **kw):
    return slot_grant.issue_slot_grant(
        PEER, RUN, peak, "slot ruled", directory=two["dir"], now=NOW, box_id=BOX_B, **kw
    )


def test_unknown_box_refused_naming_it_and_writes_nothing(two_boxes) -> None:
    result = slot_grant.issue_slot_grant(
        PEER, RUN, 4096, "n", directory=two_boxes["dir"], now=NOW, box_id="box-nope0003"
    )
    assert (result.ok, result.reason) == (False, "UNKNOWN_BOX: box-nope0003")
    assert _files(two_boxes) == [] and not list(two_boxes["home_b"].rglob("slot-grants"))


def test_grant_issued_on_a_for_b_admits_on_b_and_not_on_a(two_boxes) -> None:
    result = _issue_for_b(two_boxes)
    assert result.ok, result.reason
    assert result.record["box_id"] == BOX_B and result.record["issued_on_box"] == BOX_A
    assert _files(two_boxes) == []
    written = list((two_boxes["dir_b"] / "slot-grants").rglob("*.json"))
    assert len(written) == 1 and written[0].parent.name == HOLDER

    dir_b = _as_box(two_boxes, "b")
    granted, record = slot_grant.check_slot_grant(PEER, RUN, dir_b, NOW + 60)
    assert granted is True and record["slot_id"] == result.record["slot_id"]
    assert slot_grant.check_slot_grant(PEER, RUN, dir_b, NOW + 60, peak_mb=8192)[0] is False

    dir_a = _as_box(two_boxes, "a")
    assert slot_grant.check_slot_grant(PEER, RUN, dir_a, NOW + 60) == (False, None)
    copied = dir_a / "slot-grants" / HOLDER / written[0].name
    copied.parent.mkdir(parents=True, exist_ok=True)
    copied.write_bytes(written[0].read_bytes())
    granted, record = slot_grant.check_slot_grant(PEER, RUN, dir_a, NOW + 60)
    assert granted is False and record is not None and record["box_id"] == BOX_B


def test_remote_grant_with_forged_issuer_box_is_refused_on_b(two_boxes) -> None:
    _issue_for_b(two_boxes)
    dir_b = _as_box(two_boxes, "b")
    path = next((dir_b / "slot-grants").rglob("*.json"))
    record = json.loads(path.read_text(encoding="utf-8"))
    for mutate in ({"issued_on_box": BOX_B}, {"issued_on_box": None}, {"issuer_session_id": "sid-other"}):
        path.write_text(json.dumps({**record, **mutate}), encoding="utf-8")
        assert slot_grant.check_slot_grant(PEER, RUN, dir_b, NOW + 60)[0] is False, mutate


def test_remote_grant_peak_over_registered_ram_refused(two_boxes) -> None:
    result = _issue_for_b(two_boxes, peak=8193)
    assert (result.ok, result.reason) == (False, f"DOES_NOT_FIT_BOX: {BOX_B}")
    assert not (two_boxes["dir_b"] / "slot-grants").exists()


def test_remote_grant_without_registered_ram_refused(two_boxes) -> None:
    from coordinator_core.group_em import box_registry

    box_registry.register(two_boxes["home_b"], {}, directory=two_boxes["dir"], box_id=BOX_B)
    result = _issue_for_b(two_boxes)
    assert (result.ok, result.reason) == (False, f"BOX_SPECS_UNKNOWN: {BOX_B}")


def test_remote_grant_to_unreachable_root_refused(two_boxes, tmp_path) -> None:
    from coordinator_core.group_em import box_registry

    box_registry.register(tmp_path / "gone", {"ram_mb": 8192}, directory=two_boxes["dir"], box_id=BOX_B)
    result = _issue_for_b(two_boxes)
    assert (result.ok, result.reason) == (False, f"BOX_ROOT_UNREACHABLE: {BOX_B}")


def test_box_id_naming_this_box_is_the_local_grant(two_boxes) -> None:
    result = slot_grant.issue_slot_grant(
        PEER, RUN, 4096, "n", directory=two_boxes["dir"], now=NOW, box_id=BOX_A
    )
    assert result.ok and "issued_on_box" not in result.record and len(_files(two_boxes)) == 1


def test_default_issue_record_carries_no_issued_on_box(env) -> None:
    assert "issued_on_box" not in _issue(env).record


def _amend(env, **kw):
    return slot_grant.amend_slot_grant(PEER, RUN, directory=env["dir"], now=NOW + 30, **kw)


def _read_once_as_grantee(env, at=NOW + 10) -> None:
    _as_grantee(env)
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], at)[0] is True
    env["mp"].setenv("COORDINATOR_SESSION_ID", HOLDER)


def test_amend_keeps_slot_id_issued_at_and_receipt(env) -> None:
    before = _issue(env, ttl_minutes=10).record
    _read_once_as_grantee(env)
    result = _amend(env, note="longer", ttl_minutes=200, declared_peak_mb=8192)
    assert (result.ok, result.reason) == (True, "amended")
    rec = result.record
    assert rec["slot_id"] == before["slot_id"] and rec["issued_at"] == before["issued_at"]
    assert rec["note"] == "longer" and rec["declared_peak_mb"] == 8192.0
    assert rec["expires_at"] == slot_grant._iso(NOW + 200 * 60) and rec["amended_at"] == slot_grant._iso(NOW + 30)
    assert len(_receipts(env)) == 1
    assert json.loads(_files(env)[0].read_text()) == rec
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 3600, peak_mb=8192)[0] is True


def test_amend_changes_declared_vram_mb_in_place_and_refuses_an_invalid_one(env) -> None:
    before = _issue(env, declared_vram_mb=10240).record
    result = _amend(env, declared_vram_mb=20480)
    assert (result.ok, result.reason) == (True, "amended")
    assert result.record["declared_vram_mb"] == 20480.0 and result.record["slot_id"] == before["slot_id"]
    assert _amend(env, note="n2").record["declared_vram_mb"] == 20480.0
    assert _amend(env, declared_vram_mb=0).reason == slot_grant.VRAM_INVALID
    assert json.loads(_files(env)[0].read_text())["declared_vram_mb"] == 20480.0


def test_amend_absent_grant_reports_absent_and_writes_nothing(env) -> None:
    result = _amend(env, note="x")
    assert (result.ok, result.reason) == (False, "absent") and _files(env) == []


def test_amend_refuses_like_issue(env) -> None:
    _issue(env)
    assert _amend(env, ttl_minutes=slot_grant.TTL_CEILING_MINUTES + 1).reason == slot_grant.TTL_OUT_OF_RANGE
    assert _amend(env, declared_peak_mb=-1).reason == slot_grant.PEAK_INVALID
    assert _amend(env, note="  ").reason == slot_grant.NOTE_EMPTY
    assert _amend(env, run_prefix="a/b").reason == slot_grant.RUN_INVALID
    env["mp"].setenv("COORDINATOR_SESSION_ID", PEER)
    assert _amend(env, note="x").reason == slot_grant.NOT_GROUP_EM


def test_amend_ttl_already_elapsed_refused_and_writes_nothing(env) -> None:
    before = _issue(env, ttl_minutes=10).record
    result = slot_grant.amend_slot_grant(PEER, RUN, ttl_minutes=1, directory=env["dir"], now=NOW + 120)
    assert (result.ok, result.reason) == (False, slot_grant.TTL_OUT_OF_RANGE)
    assert json.loads(_files(env)[0].read_text()) == before
    ok = slot_grant.amend_slot_grant(PEER, RUN, ttl_minutes=3, directory=env["dir"], now=NOW + 120)
    assert (ok.ok, ok.reason) == (True, "amended")


def test_non_live_unreceipted_wrapper_refused_past_ceiling(env) -> None:
    _issue(env, ttl_minutes=1)
    env["live"].discard(PEER)
    env["mp"].setenv("COORDINATOR_SESSION_ID", "wrapper-sid")
    late = NOW + slot_grant.TTL_CEILING_MINUTES * 60 + 1
    assert slot_grant.check_slot_grant("wrapper-sid", RUN, env["dir"], late)[0] is False
    assert _receipts(env) == []


def test_issue_over_existing_grant_amends_in_place(env) -> None:
    first = _issue(env).record
    _read_once_as_grantee(env)
    second = _issue(env, peak=8192)
    assert (second.ok, second.reason) == (True, "amended")
    assert second.record["slot_id"] == first["slot_id"] and second.record["declared_peak_mb"] == 8192.0
    assert len(_files(env)) == 1 and len(_receipts(env)) == 1


def test_live_grantee_stays_granted_past_expiry_and_ceiling(env) -> None:
    _issue(env, ttl_minutes=1)
    _read_once_as_grantee(env)
    far = NOW + slot_grant.TTL_CEILING_MINUTES * 60 * 3
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], far)[0] is True


def test_dead_grantee_past_expiry_is_ungranted(env) -> None:
    _issue(env, ttl_minutes=1)
    _read_once_as_grantee(env)
    env["live"].discard(PEER)
    granted, record = slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 3600)
    assert granted is False and record is not None


def test_live_grantee_without_receipt_keeps_nominal_window(env) -> None:
    _issue(env, ttl_minutes=1)
    assert _check(env, now=NOW + 3600)[0] is False


def test_live_extension_never_overrides_a_non_live_holder(env) -> None:
    _issue(env, ttl_minutes=1)
    _read_once_as_grantee(env)
    env["live"].discard(HOLDER)
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 3600)[0] is False


def test_run_prefix_admits_a_suffixed_launch_key(env) -> None:
    _issue(env, run="stable", run_prefix="stable-")
    assert _check(env, run="stable-0123abcd")[0] is True
    assert _check(env, run="other-0123abcd")[0] is False
    assert _check(env, run="stablexyz")[0] is False


def test_run_set_admits_a_member_only(env) -> None:
    _issue(env, run="stable", run_set=["leg-a", "leg-b"])
    assert _check(env, run="leg-b")[0] is True
    assert _check(env, run="leg-c")[0] is False


def test_prefix_match_still_judged_on_peak_and_liveness(env) -> None:
    _issue(env, run="stable", run_prefix="stable-", peak=4096)
    assert slot_grant.check_slot_grant(PEER, "stable-1", env["dir"], NOW + 60, peak_mb=8192)[0] is False
    env["live"].discard(PEER)
    assert _check(env, run="stable-1")[0] is False


def test_unsafe_run_match_refused_and_writes_nothing(env) -> None:
    assert _issue(env, run_prefix="a/b").reason == slot_grant.RUN_INVALID
    assert _issue(env, run_set=["ok", "../x"]).reason == slot_grant.RUN_INVALID
    assert _files(env) == []
