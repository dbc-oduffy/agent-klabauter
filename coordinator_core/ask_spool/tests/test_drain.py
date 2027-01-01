"""Drain: mint once per spool_id, dedupe a run the engine already took, notice, retry, stale reclaim."""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from copy import deepcopy
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_LATER = time.time() + 30 * 24 * 3600.0


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _payload(tuid="tu1", sid="sess1"):
    return json.dumps(
        {"tool_name": "Workflow", "session_id": sid, "tool_use_id": tuid, "tool_input": {"name": "ask"}}
    ).encode()


def _spool(root, tuid="tu1", sid="sess1", spooled_at=None):
    spool_id, created = record.spool_ask(
        str(root), _payload(tuid, sid), session_id=sid, tool_use_id=tuid, reason="engine_unreachable", spooled_at=spooled_at
    )
    assert created
    return spool_id


def _write_submission(root, run_id, **fields):
    d = root / "scratch" / "warp" / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "submission.json").write_text(json.dumps({"run_id": run_id, **fields}), encoding="utf-8")


def _counts(**kw):
    return {"minted": 0, "skipped": 0, "failed": 0, "notified": 0, "coalesced": 0, "withdrawn": 0, **kw}


class Engine:
    """Stands in for submit_engine_ask.evaluate: mints a run and writes its submission record."""

    def __init__(self, root, refuse=False):
        self.root, self.calls, self.refuse = root, 0, refuse

    def __call__(self, payload):
        self.calls += 1
        if self.refuse:
            return {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "HandoverPending"}}
        run_id = f"ask-20261104T14{self.calls:04d}-{self.calls:06x}"
        _write_submission(self.root, run_id, session_id=payload["session_id"], tool_use_id=payload["tool_use_id"])
        return {
            "hookSpecificOutput": {
                "permissionDecision": "allow",
                "updatedInput": {"scriptPath": "x"},
                "permissionDecisionReason": f"Submitted to the engine as run {run_id}.",
            }
        }


def _notices(root, session="sess1"):
    path = root / ".coordinator-local" / "ask-spool" / "notices" / f"{session}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_drain_mints_one_run_per_entry_and_second_call_mints_zero(tmp_path):
    ids = [_spool(tmp_path, tuid=f"tu{n}") for n in range(3)]
    engine = Engine(tmp_path)
    first = drain.run(str(tmp_path), evaluate=engine)
    assert first == _counts(minted=3, notified=3)
    again = drain.run(str(tmp_path), evaluate=engine)
    assert again == _counts()
    assert engine.calls == 3
    for sid in ids:
        assert os.path.exists(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
        assert not os.path.exists(record.entry_path(str(tmp_path), sid))


def test_notice_names_spool_id_and_run_id_for_the_submitting_session(tmp_path):
    sid = _spool(tmp_path)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    (notice,) = _notices(tmp_path)
    assert notice["spool_id"] == sid and notice["status"] == "minted"
    assert notice["run_id"].startswith("ask-")
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert header["run_id"] == notice["run_id"]


def test_unstarted_flag_set_for_a_fresh_mint_and_not_for_a_terminal_run(tmp_path):
    _spool(tmp_path, tuid="tuA")
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert _notices(tmp_path)[0].get("unstarted") is True

    other = write_checkout_head(tmp_path / "other")
    _spool(other, tuid="tuB")

    class HaltedEngine(Engine):
        def __call__(self, payload):
            out = super().__call__(payload)
            run_id = f"ask-20261104T14{self.calls:04d}-{self.calls:06x}"
            run_dir = self.root / "scratch" / "warp" / run_id
            (run_dir / "run.json").write_text("{}", encoding="utf-8")
            (run_dir / "halted.json").write_text('{"halted": "x"}', encoding="utf-8")
            return out

    drain.run(str(other), evaluate=HaltedEngine(other))
    assert "unstarted" not in _notices(other)[0]


def test_run_stamped_with_spool_id_is_found_not_reminted(tmp_path):
    sid = _spool(tmp_path)
    _write_submission(tmp_path, "ask-20261104T140000-aaaaaa", session_id="other", tool_use_id="zz", spool_id=sid)
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert counts["skipped"] == 1 and counts["minted"] == 0 and engine.calls == 0
    assert _notices(tmp_path)[0]["run_id"] == "ask-20261104T140000-aaaaaa"


def test_post_delivery_run_matches_on_session_and_tool_use_id(tmp_path):
    _spool(tmp_path, tuid="tuX")
    _write_submission(tmp_path, "ask-20261104T140001-bbbbbb", session_id="sess1", tool_use_id="tuX")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert counts["skipped"] == 1 and engine.calls == 0


def test_a_peer_run_of_the_same_session_with_another_tool_use_id_does_not_block_the_mint(tmp_path):
    _spool(tmp_path, tuid="tuX")
    _write_submission(tmp_path, "ask-20261104T140002-cccccc", session_id="sess1", tool_use_id="tuOther")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert counts["minted"] == 1 and engine.calls == 1


def test_stamp_lands_on_the_minted_runs_submission_record(tmp_path):
    sid = _spool(tmp_path)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    (notice,) = _notices(tmp_path)
    sub = tmp_path / "scratch" / "warp" / notice["run_id"] / "submission.json"
    assert json.loads(sub.read_text())["spool_id"] == sid


def test_drainer_killed_after_mint_then_rerun_yields_exactly_one_run(tmp_path):
    sid = _spool(tmp_path)
    engine = Engine(tmp_path)

    def killed_after_mint(payload):
        engine(payload)
        raise SystemExit("killed between mint and rename")

    with pytest.raises(SystemExit):
        drain.run(str(tmp_path), evaluate=killed_after_mint)
    assert os.path.exists(record.entry_path(str(tmp_path), sid, record.CLAIMED_SUFFIX))
    counts = drain.run(str(tmp_path), evaluate=engine, stale_after_s=0)
    assert counts["skipped"] == 1 and counts["minted"] == 0
    assert engine.calls == 1
    runs = [p for p in (tmp_path / "scratch" / "warp").iterdir()]
    assert len(runs) == 1


def test_drainer_killed_after_claim_is_reclaimed_and_mints_once(tmp_path):
    sid = _spool(tmp_path)
    assert record.claim(str(tmp_path), sid)
    engine = Engine(tmp_path)
    assert drain.run(str(tmp_path), evaluate=engine)["minted"] == 0  # a fresh claim is a live peer's
    old = time.time() - 3600
    os.utime(record.entry_path(str(tmp_path), sid, record.CLAIMED_SUFFIX), (old, old))
    assert drain.run(str(tmp_path), evaluate=engine)["minted"] == 1
    assert engine.calls == 1


def test_refused_mint_keeps_the_entry_pending_with_attempts_and_a_failure_notice(tmp_path):
    sid = _spool(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path, refuse=True))
    assert counts == _counts(failed=1, notified=1)
    path = record.entry_path(str(tmp_path), sid)
    header, payload = record.read_entry(path)
    assert header["attempts"] == 1 and "HandoverPending" in header["last_error"]
    assert payload == _payload()
    (notice,) = _notices(tmp_path)
    assert notice["status"] == "failed" and notice["attempts"] == 1
    assert drain.run(str(tmp_path), evaluate=Engine(tmp_path))["minted"] == 0
    again = drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=_LATER)
    assert again["minted"] == 1
    assert not os.path.exists(path)


def test_a_run_id_with_no_run_dir_is_not_minted_and_the_entry_stays_pending(tmp_path):
    sid = _spool(tmp_path)

    def dirless(payload):
        return {
            "hookSpecificOutput": {
                "permissionDecision": "allow",
                "updatedInput": {"scriptPath": "x"},
                "permissionDecisionReason": "Submitted to the engine as run ask-20261104T140000-dddddd.",
            }
        }

    counts = drain.run(str(tmp_path), evaluate=dirless)
    assert counts["minted"] == 0 and counts["failed"] == 1
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid))
    assert header["attempts"] == 1 and "no run dir" in header["last_error"]
    assert not os.path.exists(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=_LATER)["minted"] == 1


def test_a_launcher_shaped_submission_is_held_not_withdrawn_past_the_third_attempt(tmp_path):
    sid = _spool(tmp_path)

    def launcher(payload):
        return {
            "hookSpecificOutput": {
                "permissionDecision": "allow",
                "updatedInput": {"scriptPath": "x"},
                "permissionDecisionReason": "Submitted to the engine as run ask-20261104T140000-aaaaaa, ask-20261104T140001-bbbbbb.",
            }
        }

    for attempt in range(1, 6):
        counts = drain.run(str(tmp_path), evaluate=launcher, now=_LATER * attempt)
        assert counts["failed"] == 1 and counts["withdrawn"] == 0
        header, _ = record.read_entry(record.entry_path(str(tmp_path), sid))
        assert header["attempts"] == attempt and "has no run dir" in header["last_error"]
    assert not [n for n in _notices(tmp_path) if n["status"] == "withdrawn"]


def test_a_failed_entry_is_not_retried_before_its_next_attempt_and_is_never_withdrawn_for_attempts(tmp_path):
    sid = _spool(tmp_path)
    for attempt in range(1, 6):
        counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path, refuse=True), now=_LATER * attempt)
        assert counts["failed"] == 1 and counts["withdrawn"] == 0
        assert drain.run(str(tmp_path), evaluate=Engine(tmp_path, refuse=True))["failed"] == 0
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid))
    assert header["attempts"] == 5
    assert not [n for n in _notices(tmp_path) if n["status"] == "withdrawn"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_failed_entry_stays_0600(tmp_path):
    sid = _spool(tmp_path)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path, refuse=True))
    assert stat.S_IMODE(os.stat(record.entry_path(str(tmp_path), sid)).st_mode) == 0o600


def test_malformed_entry_is_failed_not_deleted(tmp_path):
    spool = tmp_path / ".coordinator-local" / "ask-spool"
    spool.mkdir(parents=True)
    (spool / "deadbeefdeadbeef.json").write_bytes(b"not a header\n")
    counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert counts["failed"] == 1
    assert (spool / "deadbeefdeadbeef.json").exists()


def test_empty_or_absent_spool_drains_to_zero(tmp_path):
    assert drain.run(str(tmp_path), evaluate=Engine(tmp_path)) == _counts()


def test_unsafe_session_id_writes_no_notice_outside_the_notices_dir(tmp_path):
    sid, _ = record.spool_ask(
        str(tmp_path), _payload(sid="../evil"), session_id="../evil", tool_use_id="tu1", reason="r"
    )
    counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert counts["minted"] == 1 and counts["notified"] == 0
    assert not (tmp_path / ".coordinator-local" / "evil.jsonl").exists()


def test_run_on_an_empty_spool_drains_nothing(tmp_path):
    assert drain.run(str(tmp_path)) == _counts()


def test_run_executes_queued_remote_failover_and_leaves_counts_unchanged(tmp_path, monkeypatch):
    from coordinator_core.remote_engine import background

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "sh"))
    seen = []
    monkeypatch.setattr(
        "coordinator_core.remote_engine.fallback.try_remote",
        lambda op, params: seen.append((op, params)) or {"served_by": "far", "reply": {"ok": 1}},
    )
    key = background.launch("session.peer_roster", {"a": 1})
    assert drain.run(str(tmp_path)) == _counts()
    assert seen == [("session.peer_roster", {"a": 1})]
    assert background.read_handle(key)["status"] == "done"


