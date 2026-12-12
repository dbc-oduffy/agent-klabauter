from __future__ import annotations

import json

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
    first, second = _issue(env).record["slot_id"], _issue(env).record["slot_id"]
    assert first and second and first != second


def test_late_delivered_grant_still_starts_slot(env) -> None:
    _issue(env, ttl_minutes=1)
    _as_grantee(env)
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 120)[0] is True
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 120 + slot_grant.START_WINDOW_S - 1)[0] is True


def test_receipt_window_elapsed_ungranted(env) -> None:
    _issue(env, ttl_minutes=1)
    _as_grantee(env)
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 120)[0] is True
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


def test_receipt_write_failure_falls_back_to_nominal(env) -> None:
    _issue(env, ttl_minutes=1)
    _as_grantee(env)
    slot_id = json.loads(_files(env)[0].read_text())["slot_id"]
    folder = slot_grant._receipt_path(PEER, slot_id, env["dir"]).parent
    folder.mkdir(parents=True)
    folder.chmod(0o500)
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 30)[0] is True
    assert slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 120)[0] is False
    folder.chmod(0o700)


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
    _issue(env)
    assert _receipts(env) == []
    _as_grantee(env)
    slot_grant.check_slot_grant(PEER, RUN, env["dir"], NOW + 10)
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
