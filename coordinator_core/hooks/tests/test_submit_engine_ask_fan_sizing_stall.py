"""A multi-ask child whose sizing read stalls is still emitted into the launcher; a retry reuses the minted parent."""

from __future__ import annotations

import json
import time
from pathlib import Path

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask_minted_parent_reuse import (  # noqa: F401
    _asks,
    _parents,
    _runs,
    _script,
    _submit,
    repo,
)
from coordinator_core.ops.dispatch_emit import minted_parent
from coordinator_core.ops.dispatch_emit.fan_launcher import launcher_rel
import pytest
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from threading import Event


def _stall_first_child(monkeypatch) -> list:
    """`_load_sizing_docs` reads the first slice sizing it is asked for as `STALLED`, per fan-out."""
    from coordinator_core.ops.dispatch_emit.halt_resume_record import STALLED

    real = mod._load_sizing_docs
    stalled: list = []

    def load(root, sizing_rels):
        docs = real(root, sizing_rels)
        if not stalled and sizing_rels:
            stalled.append(sizing_rels[0])
        if stalled and stalled[0] in docs:
            docs[stalled[0]] = STALLED
        return docs

    monkeypatch.setattr(mod, "_load_sizing_docs", load)
    return stalled


def _sizing_files(root: Path) -> set:
    return {p.name for p in (root / "state" / "sizings").glob("*.yaml")}