SIZING = "state/sizings/2026-11/s1.yaml"
PLAN = "docs/plans/2026-11/p1.md"


def _sizing_payload(tuid, sizing=SIZING, sid="sess1"):
    return json.dumps(
        {
            "tool_name": "Workflow",
            "session_id": sid,
            "tool_use_id": tuid,
            "tool_input": {"name": "ask", "args": {"sizing": sizing}},
        }
    ).encode()


def _spool_sizing(root, tuid, sizing=SIZING, sid="sess1"):
    spool_id, created = record.spool_ask(
        str(root), _sizing_payload(tuid, sizing, sid), session_id=sid, tool_use_id=tuid, reason="engine_unreachable"
    )
    assert created
    return spool_id


def _write_sizing(root, plan=PLAN, register=None):
    path = root / SIZING
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"schema": "sizing-object"}
    if plan:
        doc["plan"] = plan
    if register is not None:
        doc["requirement_register"] = {"rows": register}
    path.write_text(json.dumps(doc), encoding="utf-8")


def _write_plan(root, dispositions, rel=PLAN):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = "".join(f"- id: C{n}\n  title: t\n  disposition: {d}\n" for n, d in enumerate(dispositions, 1))
    path.write_text(f"# P\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n", encoding="utf-8")


def _no_popen(monkeypatch):
    import subprocess

    def boom(*a, **k):
        raise AssertionError("the drain spawned a process")

    monkeypatch.setattr(subprocess, "Popen", boom)


def test_two_entries_of_one_sizing_mint_once_and_the_second_coalesces(tmp_path):
    _write_sizing(tmp_path)
    _write_plan(tmp_path, ["open"])
    first = _spool_sizing(tmp_path, "tuA")
    second = _spool_sizing(tmp_path, "tuB")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 1
    assert counts["minted"] == 1 and counts["coalesced"] == 1 and counts["notified"] == 2
    a, _ = record.read_entry(record.entry_path(str(tmp_path), first, record.MINTED_SUFFIX))
    b, _ = record.read_entry(record.entry_path(str(tmp_path), second, record.MINTED_SUFFIX))
    assert b["coalesced_into"] == a["run_id"] == b["run_id"] and "coalesced_into" not in a
    statuses = sorted(n["status"] for n in _notices(tmp_path))
    assert statuses == ["coalesced", "minted"]
    sub = tmp_path / "scratch" / "warp" / a["run_id"] / "submission.json"
    assert json.loads(sub.read_text())["spool_id"] == a["spool_id"]


def test_a_duplicate_spooled_during_the_mint_coalesces_in_the_same_drain(tmp_path):
    _write_sizing(tmp_path)
    _write_plan(tmp_path, ["open"])
    first = _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    late: list = []

    def mint_then_spool_the_refire(payload):
        envelope = engine(payload)
        if not late:
            late.append(_spool_sizing(tmp_path, "tuB"))
        return envelope

    counts = drain.run(str(tmp_path), evaluate=mint_then_spool_the_refire)
    assert engine.calls == 1
    assert counts["minted"] == 1 and counts["coalesced"] == 1
    a, _ = record.read_entry(record.entry_path(str(tmp_path), first, record.MINTED_SUFFIX))
    b, _ = record.read_entry(record.entry_path(str(tmp_path), late[0], record.MINTED_SUFFIX))
    assert b["coalesced_into"] == a["run_id"] == b["run_id"] and "coalesced_into" not in a
    assert record.list_pending(str(tmp_path)) == []


def test_entries_spooled_while_draining_are_taken_in_at_most_max_passes(tmp_path):
    _write_sizing(tmp_path, plan=None)
    others = []
    for n in range(drain._MAX_PASSES + 2):
        path = f"state/sizings/2026-11/late{n}.yaml"
        (tmp_path / path).write_text(json.dumps({"schema": "sizing-object"}), encoding="utf-8")
        others.append(path)
    _spool_sizing(tmp_path, "tu0")
    engine = Engine(tmp_path)

    def mint_then_spool_another(payload):
        envelope = engine(payload)
        _spool_sizing(tmp_path, f"tu{engine.calls}", sizing=others[engine.calls - 1])
        return envelope

    counts = drain.run(str(tmp_path), evaluate=mint_then_spool_another)
    assert counts["minted"] == drain._MAX_PASSES
    assert len(record.list_pending(str(tmp_path))) == 1
    drain.run(str(tmp_path), evaluate=engine)
    assert record.list_pending(str(tmp_path)) == []


def test_a_duplicate_refire_spooled_during_the_last_pass_coalesces_in_that_drain(tmp_path):
    _write_sizing(tmp_path, plan=None)
    _write_plan(tmp_path, ["open"])
    others = []
    for n in range(drain._MAX_PASSES):
        path = f"state/sizings/2026-11/late{n}.yaml"
        (tmp_path / path).write_text(json.dumps({"schema": "sizing-object"}), encoding="utf-8")
        others.append(path)
    first = _spool_sizing(tmp_path, "tu0")
    engine = Engine(tmp_path)
    refire: list = []

    def mint_then_spool(payload):
        envelope = engine(payload)
        if engine.calls < drain._MAX_PASSES:
            _spool_sizing(tmp_path, f"tu{engine.calls}", sizing=others[engine.calls - 1])
        else:
            refire.append(_spool_sizing(tmp_path, "tuRefire"))
            _spool_sizing(tmp_path, "tuOther", sizing=others[-1])
        return envelope

    counts = drain.run(str(tmp_path), evaluate=mint_then_spool)
    assert counts["minted"] == drain._MAX_PASSES and counts["coalesced"] == 1
    a, _ = record.read_entry(record.entry_path(str(tmp_path), first, record.MINTED_SUFFIX))
    b, _ = record.read_entry(record.entry_path(str(tmp_path), refire[0], record.MINTED_SUFFIX))
    assert b["coalesced_into"] == a["run_id"]
    assert len(record.list_pending(str(tmp_path))) == 1


def test_a_refire_spooled_after_the_last_pending_listing_coalesces_in_that_drain(tmp_path, monkeypatch):
    _write_sizing(tmp_path, plan=None)
    _write_plan(tmp_path, ["open"])
    first = _spool_sizing(tmp_path, "tu0")
    refire: list = []
    listings: list = []
    real_list = record.list_pending

    def counting_list(root):
        listings.append(len(refire))
        return real_list(root)

    def tail_spools_refire(root=None):
        refire.append(_spool_sizing(tmp_path, "tuRefire"))

    monkeypatch.setattr(record, "list_pending", counting_list)
    monkeypatch.setattr(drain, "_drain_remote_failover", tail_spools_refire)
    counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert counts["minted"] == 1 and counts["coalesced"] == 1
    a, _ = record.read_entry(record.entry_path(str(tmp_path), first, record.MINTED_SUFFIX))
    b, _ = record.read_entry(record.entry_path(str(tmp_path), refire[0], record.MINTED_SUFFIX))
    assert b["coalesced_into"] == a["run_id"]
    assert real_list(str(tmp_path)) == []
    assert listings[-1] == 1  # the last listing came after the tail spooled the refire


def test_a_refire_spooled_after_the_last_listing_of_another_key_stays_pending(tmp_path, monkeypatch):
    _write_sizing(tmp_path, plan=None)
    _write_plan(tmp_path, ["open"])
    other = "state/sizings/2026-11/unheld.yaml"
    (tmp_path / other).write_text(json.dumps({"schema": "sizing-object"}), encoding="utf-8")
    _spool_sizing(tmp_path, "tu0")
    monkeypatch.setattr(drain, "_drain_remote_failover", lambda root=None: _spool_sizing(tmp_path, "tuOther", sizing=other))
    counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert counts["minted"] == 1 and counts["coalesced"] == 0
    assert len(record.list_pending(str(tmp_path))) == 1


def test_a_late_refire_of_a_sizing_whose_live_run_this_drain_never_minted_is_withdrawn_in_that_drain(tmp_path, monkeypatch):
    _write_sizing(tmp_path, plan=None)
    other = "state/sizings/2026-11/other.yaml"
    (tmp_path / other).write_text(json.dumps({"schema": "sizing-object"}), encoding="utf-8")
    _spool_sizing(tmp_path, "tu0", sizing=other)
    run_id = "ask-20261104T150000-eeeeee"
    refire: list = []

    def tail_launches_the_run_and_spools_the_refire(root=None):
        _live_refire(tmp_path, run_id)
        refire.append(_spool_sizing(tmp_path, "tuRefire", sizing=str(tmp_path / SIZING)))

    monkeypatch.setattr(drain, "_drain_remote_failover", tail_launches_the_run_and_spools_the_refire)
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 1 and counts["minted"] == 1 and counts["withdrawn"] == 1 and counts["coalesced"] == 0
    header = _withdrawn(tmp_path, refire[0])
    assert header["superseded_by"] == run_id and run_id in header["withdraw_reason"]
    assert record.list_pending(str(tmp_path)) == []


def test_a_late_refire_of_a_sizing_with_no_live_run_stays_pending(tmp_path, monkeypatch):
    _write_sizing(tmp_path, plan=None)
    other = "state/sizings/2026-11/other.yaml"
    (tmp_path / other).write_text(json.dumps({"schema": "sizing-object"}), encoding="utf-8")
    _spool_sizing(tmp_path, "tu0", sizing=other)
    monkeypatch.setattr(drain, "_drain_remote_failover", lambda root=None: _spool_sizing(tmp_path, "tuRefire", sizing=str(tmp_path / SIZING)))
    counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert counts["minted"] == 1 and counts["coalesced"] == 0
    assert len(record.list_pending(str(tmp_path))) == 1


def test_entries_of_different_sizings_each_mint(tmp_path):
    _write_sizing(tmp_path, plan=None)
    other = "state/sizings/2026-11/s2.yaml"
    (tmp_path / other).write_text(json.dumps({"schema": "sizing-object"}), encoding="utf-8")
    _spool_sizing(tmp_path, "tuA")
    _spool_sizing(tmp_path, "tuB", sizing=other)
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 2 and counts["minted"] == 2 and counts["coalesced"] == 0


def test_entry_of_a_sizing_an_earlier_drain_minted_coalesces_on_sizing_rel(tmp_path):
    _write_sizing(tmp_path, plan=None)
    _write_submission(tmp_path, "ask-20261104T150000-dddddd", session_id="other", tool_use_id="zz", sizing_rel=SIZING)
    sid = _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 0 and counts["coalesced"] == 1 and counts["minted"] == 0
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert header["coalesced_into"] == "ask-20261104T150000-dddddd"
    sub = tmp_path / "scratch" / "warp" / "ask-20261104T150000-dddddd" / "submission.json"
    assert "spool_id" not in json.loads(sub.read_text())


