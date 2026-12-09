"""pending_oracle.refire_closed: a held run keeps its closed oracle flag open, spools nothing, and hands off once after the clear."""

from __future__ import annotations

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import pending_oracle, run_hold
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_halted_run_landed_pending_oracle import (  # noqa: F401
    SENTINEL,
    SOLO,
    _call,
    _entry,
    _rerun_budget,
    _with_sizing,
    halted,
    launches,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _hold(root) -> None:
    run_hold.write_hold(
        record_dir(root, SOLO),
        run_hold.HeldRun(holder_session="sess-9", pm_turn_ref="turn-4", release_condition="PM says go", held_at="2026-12-09T00:00:00Z"),
    )


def _armed(halted, monkeypatch):
    from coordinator_core.ops.dispatch_emit.tests.test_halted_run_landed_pending_oracle import _record

    root, marker, _, after2 = halted
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(root / "isolated-settings"))
    _with_sizing(marker)
    sizing = root / _record(marker)["sizing_rel"]
    sizing.parent.mkdir(parents=True)
    sizing.write_text("deliverable_id: dlv-oracle-fixture\n", encoding="utf-8")
    assert not _call(root, sha=after2, pending_oracle={"R1": _entry()})["ok"]
    return root


def test_a_held_run_reports_the_typed_held_obstruction_not_terminal(halted, monkeypatch) -> None:
    root = _armed(halted, monkeypatch)
    _, marker, _, _ = halted
    assert drain.recovery_obstruction(root, SOLO, _sizing_rel(marker)) is None

    _hold(root)
    kind, why = drain.recovery_obstruction(root, SOLO, _sizing_rel(marker))

    assert kind == drain.HELD_KIND != "terminal" and "sess-9" in why and "PM says go" in why


def _sizing_rel(marker) -> str:
    from coordinator_core.ops.dispatch_emit.tests.test_halted_run_landed_pending_oracle import _record

    return _record(marker)["sizing_rel"]


def test_a_held_run_keeps_the_closed_flag_open_and_hands_off_once_after_the_clear(halted, monkeypatch) -> None:
    root = _armed(halted, monkeypatch)
    _hold(root)
    (root / SENTINEL).touch()

    assert pending_oracle.refire_closed(root) == []
    assert pending_oracle.refire_closed(root) == []

    assert spool.list_pending(str(root)) == []
    flag = pending_oracle.flag_path(root, SOLO, "R1")
    assert flag.is_file() and not flag.with_suffix(".closed").exists()
    assert pending_oracle._closure_path(root, SOLO, "R1").is_file()

    run_hold.clear_hold(record_dir(root, SOLO))
    assert pending_oracle.refire_closed(root) == [(SOLO, "R1")]
    assert pending_oracle.refire_closed(root) == []
    assert len(spool.list_pending(str(root))) == 1
    assert flag.with_suffix(".closed").is_file()


@pytest.mark.parametrize("how", ["malformed-json", "directory", "invalid-utf8"])
def test_an_unreadable_hold_keeps_the_flag_open_and_hands_off_once_when_it_reads_absent(halted, monkeypatch, how) -> None:
    root = _armed(halted, monkeypatch)
    (root / SENTINEL).touch()
    path = record_dir(root, SOLO) / run_hold.HELD_FILE
    if how == "malformed-json":
        path.write_text("{not json", encoding="utf-8")
    elif how == "directory":
        path.mkdir()
    else:
        path.write_bytes(b'{"holder_session": "\xff\xfe"}')

    assert pending_oracle.refire_closed(root) == []
    assert pending_oracle.refire_closed(root) == []

    flag = pending_oracle.flag_path(root, SOLO, "R1")
    assert spool.list_pending(str(root)) == []
    assert flag.is_file() and not flag.with_suffix(".closed").exists()
    assert pending_oracle._closure_path(root, SOLO, "R1").is_file()

    path.rmdir() if how == "directory" else path.unlink()
    assert pending_oracle.refire_closed(root) == [(SOLO, "R1")]
    assert len(spool.list_pending(str(root))) == 1


def test_a_terminal_run_still_consumes_the_flag_without_spooling(halted, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.tests.test_halted_run_landed_pending_oracle import _record

    root = _armed(halted, monkeypatch)
    _, marker, _, _ = halted
    (root / SENTINEL).touch()
    marker.write_text(marker.read_text(encoding="utf-8").replace('"status": "halted"', f'"status": "{halted_run.STATUS_LANDED}"'), encoding="utf-8")
    assert _record(marker)["status"] == halted_run.STATUS_LANDED

    assert pending_oracle.refire_closed(root) == [(SOLO, "R1")]

    assert spool.list_pending(str(root)) == []
    assert pending_oracle.flag_path(root, SOLO, "R1").with_suffix(".closed").is_file()