def test_a_stalled_child_sizing_read_still_hands_each_child_off(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    emitted: list = []
    handed: list = []
    monkeypatch.setattr(mod, "_defers_group", lambda payload, launch: launch is None)
    monkeypatch.setattr(mod, "_default_emit", lambda params, root: emitted.append(params))
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", lambda root, params, run_id: handed.append((run_id, params)) or True)
    stalled = _stall_first_child(monkeypatch)

    env = _submit(repo, _asks())

    assert "Re-submit once" not in json.dumps(env)
    assert Path(_script(env)).is_file()
    runs = _runs(repo, _parents(repo)[0])
    assert stalled and emitted == []
    assert sorted(run_id for run_id, _ in handed) == sorted(runs)
    assert not any(mod._DEFER_EMIT_KEY in params for _, params in handed)
    from coordinator_core.hooks.tests import test_submit_engine_ask_minted_parent_reuse as reuse

    reuse.assert_complete_hand_offs(repo, handed, reuse.SID, [w for a in _asks() for w in a["writes"]])
    reuse.assert_child_writes_script(repo, *handed[0])


def test_a_deferred_child_params_never_carry_the_defer_marker(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _stall_first_child(monkeypatch)
    _script(_submit(repo, _asks()))
    for script in (repo / "scratch" / "warp").glob("*.workflow.mjs"):
        assert mod._DEFER_EMIT_KEY not in script.read_text(encoding="utf-8")


def test_a_resubmission_after_a_stall_reuses_the_parent_and_mints_no_new_sizing(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _stall_first_child(monkeypatch)
    first = _script(_submit(repo, _asks()))
    sizings = _sizing_files(repo)

    monkeypatch.undo()
    second = _submit(repo, _asks())

    assert _script(second) == first
    assert _sizing_files(repo) == sizings
    assert len(_parents(repo)) == 1


def test_a_resubmission_over_a_parent_minted_with_no_launcher_writes_one_and_mints_nothing_new(repo) -> None:
    _submit(repo, _asks())
    parent = _parents(repo)[0]
    (repo / launcher_rel(parent)).unlink()
    (repo / (launcher_rel(parent) + ".emitted.json")).unlink(missing_ok=True)
    sizings = _sizing_files(repo)

    env = _submit(repo, _asks())

    assert Path(_script(env)) == repo / launcher_rel(parent)
    assert (repo / launcher_rel(parent)).is_file()
    assert _sizing_files(repo) == sizings
    assert _parents(repo) == [parent]
    assert "Re-submission of " + parent in json.dumps(env)


def test_a_parent_minted_with_no_launcher_whose_sizing_is_gone_is_not_reused(repo) -> None:
    _submit(repo, _asks())
    parent = _parents(repo)[0]
    (repo / launcher_rel(parent)).unlink()
    first_run = _runs(repo, parent)[0]
    hit = minted_parent.find_reusable(repo, minted_parent.asks_digest(_fan_params()), time.time())
    assert hit is not None and hit.launcher is None
    sizing = next(s for r, s in hit.ready if r == first_run)
    (repo / sizing).unlink()

    _submit(repo, _asks())

    assert len(_parents(repo)) == 2


def _one_ready_run_with_a_hung_sizing_read(monkeypatch) -> Event:
    """The fan-out reports one ready run, and `load_sizing` for its slice sizing blocks until the returned event is set."""
    import dataclasses
    import threading

    from coordinator_core.ops.dispatch_emit import sizing_fire

    release = threading.Event()
    held: list = []
    real_parent = mod._read_parent
    real_load = sizing_fire.load_sizing

    def one_ready(root, parent_id, **kw):
        parent = real_parent(root, parent_id, **kw)
        if parent is None:
            return parent
        ready = [r for r in parent.runs if r.status == "ready"][:1]
        held[:] = [r.slice_sizing for r in ready]
        return dataclasses.replace(parent, runs=tuple(ready))

    def load(root, rel):
        if rel in held:
            release.wait(10)
        return real_load(root, rel)

    monkeypatch.setattr(mod, "_read_parent", one_ready)
    monkeypatch.setattr(sizing_fire, "load_sizing", load)
    monkeypatch.setattr(mod, "_READ_DEADLINE_MS", 30.0)
    return release


def test_a_hung_slice_sizing_read_on_the_asks_path_proceeds_on_the_fan_out_run_id(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    release = _one_ready_run_with_a_hung_sizing_read(monkeypatch)
    emitted: list = []
    handed: list = []
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", lambda root, params, run_id: handed.append((run_id, params)) or True)
    monkeypatch.setattr(mod, "_mint_run", lambda params, root: emitted.append(params["reserved_run_id"]) or {
        "ok": True, "run_id": params["reserved_run_id"]})
    try:
        env = _submit(repo, _asks())
    finally:
        release.set()

    assert "Re-submit once" not in json.dumps(env)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert emitted == [_runs(repo, _parents(repo)[0])[0]]
    from coordinator_core.hooks.tests.test_submit_engine_ask_minted_parent_reuse import SID

    ((run_id, params),) = handed
    assert run_id == emitted[0] == params["reserved_run_id"], params
    assert params["ask"] is True and (repo / params["sizing_path"]).is_file(), params
    assert params["session_id"] == SID, params


def test_a_resubmit_over_the_still_in_flight_first_read_is_not_the_dead_end_refusal(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    release = _one_ready_run_with_a_hung_sizing_read(monkeypatch)
    try:
        first = _submit(repo, _asks())
        second = _submit(repo, _asks())
    finally:
        release.set()

    for env in (first, second):
        assert "Re-submit once" not in json.dumps(env)
        assert "ask_parent marker is unknown" not in json.dumps(env)


def test_a_stalled_asks_read_with_no_fan_out_run_id_refuses_naming_the_op_deadline_and_next_step(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses

    def stalled(root, rel):
        raise mod._SizingStalled(rel)

    real_parent = mod._read_parent

    def one_run_without_an_id(root, parent_id, **kw):
        parent = real_parent(root, parent_id, **kw)
        ready = [dataclasses.replace(r, run_id="") for r in parent.runs if r.status == "ready"][:1]
        return dataclasses.replace(parent, runs=tuple(ready))

    monkeypatch.setattr(mod, "_load_sizing_doc", stalled)
    monkeypatch.setattr(mod, "_read_parent", one_run_without_an_id)
    env = _submit(repo, _asks())

    text = json.dumps(env)
    assert env["hookSpecificOutput"]["permissionDecision"] == "deny", env
    assert "sizing read" in text and "300ms" in text and "wait for it to finish" in text
    assert "Re-submit once" not in text


def _fan_params() -> dict:
    from coordinator_core.hooks.tests.test_submit_engine_ask_minted_parent_reuse import SID

    return {"asks": [{k: v for k, v in a.items()} for a in _asks()], "session_id": SID}