def _live_refire(root, run_id, sizing=SIZING, live=True):
    """A refired run under an older run dir: its dir mtime is past the drain's lookback; a live token when `live`."""
    import subprocess

    from coordinator_core.ops.dispatch_emit import run_token

    git_setup.run(["git", "init", "-q", str(root)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _write_submission(root, run_id, session_id="other", tool_use_id="zz", sizing_rel=sizing)
    old = time.time() - 6 * 3600
    os.utime(root / "scratch" / "warp" / run_id, (old, old))
    if live:
        run_token.mint(root, run_id, "scratch/warp/x.js", session_id="other", sizing_rel=sizing)


def test_spool_of_a_sizing_whose_refired_run_is_live_is_withdrawn_naming_the_run_with_no_second_launch(tmp_path):
    _write_sizing(tmp_path, plan=None)
    run_id = "ask-20261104T150000-eeeeee"
    _live_refire(tmp_path, run_id)
    sid = _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 0 and counts["withdrawn"] == 1 and counts["minted"] == 0 and counts["coalesced"] == 0
    header = _withdrawn(tmp_path, sid)
    assert header["superseded_by"] == run_id and run_id in header["withdraw_reason"]
    assert [(n["status"], n["run_id"]) for n in _notices(tmp_path)] == [("withdrawn", run_id)]


def test_example_game_repo_fb_spooled_sizing_refire_while_an_immediate_retry_already_started_the_run_is_withdrawn(tmp_path):
    _write_sizing(tmp_path, plan=None)
    run_id = "ask-20261104T150000-bbbbbb"
    _live_refire(tmp_path, run_id)
    now = time.time()
    os.utime(tmp_path / "scratch" / "warp" / run_id, (now, now))
    sid = _spool_sizing(tmp_path, "tuRefire")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 0 and counts["withdrawn"] == 1 and counts["minted"] == 0
    assert _withdrawn(tmp_path, sid)["superseded_by"] == run_id


def test_a_spooled_sizing_whose_run_holds_no_live_token_is_not_withdrawn_by_the_live_run_dedupe(tmp_path):
    _write_sizing(tmp_path, plan=None)
    _live_refire(tmp_path, "ask-20261104T150000-cccccc", live=False)
    now = time.time()
    os.utime(tmp_path / "scratch" / "warp" / "ask-20261104T150000-cccccc", (now, now))
    _spool_sizing(tmp_path, "tuA")
    counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert counts["withdrawn"] == 0 and counts["coalesced"] == 1


def _write_halt(root, run_id, at=None):
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    d = record_dir(root, run_id)
    d.mkdir(parents=True, exist_ok=True)
    marker = d / halted_run.HALTED_FILE
    marker.write_text(json.dumps({"status": halted_run.STATUS_HALTED, "run_id": run_id}), encoding="utf-8")
    if at is not None:
        os.utime(marker, (at, at))


def test_a_refire_of_a_sizing_whose_live_token_holder_is_halted_mints_and_is_not_withdrawn(tmp_path):
    _write_sizing(tmp_path, plan=None)
    run_id = "ask-20261104T150000-aaaaaa"
    _live_refire(tmp_path, run_id)
    _write_halt(tmp_path, run_id)
    sid = _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 1 and counts["minted"] == 1 and counts["withdrawn"] == 0 and counts["coalesced"] == 0
    assert not os.path.exists(record.entry_path(str(tmp_path), sid, record.WITHDRAWN_SUFFIX))


def test_a_sizing_refire_of_an_abandoned_only_ask_is_minted_never_withdrawn_as_superseded(tmp_path):
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    _write_sizing(tmp_path, plan=None)
    run_id = "ask-20261104T150000-aaaaab"
    _live_refire(tmp_path, run_id)
    marker = record_dir(tmp_path, run_id) / halted_run.HALTED_FILE
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps({"status": halted_run.STATUS_HALTED, "run_id": run_id, "reason": "minted-run-abandoned-by-em"}),
        encoding="utf-8",
    )
    os.utime(marker, (time.time() - 3600, time.time() - 3600))
    sid = _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 1 and counts["minted"] == 1 and counts["withdrawn"] == 0 and counts["coalesced"] == 0
    assert not os.path.exists(record.entry_path(str(tmp_path), sid, record.WITHDRAWN_SUFFIX))
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert header["run_id"] != run_id
    assert [n["status"] for n in _notices(tmp_path)] == ["minted"]


def test_a_refire_whose_holder_was_resumed_after_its_halt_still_coalesces_and_is_withdrawn(tmp_path):
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    _write_sizing(tmp_path, plan=None)
    run_id = "ask-20261104T150000-aaaaac"
    _live_refire(tmp_path, run_id)
    marker = record_dir(tmp_path, run_id) / halted_run.HALTED_FILE
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"status": halted_run.STATUS_RESUMED, "run_id": run_id}), encoding="utf-8")
    sid = _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 0 and counts["withdrawn"] == 1 and counts["minted"] == 0
    assert _withdrawn(tmp_path, sid)["superseded_by"] == run_id


def test_a_refire_whose_holder_has_a_corrupt_halt_marker_is_still_held_and_withdrawn(tmp_path):
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    _write_sizing(tmp_path, plan=None)
    run_id = "ask-20261104T150000-aaaaae"
    _live_refire(tmp_path, run_id)
    marker = record_dir(tmp_path, run_id) / halted_run.HALTED_FILE
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("{not json", encoding="utf-8")
    assert drain._run_not_live(tmp_path, run_id) is False
    sid = _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 0 and counts["withdrawn"] == 1
    assert _withdrawn(tmp_path, sid)["superseded_by"] == run_id


def test_the_abandoned_refire_replay_benchmark_ends_without_a_silent_withdraw(tmp_path, monkeypatch):
    from coordinator_core.benchmarks import abandoned_refire_replay as replay

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    result = replay.replay(tmp_path / "repo")
    assert result["silent_withdraw"] is False and result["outcome"] in ("minted", "noticed")


def test_a_spool_row_never_yields_to_the_run_it_already_names_or_stamped(tmp_path):
    run_id = "ask-20261104T150000-aaaaad"
    _write_submission(tmp_path, run_id, session_id="other", spool_id="sidX")
    assert drain._is_own_run(tmp_path, "sidX", {}, run_id)
    assert drain._is_own_run(tmp_path, "sidY", {"run_id": run_id}, run_id)
    assert drain._is_own_run(tmp_path, "sidY", {"coalesced_into": run_id}, run_id)
    assert not drain._is_own_run(tmp_path, "sidY", {}, run_id)


def _resume_script_reply(script_path, **hso_extra):
    return lambda payload: {"hookSpecificOutput": {
        "permissionDecision": "allow", "updatedInput": {"scriptPath": script_path},
        "permissionDecisionReason": "Engine submission: emitted resume-script.workflow.mjs this call.", **hso_extra}}


def _recovery_payload(**args):
    return {"session_id": "sess1", "tool_use_id": "tuR", "tool_input": {"name": "ask", "args": args}}


def test_a_recovery_resume_script_reply_mints_the_predecessor_run(tmp_path):
    pred = "ask-20261104T150000-aaaaaa"
    (tmp_path / "scratch" / "warp" / pred).mkdir(parents=True)
    script = str(tmp_path / "scratch" / "warp" / pred / "resume-script.workflow.mjs").replace("/", "\\")
    got = drain._mint(tmp_path, {"recovery_event": {}}, _recovery_payload(), _resume_script_reply(script), set())
    assert got == pred


def test_a_recovery_reply_resolves_the_run_from_the_hso_run_keys(tmp_path):
    from coordinator_core.hooks._engine_ask_gates import PREDECESSOR_RUN_KEY

    pred = "ask-20261104T150000-aaaaab"
    evaluate = _resume_script_reply("x", **{PREDECESSOR_RUN_KEY: pred})
    assert drain._mint(tmp_path, {"recovery_event": {}}, _recovery_payload(), evaluate, set()) == pred


def test_a_non_recovery_resume_script_reply_is_still_refused(tmp_path):
    pred = "ask-20261104T150000-aaaaaa"
    (tmp_path / "scratch" / "warp" / pred).mkdir(parents=True)
    script = str(tmp_path / "scratch" / "warp" / pred / "resume-script.workflow.mjs")
    with pytest.raises(drain._Refused, match="named no run"):
        drain._mint(tmp_path, {}, _recovery_payload(), _resume_script_reply(script), set())


def test_a_recovery_script_path_outside_a_run_dir_is_still_refused(tmp_path):
    bad = [
        str(tmp_path / "scratch" / "warp" / "ask-20261104T150000-aaaaaa" / "resume-script.workflow.mjs"),  # dir absent
        str(tmp_path / "scratch" / "warp" / "not-a-run" / "resume-script.workflow.mjs"),
        str(tmp_path / "scratch" / "warp" / "ask-20261104T150000-aaaaaa" / "other.workflow.mjs"),
    ]
    (tmp_path / "scratch" / "warp" / "not-a-run").mkdir(parents=True)
    (tmp_path / "scratch" / "warp" / "ask-20261104T150000-aaaaaa").mkdir(parents=True)
    for script in bad[1:]:
        with pytest.raises(drain._Refused, match="named no run"):
            drain._mint(tmp_path, {"recovery_event": {}}, _recovery_payload(), _resume_script_reply(script), set())
    (tmp_path / "scratch" / "warp" / "ask-20261104T150000-aaaaaa").rmdir()
    with pytest.raises(drain._Refused, match="named no run"):
        drain._mint(tmp_path, {"recovery_event": {}}, _recovery_payload(), _resume_script_reply(bad[0]), set())


def test_a_named_no_run_refusal_is_withdrawn_at_the_cap_with_the_run_and_the_engine_ask_route(tmp_path):
    _write_sizing(tmp_path, plan=None)
    sid = _spool_sizing(tmp_path, "tuA")
    header, payload = record.read_entry(record.entry_path(str(tmp_path), sid))
    drain._rewrite(record.entry_path(str(tmp_path), sid), {**header, "attempts": drain.NAMED_NO_RUN_CAP - 2}, payload)

    def no_run(payload):
        return {"hookSpecificOutput": {"permissionDecision": "allow", "updatedInput": {"scriptPath": "x"},
                                       "permissionDecisionReason": "Submitted."}}

    counts = drain.run(str(tmp_path), evaluate=no_run)
    assert counts["failed"] == 1 and counts["withdrawn"] == 0
    header, payload = record.read_entry(record.entry_path(str(tmp_path), sid))
    assert header["attempts"] == drain.NAMED_NO_RUN_CAP - 1
    drain._rewrite(record.entry_path(str(tmp_path), sid), {**header, "next_attempt_at": 0}, payload)
    counts = drain.run(str(tmp_path), evaluate=no_run)
    assert counts["withdrawn"] == 1 and counts["minted"] == 0
    assert "named no run" in _withdrawn(tmp_path, sid)["withdraw_reason"]
    final = [n for n in _notices(tmp_path) if n["status"] == "withdrawn"]
    assert len(final) == 1 and final[0]["run_id"] == sid
    assert "engine-ask" in final[0]["remedy"] and "{sizing: " + SIZING + "}" in final[0]["remedy"]


def test_an_allowed_ask_naming_no_run_is_retried_and_noticed_never_withdrawn(tmp_path):
    _write_sizing(tmp_path, plan=None)
    sid = _spool_sizing(tmp_path, "tuA")

    def no_run(payload):
        return {"hookSpecificOutput": {"permissionDecision": "allow", "updatedInput": {"scriptPath": "x"},
                                       "permissionDecisionReason": "Submitted."}}

    counts = drain.run(str(tmp_path), evaluate=no_run)
    assert counts["failed"] == 1 and counts["withdrawn"] == 0 and counts["minted"] == 0
    assert not os.path.exists(record.entry_path(str(tmp_path), sid, record.WITHDRAWN_SUFFIX))
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid))
    assert header["attempts"] == 1 and "named no run" in header["last_error"] and header["next_attempt_at"] > time.time()
    (n,) = _notices(tmp_path)
    assert n["status"] == "failed" and "named no run" in n["error"]


