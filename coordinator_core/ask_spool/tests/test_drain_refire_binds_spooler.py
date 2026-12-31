"""A drained spooled refire binds to the live session that spooled it and is launched, never left at stage `minted`.

Live shapes: 499bf30d51823e1f reached `_find_run` as an already-minted run and took the skip branch with no `minted_here`
stamp, so `_fire_minted` never saw it; 5a2e4b60be524635 is stamped and queued but its resumed run was already at stage
`staged` under another driver, so `_mint_ready` cleared the owed fire and the entry sat unstamped."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ask_spool.tests.test_drain_held import Engine, _isolated, _read, gate  # noqa: F401 - fixtures and helpers
from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG, RUN_DIR_ROOT, RUN_STAGE_FILE, record_dir

SPOOLER = "0f6c2b1e-1111-4222-8333-444455556666"
OWNER = "01a26ac0-2fa0-7983-8683-1dee27517330"
RUN = "warp-2026-12-12-x-aaaaaa-20261214T203256-938d20"


def _resume_payload(session):
    return {"session_id": session, "tool_input": {"name": "coordinator:engine-ask", "args": {RESUME_RUN_ID_ARG: RUN}}}


def _owned_run(root, owner=OWNER):
    path = record_dir(root, RUN) / RUN_STAGE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"stage": "staged", "session_id": owner}), encoding="utf-8")


def _dead(monkeypatch, dead):
    monkeypatch.setattr(drain, "_session_positively_dead", lambda root, sid: sid in dead)


def test_a_real_spooler_keeps_the_binding_when_the_run_owner_is_dead_and_takes_the_owner_when_live(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import resume_gate

    _owned_run(tmp_path)
    monkeypatch.setattr(resume_gate, "_terminal_fire_evidence", lambda root, run_id: {"fire_id": "f"})
    header = {"session_id": SPOOLER}
    payload = _resume_payload(SPOOLER)
    _dead(monkeypatch, {OWNER})
    assert drain._as_run_owner(tmp_path, header, payload)["session_id"] == SPOOLER
    _dead(monkeypatch, set())
    assert drain._as_run_owner(tmp_path, header, payload)["session_id"] == OWNER


def test_an_engine_written_refire_keeps_owner_binding_only_while_the_owner_lives(tmp_path, monkeypatch):
    _owned_run(tmp_path)
    header = {"session_id": "stranded-wait"}
    payload = _resume_payload("stranded-wait")
    _dead(monkeypatch, set())
    assert drain._as_run_owner(tmp_path, header, payload)["session_id"] == OWNER
    _dead(monkeypatch, {OWNER})
    assert drain._as_run_owner(tmp_path, header, payload)["session_id"] == "stranded-wait"


def test_the_liveness_witness_is_positive_only(monkeypatch):
    from coordinator_core.session import liveness

    for result, expected in (((False, "host-gone"), True), ((False, "recency-window"), False), ((True, "stable-pid"), False)):
        monkeypatch.setattr(liveness, "session_live_with_basis", lambda sid, cwd=None, r=result: r)
        assert drain._session_positively_dead(drain.Path("."), "s") is expected
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda sid, cwd=None: (_ for _ in ()).throw(RuntimeError("x")))
    assert drain._session_positively_dead(drain.Path("."), "s") is False


@pytest.fixture
def fired(monkeypatch):
    calls: list = []
    monkeypatch.setattr(drain, "_default_fire", lambda root, run_id, **_kw: calls.append(run_id) or {"fire_id": "d", "state": "running"})
    return calls


def _spool_over_existing_run(root, *, stamped):
    """A spool entry whose run already exists at stage minted: stamped with the entry's own spool id, or only the spooler's tool use."""
    payload = json.dumps({"session_id": SPOOLER, "tool_use_id": "tu1", "tool_input": {"name": "ask"}}).encode()
    sid, _ = record.spool_ask(str(root), payload, session_id=SPOOLER, tool_use_id="tu1", reason="reach-budget-no-run")
    run_id = "ask-20261104T140001-000001"
    sub = root / RUN_DIR_ROOT / run_id
    sub.mkdir(parents=True, exist_ok=True)
    data = {"run_id": run_id, "session_id": SPOOLER, "tool_use_id": "tu1"}
    if stamped:
        data["spool_id"] = sid
    (sub / "submission.json").write_text(json.dumps(data), encoding="utf-8")
    (root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs").write_text("// script", encoding="utf-8")
    return sid, run_id


def test_an_already_minted_run_stamped_by_this_entry_is_fired_exactly_once(tmp_path, gate, fired, monkeypatch):
    _dead(monkeypatch, set())
    sid, run_id = _spool_over_existing_run(tmp_path, stamped=True)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert minted["run_id"] == run_id and minted["minted_here"] is True and minted["fired"]
    assert fired == [run_id]


def test_a_run_another_session_may_launch_is_not_fired_while_its_spooler_lives(tmp_path, gate, fired, monkeypatch):
    _dead(monkeypatch, set())
    sid, run_id = _spool_over_existing_run(tmp_path, stamped=False)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert "minted_here" not in minted and "fired" not in minted
    assert fired == []


def test_that_same_run_is_fired_when_its_spooler_is_positively_dead(tmp_path, gate, fired, monkeypatch):
    _dead(monkeypatch, {SPOOLER})
    sid, run_id = _spool_over_existing_run(tmp_path, stamped=False)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert minted["minted_here"] is True and minted["fired"]
    assert fired == [run_id]


def test_a_queued_entry_whose_run_a_driver_started_after_the_mint_is_retired_not_left_unlaunched(tmp_path):
    import time

    _owned_run(tmp_path)
    stage_path = record_dir(tmp_path, RUN) / RUN_STAGE_FILE
    minted = time.time() - 600
    path = str(tmp_path / "entry.minted")
    header = {"spool_id": "s1", "queued": True, "minted_here": True, "run_id": RUN, "minted_at": minted}
    drain._rewrite(path, header, b"{}")
    assert drain._retire_started(tmp_path, "s1", path, header, b"{}") is False
    assert "recovery_retired" not in record.read_entry(path)[0]
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(minted + 60))
    stage_path.write_text(json.dumps({"stage": "staged", "session_id": OWNER, "last_activity_at": stamp}), encoding="utf-8")
    assert drain._retire_started(tmp_path, "s1", path, header, b"{}") is True
    assert record.read_entry(path)[0]["recovery_retired"] == f"run {RUN} already at stage staged"

    unqueued = str(tmp_path / "other.minted")
    drain._rewrite(unqueued, {**header, "queued": False}, b"{}")
    drain._retire_started(tmp_path, "s1", unqueued, {**header, "queued": False}, b"{}")
    assert "recovery_retired" not in record.read_entry(unqueued)[0]