def _at_minted(root, run_id, age_s, *, quiet=True):
    """The run's stage record at `minted`, stamped `age_s` ago; `quiet` ages every artifact the activity walk sees."""
    from datetime import datetime, timezone

    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at

    then = time.time() - age_s
    rec = record_dir(root, run_id)
    rec.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rec, "minted", now=datetime.fromtimestamp(then, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    if quiet:
        scratch = root / "scratch" / "warp" / run_id
        for path in (*scratch.iterdir(), scratch):
            os.utime(path, (then, then))


def _chained_child(root, parent, age_s):
    from datetime import datetime, timezone

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, write_run_stage_at

    then = time.time() - age_s
    child = root / RECORD_DIR_ROOT / "warp-child-20261122T140000-abcdef"
    child.mkdir(parents=True)
    (child / "run.json").write_text(json.dumps({"chain_parent": parent}), encoding="utf-8")
    write_run_stage_at(child, "staged", now=datetime.fromtimestamp(then, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    for path in (*child.iterdir(), child):
        os.utime(path, (then, then))


STALE_S = drain.MINTED_DISPATCH_DEADLINE_SECONDS + 3600


def test_a_refire_of_a_sizing_whose_live_token_holder_is_stuck_at_minted_mints_and_is_not_withdrawn(tmp_path):
    _write_sizing(tmp_path, plan=None)
    run_id = "ask-20261104T150000-aaaabb"
    _live_refire(tmp_path, run_id)
    _at_minted(tmp_path, run_id, STALE_S)
    sid = _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 1 and counts["minted"] == 1 and counts["withdrawn"] == 0 and counts["coalesced"] == 0
    assert not os.path.exists(record.entry_path(str(tmp_path), sid, record.WITHDRAWN_SUFFIX))


def test_a_duplicate_refire_beside_a_stuck_minted_holder_mints_once_and_dedupes_onto_it(tmp_path):
    _write_sizing(tmp_path, plan=None)
    run_id = "ask-20261104T150000-aaaabc"
    _live_refire(tmp_path, run_id)
    _at_minted(tmp_path, run_id, STALE_S)
    _spool_sizing(tmp_path, "tuA")
    _spool_sizing(tmp_path, "tuB")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 1 and counts["minted"] == 1 and counts["withdrawn"] == 0 and counts["coalesced"] == 1


@pytest.mark.parametrize("age_s,child_age_s", [(10, None), (STALE_S, 30)])
def test_a_fresh_minted_holder_or_one_with_an_active_chained_child_still_supersedes(tmp_path, age_s, child_age_s):
    _write_sizing(tmp_path, plan=None)
    run_id = "ask-20261104T150000-aaaabd"
    _live_refire(tmp_path, run_id)
    _at_minted(tmp_path, run_id, age_s)
    if child_age_s is not None:
        _chained_child(tmp_path, run_id, child_age_s)
    sid = _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 0 and counts["withdrawn"] == 1 and counts["minted"] == 0
    assert _withdrawn(tmp_path, sid)["superseded_by"] == run_id


def test_spool_of_a_sizing_whose_old_run_holds_no_live_token_still_mints(tmp_path):
    _write_sizing(tmp_path, plan=None)
    _live_refire(tmp_path, "ask-20261104T150000-eeeeee", live=False)
    _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 1 and counts["minted"] == 1 and counts["coalesced"] == 0


def test_bare_asks_do_not_coalesce(tmp_path):
    _spool(tmp_path, tuid="tuA")
    _spool(tmp_path, tuid="tuB")
    engine = Engine(tmp_path)
    assert drain.run(str(tmp_path), evaluate=engine)["minted"] == 2


def _spool_ask(root, tuid, text, sid="sess1"):
    payload = json.dumps(
        {"tool_name": "Workflow", "session_id": sid, "tool_use_id": tuid, "tool_input": {"name": "ask", "args": text}}
    ).encode()
    spool_id, created = record.spool_ask(
        str(root), payload, session_id=sid, tool_use_id=tuid, reason="engine_unreachable"
    )
    assert created
    return spool_id


def _token_of_ask(root, run_id, text, session="sess1", minted_at=None):
    """A live run token recording `text`'s normalized ask hash, as the submit hook's marker mint writes it."""
    import subprocess

    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.extant_work import normalized_ask_hash

    git_setup.run(["git", "init", "-q", str(root)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    (root / "scratch" / "warp" / run_id).mkdir(parents=True, exist_ok=True)
    run_token.mint(
        root, run_id, f"scratch/warp/{run_id}.workflow.mjs", session_id=session, marker=True,
        ask_sha256=normalized_ask_hash(text),
    )
    if minted_at is not None:
        path = run_token._record_path(root, run_id)
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec["minted_at"] = minted_at
        path.write_text(json.dumps(rec, sort_keys=True), encoding="utf-8")


def test_bare_ask_whose_session_already_holds_the_same_normalized_ask_coalesces_with_no_mint(tmp_path):
    run_id = "ask-20261104T160000-ffffff"
    _token_of_ask(tmp_path, run_id, "Fix the  drain  bug")
    sid = _spool_ask(tmp_path, "tuRetry", "fix the drain BUG")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 0 and counts["coalesced"] == 1 and counts["minted"] == 0
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert header["coalesced_into"] == run_id == header["run_id"]
    assert [n["status"] for n in _notices(tmp_path)] == ["coalesced"]


def test_bare_ask_of_another_text_still_mints_and_the_same_text_of_any_session_or_age_is_superseded(tmp_path):
    _token_of_ask(tmp_path, "ask-20261104T160001-aaaaaa", "fix the drain bug", session="other")
    _token_of_ask(tmp_path, "ask-20261104T160002-bbbbbb", "a different ask")
    _token_of_ask(tmp_path, "ask-20261104T160003-cccccc", "stale ask", minted_at=time.time() - 3600)
    for rid in ("ask-20261104T160002-bbbbbb", "ask-20261104T160003-cccccc"):
        _write_submission(tmp_path, rid, session_id="sess1", tool_use_id="old-" + rid)
    sid_a = _spool_ask(tmp_path, "tuA", "fix the drain bug")
    _spool_ask(tmp_path, "tuB", "fix the drain bug now")
    sid_c = _spool_ask(tmp_path, "tuC", "stale ask")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 1 and counts["minted"] == 1 and counts["coalesced"] == 0 and counts["withdrawn"] == 2
    assert _withdrawn(tmp_path, sid_a)["superseded_by"] == "ask-20261104T160001-aaaaaa"
    assert _withdrawn(tmp_path, sid_c)["superseded_by"] == "ask-20261104T160003-cccccc"


def test_a_halted_or_failed_run_recording_the_same_ask_never_supersedes_and_the_ask_fires(tmp_path):
    halted, failed, live = "ask-20261104T160010-aaaaaa", "ask-20261104T160011-bbbbbb", "ask-20261104T160012-cccccc"
    _token_of_ask(tmp_path, halted, "halted ask text", session="other")
    _token_of_ask(tmp_path, failed, "failed ask text", session="other")
    _token_of_ask(tmp_path, live, "live ask text", session="other")
    _write_halt(tmp_path, halted)
    _write_halt(tmp_path, failed)
    sid_halted = _spool_ask(tmp_path, "tuH", "halted ask text")
    sid_failed = _spool_ask(tmp_path, "tuF", "failed ask text")
    sid_live = _spool_ask(tmp_path, "tuL", "live ask text")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 2 and counts["minted"] == 2 and counts["withdrawn"] == 1 and counts["coalesced"] == 0, counts
    for sid in (sid_halted, sid_failed):
        assert not os.path.exists(record.entry_path(str(tmp_path), sid, record.WITHDRAWN_SUFFIX))
    assert _withdrawn(tmp_path, sid_live)["superseded_by"] == live


def test_a_bare_ask_whose_same_ask_run_is_stuck_at_minted_fires_while_a_fresh_one_supersedes(tmp_path):
    stuck, fresh = "ask-20261104T160020-aaaaaa", "ask-20261104T160021-bbbbbb"
    _token_of_ask(tmp_path, stuck, "stuck ask text", session="other")
    _token_of_ask(tmp_path, fresh, "fresh ask text", session="other")
    _at_minted(tmp_path, stuck, STALE_S)
    _at_minted(tmp_path, fresh, 10)
    sid_stuck = _spool_ask(tmp_path, "tuS", "stuck ask text")
    sid_fresh = _spool_ask(tmp_path, "tuF", "fresh ask text")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 1 and counts["minted"] == 1 and counts["withdrawn"] == 1, counts
    assert not os.path.exists(record.entry_path(str(tmp_path), sid_stuck, record.WITHDRAWN_SUFFIX))
    assert _withdrawn(tmp_path, sid_fresh)["superseded_by"] == fresh


def _withdrawn(root, sid):
    header, _ = record.read_entry(record.entry_path(str(root), sid, record.WITHDRAWN_SUFFIX))
    return header


def test_absent_sizing_withdraws_with_a_notice_and_no_mint(tmp_path, monkeypatch):
    _no_popen(monkeypatch)
    sid = _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 0 and counts["withdrawn"] == 1 and counts["minted"] == 0 and counts["notified"] == 1
    assert _withdrawn(tmp_path, sid)["withdraw_reason"].startswith("stale: ")
    assert not os.path.exists(record.entry_path(str(tmp_path), sid, record.CLAIMED_SUFFIX))
    (n,) = _notices(tmp_path)
    assert n["status"] == "withdrawn" and n["reason"].startswith("stale: ")


def test_plan_edge_naming_an_absent_file_withdraws(tmp_path, monkeypatch):
    _no_popen(monkeypatch)
    _write_sizing(tmp_path)
    sid = _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    assert drain.run(str(tmp_path), evaluate=engine)["withdrawn"] == 1
    assert engine.calls == 0 and "stale: plan" in _withdrawn(tmp_path, sid)["withdraw_reason"]


def test_month_dir_plan_edge_with_no_plan_anywhere_withdraws(tmp_path, monkeypatch):
    _no_popen(monkeypatch)
    _write_sizing(tmp_path, plan="docs/plans/2026-11/2026-11-09-p1.md")
    sid = _spool_sizing(tmp_path, "tuA")
    assert drain.run(str(tmp_path), evaluate=Engine(tmp_path))["withdrawn"] == 1
    assert "stale: plan docs/plans/2026-11/2026-11-09-p1.md is gone" in _withdrawn(tmp_path, sid)["withdraw_reason"]


def test_all_closed_spine_withdraws(tmp_path, monkeypatch):
    _no_popen(monkeypatch)
    _write_sizing(tmp_path)
    _write_plan(tmp_path, ["coded", "wont_do"])
    sid = _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    assert drain.run(str(tmp_path), evaluate=engine)["withdrawn"] == 1
    assert engine.calls == 0 and "every row closed" in _withdrawn(tmp_path, sid)["withdraw_reason"]


def test_open_row_sizing_without_plan_edge_and_resumable_cases_are_not_stale(tmp_path):
    _write_sizing(tmp_path)
    _write_plan(tmp_path, ["coded", "open"])
    _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    assert drain.run(str(tmp_path), evaluate=engine)["minted"] == 1

    _write_sizing(tmp_path, plan=None)
    _spool_sizing(tmp_path, "tuB", sid="sess2")
    assert drain.run(str(tmp_path), evaluate=engine)["withdrawn"] == 0


def test_all_closed_spine_with_a_rulable_register_row_or_halt_pointer_still_resumes(tmp_path):
    _write_plan(tmp_path, ["coded"])
    _write_sizing(tmp_path, register=[{"id": "R1", "status": "open"}])
    _spool_sizing(tmp_path, "tuA")
    engine = Engine(tmp_path)
    assert drain.run(str(tmp_path), evaluate=engine)["minted"] == 1

    _write_sizing(tmp_path)
    from coordinator_core.ops.dispatch_emit import ask_contract

    halt = ask_contract.ledger_halt_path(tmp_path, PLAN)
    halt.parent.mkdir(parents=True)
    halt.write_text("{}", encoding="utf-8")
    _spool_sizing(tmp_path, "tuB", sid="sess2")
    assert drain.run(str(tmp_path), evaluate=engine)["withdrawn"] == 0


def test_a_run_whose_scratch_dir_was_cleared_is_not_gone_while_its_record_stands(tmp_path):
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    run_id = "ask-20261104T150000-eeeeee"
    assert drain._stale_reason(tmp_path, f"run:{run_id}") == f"run {run_id} is gone"
    (tmp_path / RECORD_DIR_ROOT / run_id).mkdir(parents=True)
    assert drain._stale_reason(tmp_path, f"run:{run_id}") is None


def test_run_key_entry_for_a_gone_run_withdraws(tmp_path):
    payload = json.dumps(
        {
            "tool_name": "Workflow",
            "session_id": "sess1",
            "tool_use_id": "tuA",
            "tool_input": {"name": "ask", "args": {"resume_run_id": "ask-20261104T150000-eeeeee"}},
        }
    ).encode()
    sid, _ = record.spool_ask(str(tmp_path), payload, session_id="sess1", tool_use_id="tuA", reason="r")
    engine = Engine(tmp_path)
    assert drain.run(str(tmp_path), evaluate=engine)["withdrawn"] == 1
    assert engine.calls == 0 and "is gone" in _withdrawn(tmp_path, sid)["withdraw_reason"]


def test_a_failover_drain_error_never_fails_the_spool_drain(tmp_path, monkeypatch):
    from coordinator_core.remote_engine import background

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(background, "drain_pending", boom)
    assert drain.run(str(tmp_path)) == _counts()


def test_the_spool_drain_runs_the_remote_run_blocker_check_with_its_repo_root(tmp_path, monkeypatch):
    from coordinator_core.remote_engine import background

    seen: list = []
    monkeypatch.setattr(background, "check_remote_runs", lambda root, **k: seen.append(Path(root)) or 0)
    drain.run(str(tmp_path))
    assert seen == [tmp_path]


def test_the_spool_drain_caches_a_due_remote_run_blockers_far_status(tmp_path, monkeypatch):
    from coordinator_core.group_em import box_registry
    from coordinator_core.ops.dispatch_emit import blocker_check, stage_wait
    from coordinator_core.remote_engine import background

    ref = "ask-20261127T000000-aaaaaa"
    write_checkout_head(tmp_path)
    monkeypatch.setattr(box_registry, "read_boxes", lambda: [{"box_id": "far"}])
    monkeypatch.setattr(background, "_query_box", lambda box, r, runner: {"status": "ended", "sha": "b" * 40})
    stage_wait.park(tmp_path, "waiter", [{"kind": "remote_run", "ref": ref, "box": "far"}], [])
    drain.run(str(tmp_path))
    cached = json.loads(blocker_check.remote_result_path(tmp_path, ref).read_text(encoding="utf-8"))
    assert cached["status"] == "ended" and cached["ref"] == ref and cached["box"] == "far"


def test_a_remote_run_blocker_is_not_checked_when_the_drain_passes_no_root(tmp_path, monkeypatch):
    from coordinator_core.group_em import box_registry
    from coordinator_core.ops.dispatch_emit import blocker_check, stage_wait
    from coordinator_core.remote_engine import background

    ref = "ask-20261127T000000-aaaaaa"
    write_checkout_head(tmp_path)
    monkeypatch.setattr(box_registry, "read_boxes", lambda: [{"box_id": "far"}])
    monkeypatch.setattr(background, "_query_box", lambda box, r, runner: {"status": "ended"})
    stage_wait.park(tmp_path, "waiter", [{"kind": "remote_run", "ref": ref, "box": "far"}], [])
    drain._drain_remote_failover()
    assert not blocker_check.remote_result_path(tmp_path, ref).exists()


def _spool_args(root, args, sid="sess1", tuid="tu1"):
    payload = json.dumps(
        {"tool_name": "Workflow", "session_id": sid, "tool_use_id": tuid, "cwd": str(root),
         "tool_input": {"name": "ask", "args": args}}
    ).encode()
    spool_id, created = record.spool_ask(str(root), payload, session_id=sid, tool_use_id=tuid, reason="engine_unreachable")
    assert created
    return spool_id


class _Seen:
    """Wraps the real evaluate with its emit legs stubbed, recording the payload it was handed."""

    def __init__(self):
        self.payloads, self.envelopes = [], []

    def __call__(self, payload):
        from coordinator_core import warp_fire
        from coordinator_core.hooks import submit_engine_ask as mod

        def boom(*a, **k):
            raise RuntimeError("emit reached")

        self.payloads.append(payload)
        payload = {**payload, "tool_input": {**payload["tool_input"], "name": warp_fire.SUBMIT_WORKFLOW_NAME}}
        envelope = mod.evaluate(payload, emit=boom, fanout=boom, launch=boom)
        self.envelopes.append(envelope)
        return envelope


def _reason(envelope):
    return (envelope.get("hookSpecificOutput") or {}).get("permissionDecisionReason") or ""


@pytest.fixture
def _first_turn(monkeypatch):
    from coordinator_core.hooks import submit_engine_ask as mod

    monkeypatch.setattr(mod, "_is_first_turn", lambda _p: True)


def test_replay_names_the_submitting_anchor_repo_so_the_real_evaluate_does_not_refuse(tmp_path, monkeypatch, _first_turn):
    from coordinator_core.bash_guards import _write_bump_applicability as wba

    anchor = tmp_path / "submitting-repo"
    anchor.mkdir()
    monkeypatch.setattr(wba, "launch_anchor_disagreement", lambda *a, **k: (str(anchor), str(tmp_path / "launch")))
    _spool_args(tmp_path, {"ask": "do x"})
    seen = _Seen()
    drain.run(str(tmp_path), evaluate=seen)
    assert seen.payloads[0]["tool_input"]["args"]["repo"] == str(anchor)
    assert "different repos" not in _reason(seen.envelopes[0])


@pytest.mark.parametrize(
    "holders", [("home",), ("home", "elsewhere"), ("elsewhere",), ()], ids=["spool-repo", "both", "foreign-only", "missing"]
)
def test_replay_of_a_relative_sizing_names_the_spool_repo_when_the_session_is_anchored_elsewhere(
    tmp_path, monkeypatch, holders
):
    from coordinator_core.bash_guards import _write_bump_applicability as wba

    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    for repo in (home, elsewhere):
        repo.mkdir()
        write_checkout_head(repo)
    for name in holders:
        path = tmp_path / name / SIZING
        path.parent.mkdir(parents=True)
        path.write_text("id: s1\n", encoding="utf-8")
    monkeypatch.setattr(wba, "resolve_launch_anchor", lambda *a, **k: str(elsewhere))
    monkeypatch.setattr(wba, "launch_anchor_disagreement", lambda *a, **k: None)
    spool_id = _spool_args(home, {"sizing": SIZING})
    seen, got = Engine(home), []
    counts = drain.run(str(home), evaluate=lambda p: got.append(p) or seen(p))
    if "home" not in holders:
        assert got == [] and seen.calls == 0
        assert counts["withdrawn"] == 1 and counts["minted"] == 0
        assert _withdrawn(home, spool_id)["withdraw_reason"].startswith(f"stale: sizing {SIZING} is gone")
        return
    assert len(got) == 1
    assert got[0]["tool_input"]["args"].get("repo") == str(home.resolve())


class _SubmitIntercepted(Exception):
    """Stop as soon as the submit hook's root has resolved."""


@pytest.fixture
def checkouts(tmp_path):
    roots = {name: write_checkout_head(tmp_path / name) for name in ("home", "foreign")}
    for name, files in (("home", ("example", "both")), ("foreign", ("both", "decoy"))):
        sizings = roots[name] / "state" / "sizings"
        sizings.mkdir(parents=True)
        for stem in files:
            (sizings / f"{stem}.yaml").write_text(f"id: {name}\n", encoding="utf-8")
    return roots


@pytest.mark.parametrize(
    "project, primary, explicit, sizing, expected",
    [
        pytest.param(None, None, None, "example", "home", id="no-env"),
        pytest.param("foreign", "home", None, "example", "home", id="primary-anchor"),
        pytest.param("foreign", None, "home", "example", "home", id="explicit-home"),
        pytest.param("home", "home", "foreign", "example", "foreign", id="explicit-foreign"),
        pytest.param("foreign", None, None, "example", "home", id="foreign-env-only"),
        pytest.param("foreign", None, None, "both", "home", id="sizing-in-both"),
        pytest.param("foreign", None, None, "decoy", "home", id="foreign-only-decoy"),
        pytest.param("foreign", None, None, "absent", "home", id="sizing-absent"),
        pytest.param("foreign", "home", None, None, "home", id="words-with-primary"),
        pytest.param("foreign", None, None, None, "foreign", id="words-without-primary"),
    ],
)
def test_mint_submit_root(checkouts, monkeypatch, project, primary, explicit, sizing, expected):
    from coordinator_core.bash_guards import _write_bump_applicability as anchors
    from coordinator_core.hooks import submit_engine_ask

    home, foreign = checkouts["home"], checkouts["foreign"]
    monkeypatch.chdir(foreign)
    if project is None:
        monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(checkouts[project]))
    recorded = str(checkouts[primary]) if primary else None
    monkeypatch.setattr(anchors, "read_session_start_record", lambda *_args, **_kwargs: recorded)

    args = {"ask": "Describe the requested work"} if sizing is None else {"sizing": f"state/sizings/{sizing}.yaml"}
    if explicit:
        args["repo"] = str(checkouts[explicit])
    session_id = "fixture-ask-spool-root"
    header = {"session_id": session_id, "repo_root": str(home)}
    payload = {"cwd": str(home), "session_id": session_id, "tool_input": {"args": args}}
    original = deepcopy(payload)
    foreign_entries = set(foreign.rglob("*"))
    selected = []

    def intercept(submit):
        submit_args = submit["tool_input"]["args"]
        assert {key: value for key, value in submit_args.items() if key != "repo"} == {
            key: value for key, value in original["tool_input"]["args"].items() if key != "repo"
        }
        selected.append(submit_engine_ask._repo_root(submit_args.get("repo"), submit))
        raise _SubmitIntercepted

    with pytest.raises(_SubmitIntercepted):
        drain._mint(home, header, payload, intercept, set())

    assert payload == original
    assert set(foreign.rglob("*")) == foreign_entries
    assert selected == [checkouts[expected]], f"submit selected {selected}, expected {checkouts[expected]}"


def test_a_live_submission_with_a_disagreeing_anchor_is_still_refused(tmp_path, monkeypatch, _first_turn):
    from coordinator_core.bash_guards import _write_bump_applicability as wba
    from coordinator_core import warp_fire
    from coordinator_core.hooks import submit_engine_ask as mod

    monkeypatch.setattr(wba, "launch_anchor_disagreement", lambda *a, **k: (str(tmp_path / "a"), str(tmp_path / "b")))
    live = {"tool_name": "Workflow", "session_id": "s", "cwd": str(tmp_path),
            "tool_input": {"name": warp_fire.SUBMIT_WORKFLOW_NAME, "args": {"ask": "do x"}}}
    assert "different repos" in _reason(mod.evaluate(live))


def test_replay_leaves_payload_alone_on_agreement_an_own_repo_or_no_anchor(tmp_path, monkeypatch):
    from coordinator_core.bash_guards import _write_bump_applicability as wba

    monkeypatch.setattr(wba, "launch_anchor_disagreement", lambda *a, **k: None)
    _spool_args(tmp_path, {"ask": "do x"})
    seen = Engine(tmp_path)
    got = []
    drain.run(str(tmp_path), evaluate=lambda p: got.append(p) or seen(p))
    assert "repo" not in got[0]["tool_input"]["args"]

    monkeypatch.setattr(wba, "launch_anchor_disagreement", lambda *a, **k: (str(tmp_path / "a"), str(tmp_path / "b")))
    own = {"tool_input": {"args": {"ask": "x", "repo": "rel"}}, "session_id": "s"}
    assert drain._naming_submitting_repo(tmp_path, own) is own
    asks = {"tool_input": {"args": {"asks": [{"ask": "x", "repo": "/r"}]}}, "session_id": "s"}
    assert drain._naming_submitting_repo(tmp_path, asks) is asks
    legacy = {"tool_input": {"args": {"ask": "x"}}}
    assert drain._naming_submitting_repo(tmp_path, legacy) is legacy
    text = drain._naming_submitting_repo(tmp_path, {"tool_input": {"args": "bare ask"}, "session_id": "s"})
    assert text["tool_input"]["args"] == {"ask": "bare ask", "repo": str(tmp_path / "a")}


def _script(root, run_id):
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    path = root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("// script", encoding="utf-8")


class _ScriptingEngine(Engine):
    def __call__(self, payload):
        envelope = super().__call__(payload)
        _script(self.root, f"ask-20261104T14{self.calls:04d}-{self.calls:06x}")
        return envelope


def test_drain_fires_a_run_it_minted_once_and_never_again(tmp_path):
    sid = _spool(tmp_path)
    fired = []

    def fire(root, run_id):
        fired.append(run_id)
        return {"fire_id": "f1", "state": "running"}

    drain.run(str(tmp_path), evaluate=_ScriptingEngine(tmp_path), fire=fire)
    drain.run(str(tmp_path), evaluate=_ScriptingEngine(tmp_path), fire=fire)
    assert len(fired) == 1
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert header["fired"] == "f1"


def test_a_fire_that_exits_before_execution_is_typed_and_retried_by_the_next_drain(tmp_path):
    sid = _spool(tmp_path)
    answers = [{"fire_id": "f1", "state": "exited", "execution_started": False}, {"fire_id": "f2", "state": "running"}]

    def fire(root, run_id):
        return answers.pop(0)

    engine = _ScriptingEngine(tmp_path)
    drain.run(str(tmp_path), evaluate=engine, fire=fire)
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert "exited before execution" in header["fire_failed"] and header["fire_attempts"] == 1 and "fired" not in header
    drain.run(str(tmp_path), evaluate=engine, fire=fire, now=_LATER)
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert header["fired"] == "f2" and "fire_failed" not in header


def test_a_failing_fire_keeps_the_typed_cause_and_is_retried_past_the_deadline_on_its_backoff(tmp_path):
    sid = _spool(tmp_path)

    def fire(root, run_id):
        raise RuntimeError("no child")

    engine = _ScriptingEngine(tmp_path)
    now = time.time()
    for attempt in range(1, 6):
        drain.run(str(tmp_path), evaluate=engine, fire=fire, now=now)
        header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
        assert header["fire_attempts"] == attempt and header["fire_failed"].startswith("fire_preflight_failed")
        now = float(header["next_attempt_at"])
    called = []
    drain._fire_minted(str(tmp_path), lambda r, i: called.append(i), now - 1)
    assert not called
    drain._fire_minted(str(tmp_path), lambda r, i: called.append(i), now + drain.MINTED_DISPATCH_DEADLINE_SECONDS + 5)
    assert len(called) == 1
def test_two_identical_bare_entries_fire_once_and_the_second_is_marked_a_duplicate(tmp_path):
    a = _spool_ask(tmp_path, "tuA", "Fix the drain bug", sid="sessA")
    b = _spool_ask(tmp_path, "tuB", "fix  the DRAIN bug", sid="sessB")
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 1 and counts["minted"] == 1 and counts["coalesced"] == 1
    heads = [record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))[0] for sid in (a, b)]
    (dup,) = [h for h in heads if "coalesced_into" in h]
    (first,) = [h for h in heads if "coalesced_into" not in h]
    assert dup["coalesced_into"] == first["run_id"] == dup["run_id"]


def _script(root, run_id):
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    path = root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("// script", encoding="utf-8")


class _ScriptingEngine(Engine):
    def __call__(self, payload):
        envelope = super().__call__(payload)
        _script(self.root, f"ask-20261104T14{self.calls:04d}-{self.calls:06x}")
        return envelope


def test_drain_fires_a_run_it_minted_once_and_never_again(tmp_path):
    sid = _spool(tmp_path)
    fired = []

    def fire(root, run_id):
        fired.append(run_id)
        return {"fire_id": "f1", "state": "running"}

    drain.run(str(tmp_path), evaluate=_ScriptingEngine(tmp_path), fire=fire)
    drain.run(str(tmp_path), evaluate=_ScriptingEngine(tmp_path), fire=fire)
    assert len(fired) == 1
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert header["fired"] == "f1"


def test_a_fire_that_exits_before_execution_is_typed_and_retried_by_the_next_drain(tmp_path):
    sid = _spool(tmp_path)
    answers = [{"fire_id": "f1", "state": "exited", "execution_started": False}, {"fire_id": "f2", "state": "running"}]

    def fire(root, run_id):
        return answers.pop(0)

    engine = _ScriptingEngine(tmp_path)
    drain.run(str(tmp_path), evaluate=engine, fire=fire)
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert "exited before execution" in header["fire_failed"] and header["fire_attempts"] == 1 and "fired" not in header
    drain.run(str(tmp_path), evaluate=engine, fire=fire, now=_LATER)
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert header["fired"] == "f2" and "fire_failed" not in header


def test_a_failing_fire_keeps_the_typed_cause_and_is_retried_past_the_deadline_on_its_backoff(tmp_path):
    sid = _spool(tmp_path)

    def fire(root, run_id):
        raise RuntimeError("no child")

    engine = _ScriptingEngine(tmp_path)
    now = time.time()
    for attempt in range(1, 6):
        drain.run(str(tmp_path), evaluate=engine, fire=fire, now=now)
        header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
        assert header["fire_attempts"] == attempt and header["fire_failed"].startswith("fire_preflight_failed")
        now = float(header["next_attempt_at"])
    called = []
    drain._fire_minted(str(tmp_path), lambda r, i: called.append(i), now - 1)
    assert not called
    drain._fire_minted(str(tmp_path), lambda r, i: called.append(i), now + drain.MINTED_DISPATCH_DEADLINE_SECONDS + 5)
    assert len(called) == 1


def test_a_minted_ask_is_a_never_launched_candidate_and_a_landed_one_is_not(tmp_path):
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, read_run_stage, write_run_stage_at

    rd = record_dir(tmp_path, "ask-20261124T145236-b8a33e")
    rd.mkdir(parents=True)
    write_run_stage_at(rd, "minted")
    assert drain._never_launched_candidate(tmp_path, rd.name, read_run_stage(tmp_path, rd.name)) is True
    write_run_stage_at(rd, "landed")
    assert drain._never_launched_candidate(tmp_path, rd.name, read_run_stage(tmp_path, rd.name)) is False


def _halted_ask(tmp_path, marker):
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at

    rd = record_dir(tmp_path, "ask-20261203T215018-61943e")
    rd.mkdir(parents=True)
    write_run_stage_at(rd, "halted")
    (rd / halted_run.HALTED_FILE).write_text(json.dumps({"status": halted_run.STATUS_HALTED, **marker}), encoding="utf-8")
    return rd, halted_run


def test_the_never_launched_sweep_leaves_an_accepted_abandon_with_prior_abandons_in_its_history_untouched(tmp_path):
    from coordinator_core.ops.dispatch_emit.minted_run import ABANDON_REASON

    prior = {"status": "halted", "halted": "abandoned", "reason": ABANDON_REASON}
    rd, halted_run = _halted_ask(tmp_path, {"halted": "abandoned", "reason": ABANDON_REASON, "history": [prior, prior]})
    before = (rd / halted_run.HALTED_FILE).read_text(encoding="utf-8")
    drain.run(str(tmp_path), now=time.time() + 2 * drain.NEVER_LAUNCHED_SECONDS)
    assert (rd / halted_run.HALTED_FILE).read_text(encoding="utf-8") == before
    assert not (rd / "never-launched.json").exists()
    assert json.loads(before)["halted"] == "abandoned"


def test_the_never_launched_sweep_leaves_a_run_whose_history_records_an_accepted_abandon_untouched(tmp_path):
    from coordinator_core.ops.dispatch_emit.minted_run import ABANDON_REASON

    history = [{"status": "halted", "halted": "abandoned", "reason": ABANDON_REASON}]
    rd, halted_run = _halted_ask(tmp_path, {"halted": "minted_never_launched", "reason": "x", "history": history})
    assert drain._close_never_launched(tmp_path, rd.name, "again", bound_sizing=False) is False
    assert json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))["reason"] == "x"


def test_a_terminal_marker_is_never_a_candidate_nor_overwritten_by_the_close(tmp_path):
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    rd, halted_run = _halted_ask(tmp_path, {"halted": "abandoned", "reason": "other"})
    (rd / halted_run.HALTED_FILE).write_text(json.dumps({"status": halted_run.STATUS_CLOSED, "halted": "abandoned"}), encoding="utf-8")
    assert drain._never_launched_candidate(tmp_path, rd.name, read_run_stage(tmp_path, rd.name)) is False
    assert drain._close_never_launched(tmp_path, rd.name, "again", bound_sizing=False) is False
    assert json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))["status"] == halted_run.STATUS_CLOSED


def test_an_abandoned_halt_without_an_accepted_abandon_is_still_swept_to_never_launched(tmp_path):
    rd, halted_run = _halted_ask(tmp_path, {"halted": "abandoned", "reason": "multi-ask-child abandoned"})
    drain.run(str(tmp_path), now=time.time() + 2 * drain.NEVER_LAUNCHED_SECONDS)
    assert json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))["halted"] == drain.MINTED_NEVER_LAUNCHED


def _blitz_drain(tmp_path, monkeypatch, **hook_kwargs):
    from coordinator_core.bug_blitz import continuation_fire
    from coordinator_core.bug_blitz.tests.test_continuation_fire import PARENT, Hook, _park, _record
    from coordinator_core.hooks import submit_bug_blitz
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.workflow_fire import headless

    hook = Hook(tmp_path, **hook_kwargs)
    monkeypatch.setattr(submit_bug_blitz, "evaluate", hook.evaluate)
    monkeypatch.setattr(headless, "start", hook.start)
    monkeypatch.setattr(run_token, "is_live", lambda root, stamp: False)
    monkeypatch.setattr(run_token, "_read_rec", lambda root, stamp, **kind: None)
    run_dir = _park(tmp_path, _record())
    return hook, continuation_fire, run_dir, PARENT


def test_a_blitz_continuation_entry_fires_one_child_and_never_reaches_the_ask_matching(tmp_path, monkeypatch):
    hook, continuation_fire, run_dir, parent = _blitz_drain(tmp_path, monkeypatch)
    assert continuation_fire.spool(tmp_path, parent) is True

    def _never(*_a, **_k):
        raise AssertionError("a continuation entry was matched as an ask")

    monkeypatch.setattr(drain, "_find_run", _never)
    monkeypatch.setattr(drain, "_mint", _never)
    counts = drain.run(str(tmp_path))
    assert counts == _counts(minted=1)
    assert len(hook.started) == 1 and hook.evaluated[0]["continuation"]["parent_stamp"] == parent
    assert record.list_pending(str(tmp_path)) == []
    assert drain.run(str(tmp_path)) == _counts()
    assert continuation_fire.spool(tmp_path, parent) is False
    assert len(hook.started) == 1


def test_the_drain_sweep_fires_a_dead_parents_child_that_never_spooled_and_only_once(tmp_path, monkeypatch):
    hook, continuation_fire, run_dir, parent = _blitz_drain(tmp_path, monkeypatch)
    assert drain.run(str(tmp_path)) == _counts(continued=1)
    assert len(hook.started) == 1
    assert drain.run(str(tmp_path)) == _counts()
    assert len(hook.started) == 1


def test_the_drain_sweep_leaves_a_live_parent_alone(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_token

    hook, continuation_fire, run_dir, parent = _blitz_drain(tmp_path, monkeypatch)
    monkeypatch.setattr(run_token, "is_live", lambda root, stamp: True)
    assert drain.run(str(tmp_path)) == _counts()
    assert hook.started == [] and continuation_fire.has_owed(tmp_path) is True


def test_a_spooled_continuation_whose_fire_fails_is_held_noticed_once_and_fires_past_the_third_attempt(tmp_path, monkeypatch):
    hook, continuation_fire, run_dir, parent = _blitz_drain(tmp_path, monkeypatch, fail_starts=4)
    assert continuation_fire.spool(tmp_path, parent) is True
    clock = time.time()
    for attempt in range(1, 5):
        assert drain.run(str(tmp_path), now=clock)["failed"] == 1
        assert len(record.list_pending(str(tmp_path))) == 1 and len(hook.started) == attempt
        assert drain.run(str(tmp_path), now=clock + 1)["failed"] == 0 and len(hook.started) == attempt
        clock += 3600
    notice_file = Path(record.spool_dir(str(tmp_path))) / drain.NOTICES_DIR / "sess-c.jsonl"
    held = [n for n in map(json.loads, notice_file.read_text(encoding="utf-8").splitlines()) if n["status"] == "held"]
    assert len(held) == 1 and "worker did not spawn" in held[0]["cause"]
    assert drain.run(str(tmp_path), now=clock)["minted"] == 1
    assert len(hook.started) == 5 and record.list_pending(str(tmp_path)) == []


_REEMIT_NOW = 1_800_000_000.0  # fixed clock so run ages never depend on the wall clock
_REEMIT_OWNER = "owner-sess"


def _never_emitted(root, run_id="ask-20261201T200000-a224e4", *, spill_for="same"):
    """A run minted by a premint deferral whose emit never ran: stage record only, no script, no state dir."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, write_run_stage_at

    rd = root / RECORD_DIR_ROOT / run_id
    rd.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rd, "minted", session_id=_REEMIT_OWNER)
    os.utime(rd, (_REEMIT_NOW - 1000, _REEMIT_NOW - 1000))
    if spill_for:
        warp = root / RUN_DIR_ROOT
        warp.mkdir(parents=True, exist_ok=True)
        named = run_id if spill_for == "same" else spill_for
        (warp / "defer-params-0123456789ab.json").write_text(
            json.dumps({"ask": "build the thing", "preminted_run_id": named, "target_root": root.as_posix()}),
            encoding="utf-8",
        )
    return run_id, rd


class _Reemit:
    def __init__(self, root, run_id, answer=None):
        self.root, self.run_id, self.answer, self.calls = root, run_id, answer, []

    def __call__(self, root, params):
        from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

        self.calls.append(params)
        if self.answer is not None:
            return self.answer
        script = root / RUN_DIR_ROOT / f"{self.run_id}.workflow.mjs"
        script.write_text("// emitted", encoding="utf-8")
        return {"path": script.as_posix(), "run_id": self.run_id}


class _Fire:
    def __init__(self):
        self.calls = []

    def __call__(self, root, run_id):
        self.calls.append(run_id)
        return {"fire_id": "fire-1", "state": "running"}


def _reemit_notices(root):
    return [n["action"] for n in _notices(root, _REEMIT_OWNER)]


def test_a_run_minted_but_never_emitted_is_re_emitted_from_its_deferred_params_then_fired(tmp_path):
    run_id, _ = _never_emitted(tmp_path)
    reemit, fire = _Reemit(tmp_path, run_id), _Fire()

    counts = drain.run(str(tmp_path), now=_REEMIT_NOW, fire=fire, reemit=reemit)

    assert len(reemit.calls) == 1 and reemit.calls[0]["preminted_run_id"] == run_id
    assert fire.calls == [run_id]
    assert counts["refired"] == 1 and counts["closed"] == 0
    assert _reemit_notices(tmp_path) == ["reemitted", "refired"]


def test_the_default_re_emit_runs_the_real_emit_on_the_spilled_params_without_an_import_error(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    run_id, rd = _never_emitted(tmp_path)
    write_run_stage_at(rd, "minted", now="2026-12-01T20:00:00Z")
    os.utime(rd, (_REEMIT_NOW - 1000, _REEMIT_NOW - 1000))
    fire = _Fire()

    counts = drain.run(str(tmp_path), now=_REEMIT_NOW, fire=fire)

    state = json.loads((rd / "never-launched.json").read_text(encoding="utf-8"))
    assert "reemit_failed" not in state, state
    assert state["reemit_attempts"] == 1
    assert fire.calls == [run_id]
    assert counts["refired"] == 1 and counts["closed"] == 0
    assert _reemit_notices(tmp_path) == ["reemitted", "refired"]
    os.utime(rd, (_REEMIT_NOW - 1000, _REEMIT_NOW - 1000))
    drain.run(str(tmp_path), now=_REEMIT_NOW + 1, fire=fire)
    assert fire.calls == [run_id]


@pytest.mark.parametrize("failed", [False, True])
def test_re_emit_cannot_erase_a_concurrent_owner_start(tmp_path, failed):
    from coordinator_core.ops.dispatch_emit import ask_contract, handoff_start

    run_id, rd = _never_emitted(tmp_path)
    _write_submission(tmp_path, run_id, session_id=_REEMIT_OWNER)
    fire = _Fire()

    def owner_starts(root, params):
        result = _Reemit(root, run_id)(root, params)
        with ask_contract.run_stage_section(rd):
            handoff_start.record_owner(root, run_id, _REEMIT_OWNER)
        assert handoff_start.recovery(rd)["starting"] == "owner"
        if failed:
            raise RuntimeError("late failure")
        return result

    drain.run(str(tmp_path), now=_REEMIT_NOW, fire=fire, reemit=owner_starts)
    assert not fire.calls
    assert handoff_start.recovery(rd)["starting"] == "owner"


def test_re_emit_does_not_assume_a_new_owner_is_the_same_run(tmp_path):
    from coordinator_core.ops.dispatch_emit import ask_contract

    run_id, rd = _never_emitted(tmp_path)
    fire = _Fire()

    def change_owner(root, params):
        result = _Reemit(root, run_id)(root, params)
        path = rd / ask_contract.RUN_STAGE_FILE
        stage = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**stage, "session_id": "different"}), encoding="utf-8")
        return result

    drain.run(str(tmp_path), now=_REEMIT_NOW, fire=fire, reemit=change_owner)
    assert not fire.calls


def test_a_re_emit_still_in_flight_is_retried_next_drain_and_never_closed_or_fired(tmp_path):
    run_id, rd = _never_emitted(tmp_path)
    reemit = _Reemit(tmp_path, run_id, answer={"run_id": run_id, "path": "", "status": "emit_pending"})
    fire = _Fire()

    counts = drain.run(str(tmp_path), now=_REEMIT_NOW, fire=fire, reemit=reemit)

    assert len(reemit.calls) == 1 and fire.calls == []
    assert "closed" not in counts and _reemit_notices(tmp_path) == []
    assert not (rd / "halted.json").exists()


def test_a_re_emit_that_keeps_failing_is_retried_on_its_backoff_and_never_closed_for_attempts(tmp_path):
    run_id, rd = _never_emitted(tmp_path)
    reemit = _Reemit(tmp_path, run_id, answer={"path": "", "error": "emit refused"})
    fire = _Fire()
    now = _REEMIT_NOW

    for attempt in range(1, 6):
        os.utime(rd, (now - 1000, now - 1000))
        drain.run(str(tmp_path), now=now, fire=fire, reemit=reemit)
        assert len(reemit.calls) == attempt
        drain.run(str(tmp_path), now=now + 1, fire=fire, reemit=reemit)
        assert len(reemit.calls) == attempt
        assert not (rd / "halted.json").exists()
        now += 400

    assert fire.calls == [] and _reemit_notices(tmp_path) == []


def test_a_spill_naming_another_run_never_re_emits_this_one_and_it_is_closed_as_unrefirable(tmp_path):
    run_id, rd = _never_emitted(tmp_path, spill_for="ask-20261201T200000-bbbbbb")
    reemit, fire = _Reemit(tmp_path, run_id), _Fire()

    counts = drain.run(str(tmp_path), now=_REEMIT_NOW, fire=fire, reemit=reemit)

    assert reemit.calls == [] and fire.calls == []
    assert counts["closed"] == 1 and _reemit_notices(tmp_path) == ["unrefirable"]


def _refire_engine(root):
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    def evaluate(payload):
        run_id = "ask-20261104T140001-000001"
        _write_submission(root, run_id, session_id=payload["session_id"], tool_use_id=payload.get("tool_use_id"))
        script = root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("// script " + run_id, encoding="utf-8")
        return {"hookSpecificOutput": {
            "permissionDecision": "allow",
            "updatedInput": {"scriptPath": str(script), "args": {"runToken": "t"}},
            "permissionDecisionReason": f"Submitted to the engine as run {run_id}.",
        }}

    return evaluate


def _archived_refire(tmp_path, monkeypatch, *, archived):
    from coordinator_core.ops.dispatch_emit import blocker_check, pending_oracle

    root = write_checkout_head(tmp_path.resolve())
    sizing = "state/sizings/2026-12/2026-12-03-x.yaml"
    if archived:
        shelved = root / "archive" / "sizings" / "2026-12" / "2026-12-03-x.yaml"
        shelved.parent.mkdir(parents=True)
        shelved.write_text("deliverable_id: delivery\n", encoding="utf-8")
    monkeypatch.setattr(blocker_check, "evaluate", lambda r, b: blocker_check.Verdict(blocker_check.CLEARED, {"sha": "a" * 40}))
    event = {"repo": str(root), "delivery_id": "delivery",
             "clearing_witness": {"kind": "run_landed", "ref": "ask-20261104T090000-aaaaaa", "sha": "a" * 40}}
    return root, sizing, pending_oracle, event


def test_a_refire_whose_sizing_was_archived_passes_the_fire_step_and_fires(tmp_path, monkeypatch):
    root, sizing, pending_oracle, event = _archived_refire(tmp_path, monkeypatch, archived=True)
    predecessor = "ask-20261104T090000-bbbbbb"
    assert drain.recovery_obstruction(root, predecessor, sizing) is None
    assert drain._stale_reason(root, "sizing:" + sizing) is None
    assert pending_oracle.spool_refire(root, predecessor, sizing, 5, prior=4, recovery_event=event)
    fired = []

    def fire(repo, run_id):
        fired.append(run_id)
        return {"fire_id": "fire1", "state": "running", "execution_started": True,
                "script_path": str(repo / "scratch" / "warp" / f"{run_id}.workflow.mjs")}

    drain.run(str(root), evaluate=_refire_engine(root), fire=fire)
    assert fired == ["ask-20261104T140001-000001"]


def test_a_refire_naming_a_sizing_found_nowhere_is_retired_and_never_fires(tmp_path, monkeypatch):
    root, sizing, _, _ = _archived_refire(tmp_path, monkeypatch, archived=False)
    assert drain._stale_reason(root, "sizing:" + sizing) == f"sizing {sizing} is gone"
    assert drain.recovery_obstruction(root, "ask-20261104T090000-bbbbbb", sizing) == ("terminal", f"sizing {sizing} is gone")


@pytest.mark.parametrize("host_pid_alive, expected", [(False, None), (True, ("owner", "ask-20261104T090000-bbbbbb"))])
def test_a_refire_is_released_by_a_dead_host_owner_and_held_by_a_live_one(tmp_path, monkeypatch, host_pid_alive, expected):
    from coordinator_core.session import core, liveness

    root, sizing, _, _ = _archived_refire(tmp_path, monkeypatch, archived=True)
    predecessor = "ask-20261104T090000-bbbbbb"
    owner = "02a205b1-1111-4222-8333-444455556666"
    stage = root / "state" / "warp" / predecessor
    stage.mkdir(parents=True)
    (stage / "run-stage.json").write_text(json.dumps({"stage": "staged", "session_id": owner}), encoding="utf-8")
    rows = tmp_path / "settings-home" / "host-sessions" / "mistral"
    rows.mkdir(parents=True)
    (rows / f"{owner}.json").write_text(
        json.dumps({"schema_version": 1, "provider": "mistral", "session_id": owner, "pid": 4242,
                    "start_epoch": 1700000000.0, "cwd": str(root)}),
        encoding="utf-8",
    )
    monkeypatch.setattr(core, "stable_pid_alive", lambda pid, **k: host_pid_alive)
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: True)
    assert drain.recovery_obstruction(root, predecessor, sizing, successor="ask-20261104T140001-000001") == expected


def _refire_of_a_driven_run(tmp_path, monkeypatch, *, spooled_by, stage_session="owner-s"):
    """A halted run driven by `stage_session`, a resume_run_id refire of it spooled under `spooled_by`, the driver reported live."""
    from coordinator_core.hooks import submit_engine_ask as mod
    from coordinator_core.hooks.tests.test_submit_engine_ask_fresh_refire import RUN as FIXTURE_RUN, SIZING_REL, _repo
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
    from coordinator_core.ops.dispatch_emit import resume_gate
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    (tmp_path / "repo").mkdir()
    root = _repo(tmp_path / "repo", stamp=None)
    write_checkout_head(root)
    RUN = "ask-20261211T000000-abcdef"
    (root / RECORD_DIR_ROOT / FIXTURE_RUN).rename(root / RECORD_DIR_ROOT / RUN)
    (root / "scratch" / "warp" / RUN).mkdir(parents=True)
    (root / RECORD_DIR_ROOT / RUN / "run-stage.json").write_text(
        json.dumps({"stage": "commit", "session_id": stage_session}), encoding="utf-8")
    monkeypatch.setattr(hrr, "engine_sha", lambda: None)
    monkeypatch.setattr(mod, "_spawn_recompose", lambda r, run_id: True)
    monkeypatch.setattr(mod, "_ensure_launcher_run_token", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_is_first_turn", lambda _p: True)
    monkeypatch.setattr(resume_gate, "driver_verdict", lambda r, sid, run_id=None: {
        "session": sid, "live": True, "basis": "harness-registry", "dead": False, "evidence": {}})
    _spool_args(root, {"sizing": SIZING_REL, "resume_run_id": RUN, "repo": str(root)}, sid=spooled_by)
    return root


class _RealEvaluate(_Seen):
    """The real submit hook evaluate (its resume gate included) with only the engine emit stubbed."""

    def __call__(self, payload):
        from coordinator_core import warp_fire
        from coordinator_core.hooks import submit_engine_ask as mod

        self.payloads.append(payload)
        payload = {**payload, "tool_input": {**payload["tool_input"], "name": warp_fire.SUBMIT_WORKFLOW_NAME}}
        envelope = mod.evaluate(payload, emit=lambda params, root: {"path": str(root / "e.js"), "run_id": "fresh", "fire_args": {}})
        self.envelopes.append(envelope)
        return envelope


def _drain_with_real_evaluate(root):
    seen = _RealEvaluate()
    return drain.run(str(root), evaluate=seen), seen


@pytest.mark.parametrize("spooled_by", ["pending-oracle", "stranded-wait"])
def test_an_engine_written_refire_of_a_live_owners_run_fires_without_a_driven_by_refusal(tmp_path, monkeypatch, spooled_by):
    root = _refire_of_a_driven_run(tmp_path, monkeypatch, spooled_by=spooled_by)
    counts, seen = _drain_with_real_evaluate(root)
    assert seen.payloads[0]["session_id"] == "owner-s"
    assert "is driven by session" not in "".join(_reason(e) for e in seen.envelopes)
    assert counts["minted"] == 1 and counts["withdrawn"] == 0 and counts["failed"] == 0


def test_a_refire_spooled_by_the_owning_session_itself_fires(tmp_path, monkeypatch):
    root = _refire_of_a_driven_run(tmp_path, monkeypatch, spooled_by="owner-s")
    counts, seen = _drain_with_real_evaluate(root)
    assert seen.payloads[0]["session_id"] == "owner-s"
    assert "is driven by session" not in "".join(_reason(e) for e in seen.envelopes)
    assert counts["minted"] == 1 and counts["withdrawn"] == 0


def test_a_refire_spooled_by_a_non_owner_session_is_still_refused_as_foreign_driver(tmp_path, monkeypatch):
    root = _refire_of_a_driven_run(tmp_path, monkeypatch, spooled_by="intruder-s")
    counts, seen = _drain_with_real_evaluate(root)
    assert seen.payloads[0]["session_id"] == "intruder-s"
    assert "is driven by session owner-s" in "".join(_reason(e) for e in seen.envelopes)
    assert counts["withdrawn"] == 1


def test_a_refire_of_a_run_whose_live_owner_session_has_an_exited_fire_fires(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import resume_gate, staged_stall
    from coordinator_core.session import liveness

    real_verdict = resume_gate.driver_verdict
    root = _refire_of_a_driven_run(tmp_path, monkeypatch, spooled_by="pending-oracle")
    monkeypatch.setattr(resume_gate, "driver_verdict", real_verdict)
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda sid, cwd=None: (True, "harness-registry"))
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda r, run_id: [
        (Path("fire.json"), {"state": "exited", "fire_id": "f1", "pid": 2**22 + 7, "exit_code": 0})])
    counts, seen = _drain_with_real_evaluate(root)
    assert seen.payloads[0]["session_id"] == "owner-s"
    assert "is driven by session" not in "".join(_reason(e) for e in seen.envelopes)
    assert counts["minted"] == 1 and counts["withdrawn"] == 0 and counts["failed"] == 0


def _live_owner_with_fire(tmp_path, monkeypatch, *, spooled_by, fire_state):
    """`_refire_of_a_driven_run` under the real driver verdict: owner session live, its newest fire record in `fire_state`."""
    from coordinator_core.ops.dispatch_emit import resume_gate, staged_stall
    from coordinator_core.session import liveness

    real_verdict = resume_gate.driver_verdict
    root = _refire_of_a_driven_run(tmp_path, monkeypatch, spooled_by=spooled_by)
    monkeypatch.setattr(resume_gate, "driver_verdict", real_verdict)
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda sid, cwd=None: (True, "harness-registry"))
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda r, run_id: [
        (Path("fire.json"), {"state": fire_state, "fire_id": "f1", "pid": 2**22 + 7, "exit_code": 0})])
    return root


def test_a_non_engine_session_refire_of_a_live_owners_exited_fire_fires_as_the_owner(tmp_path, monkeypatch):
    root = _live_owner_with_fire(tmp_path, monkeypatch, spooled_by="intruder-s", fire_state="exited")
    counts, seen = _drain_with_real_evaluate(root)
    assert seen.payloads[0]["session_id"] == "owner-s"
    assert "is driven by session" not in "".join(_reason(e) for e in seen.envelopes)
    assert counts["minted"] == 1 and counts["withdrawn"] == 0 and counts["failed"] == 0


def test_a_non_engine_session_refire_of_a_live_owners_running_fire_is_still_refused(tmp_path, monkeypatch):
    root = _live_owner_with_fire(tmp_path, monkeypatch, spooled_by="intruder-s", fire_state="running")
    counts, seen = _drain_with_real_evaluate(root)
    assert seen.payloads[0]["session_id"] == "intruder-s"
    assert "is driven by session owner-s" in "".join(_reason(e) for e in seen.envelopes)
    assert counts["withdrawn"] == 1


def _minted_with_fire_spec(tmp_path, backend, emit_host):
    """A minted entry carrying a `fire` spec routed to `backend`, its root's receipt recording `emit_host`."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    sid = _spool(tmp_path)

    def boom(root, run_id):
        raise RuntimeError("seed")

    drain.run(str(tmp_path), evaluate=_ScriptingEngine(tmp_path), fire=boom)
    path = record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX)
    header, payload = record.read_entry(path)
    for key in ("fire_failed", "fire_attempts", "next_attempt_at"):
        header.pop(key, None)
    drain._rewrite(path, {**header, "fire": {"backend": backend, "principal": {"session_id": "p"}}}, payload)
    script = tmp_path / RUN_DIR_ROOT / f"{header['run_id']}.workflow.mjs"
    script.with_name(script.name + ".emitted.json").write_text(json.dumps({"emit_host": emit_host}), encoding="utf-8")
    return path


def test_a_cross_host_root_is_retired_without_a_fire_and_never_re_fired(tmp_path):
    path = _minted_with_fire_spec(tmp_path, "codex", "claude")
    called = []
    now = time.time()
    drain._fire_minted(str(tmp_path), lambda r, i: called.append(i), now)
    header, _ = record.read_entry(path)
    assert not called and header["recovery_retired"].startswith("cross-host-root") and "claude" in header["recovery_retired"]
    drain._fire_minted(str(tmp_path), lambda r, i: called.append(i), now + drain.MINTED_DISPATCH_DEADLINE_SECONDS / 2)
    assert not called and "fire_attempts" not in record.read_entry(path)[0]


def test_a_same_host_root_is_not_retired(tmp_path):
    path = _minted_with_fire_spec(tmp_path, "codex", "codex")
    header, payload = record.read_entry(path)
    assert drain._retire_cross_host(tmp_path, "sid", str(path), header, payload) is False
    assert "recovery_retired" not in record.read_entry(path)[0]
