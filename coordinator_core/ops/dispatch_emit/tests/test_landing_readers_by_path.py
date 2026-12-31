"""The landing's peer readers select runs by the landing's paths; every run that can claim one still holds it."""

from __future__ import annotations

import builtins
import io
import json
import os
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.git import call_io_scope
from coordinator_core.ops.dispatch_emit import (
    halted_run,
    halted_withheld_index,
    hunk_provenance,
    land_run,
    own_edit_journal,
    peer_hunk_gate,
    run_token,
    sibling_claims,
)
from coordinator_core.session import core as session_core
from coordinator_core.session import touch_record

SELF = "5e1f0000-0000-4000-8000-0000000000d1"
PEER = "5e1f0000-0000-4000-8000-0000000000d2"
OWN = "ask-own"
LANDING = "src/a.py"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(touch_record, "session_live", lambda sid, cwd=None: True)
    monkeypatch.setattr(halted_run, "_deferring", lambda: False)
    for sid in (SELF, PEER):
        session_core.init(sid, cwd=str(root))
    return root


def _stamped(tag: str, age_secs: int = 60) -> str:
    return f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - age_secs))}-{tag}"


def _declare(repo: Path, run_id: str, *writes: str) -> Path:
    rdir = repo / "state" / "warp" / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": list(writes)}]}), encoding="utf-8")
    return rdir


def _live(repo: Path, tag: str, *writes: str, age_secs: int = 60) -> str:
    run_id = _stamped(tag, age_secs)
    run_token.mint(repo, run_id, "scratch/x.js", session_id=PEER)
    _declare(repo, run_id, *writes)
    return run_id


def _journal(repo: Path, run_id: str, path: str) -> None:
    own_edit_journal.append(repo / "state" / "warp" / run_id, path, own_edit_journal.KIND_WRITE, "", "x\n")


def _peers(repo: Path) -> list:
    with call_io_scope.call_io_scope():
        return hunk_provenance._peers_naming(repo, OWN, None, LANDING)


def _in_rebuild() -> bool:
    return threading.current_thread().name == "halted-holder-lookup"


def _opened(monkeypatch, repo: Path, fn) -> tuple:
    """`(result, paths opened for reading)` of `fn()`, after the once-per-process token and index reads.

    trap: the background index rebuild opens every run's records and is not `fn`'s; `fn`'s own bounded reads also run
    on worker threads, so only the rebuild's thread is left out."""
    run_token.held_run_ids(repo)
    halted_withheld_index.entries(repo)
    seen: list = []
    real_open, real_io, real_read = builtins.open, io.open, call_io_scope.read_bytes

    def spy(real):
        def opening(file, mode="r", *a, **k):
            if isinstance(file, (str, os.PathLike)) and not any(c in mode for c in "wax+") and not _in_rebuild() and os.path.isfile(file):
                seen.append(os.fspath(file).replace(os.sep, "/"))
            return real(file, mode, *a, **k)

        return opening

    def reading(path, *a, **k):
        if not _in_rebuild() and os.path.isfile(path):
            seen.append(os.fspath(path).replace(os.sep, "/"))
        return real_read(path, *a, **k)

    with monkeypatch.context() as patched:
        patched.setattr(builtins, "open", spy(real_open))
        patched.setattr(io, "open", spy(real_io))
        patched.setattr(call_io_scope, "read_bytes", reading)
        result = fn()
    return result, seen


def _records_of(seen: list, run_id: str) -> list:
    return [p for p in seen if f"/{run_id}/" in p]


def test_a_live_run_that_edited_an_undeclared_landing_path_still_holds_it(repo):
    run_id = _live(repo, "aaaaaa", "other/x.py")
    _journal(repo, run_id, LANDING)
    halted_withheld_index.record_claim(repo, run_id)
    assert _peers(repo) == [run_id]
    with call_io_scope.call_io_scope():
        records = list(hunk_provenance._peer_records(repo, OWN, None, LANDING))
    assert [LANDING in journal for journal, _prints in records] == [True]


def test_a_path_named_only_in_a_predecessors_journal_still_holds(repo):
    earlier = _stamped("cccccc", 600)
    _declare(repo, earlier)
    _journal(repo, earlier, LANDING)
    run_id = _live(repo, "aaaaaa", "other/x.py")
    (repo / "state" / "warp" / run_id / "run.json").write_text(json.dumps({"resumed_from": earlier}), encoding="utf-8")
    halted_withheld_index.record_claim(repo, run_id)
    assert run_id in _peers(repo)


def test_a_journal_grown_after_the_row_was_stored_is_seen(repo):
    run_id = _live(repo, "aaaaaa", "other/x.py")
    _journal(repo, run_id, "other/x.py")
    halted_withheld_index.record_claim(repo, run_id)
    assert _peers(repo) == []
    _journal(repo, run_id, LANDING)
    assert _peers(repo) == [run_id]


def test_a_run_whose_row_names_no_landing_path_has_no_record_opened(repo, monkeypatch):
    run_id = _live(repo, "aaaaaa", "other/x.py")
    _journal(repo, run_id, "other/x.py")
    halted_withheld_index.record_claim(repo, run_id)
    assert _peers(repo) == []  # stores the record part
    got, seen = _opened(monkeypatch, repo, lambda: _peers(repo))
    assert got == []
    assert _records_of(seen, run_id) == []


def _holds(repo: Path) -> list:
    with call_io_scope.call_io_scope():
        return peer_hunk_gate.co_declared_peer_holds(repo, OWN, [LANDING], [LANDING])


def test_a_live_run_declaring_only_through_its_plan_spine_still_holds(repo, monkeypatch):
    run_id = _live(repo, "aaaaaa")
    halted_withheld_index.record_claim(repo, run_id)
    monkeypatch.setattr(peer_hunk_gate, "_sibling_spines", lambda root, ids: {r: {LANDING} for r in ids})
    assert run_id in str(_holds(repo))


def test_a_live_run_named_only_by_the_live_index_footprint_still_holds(repo):
    run_id = _live(repo, "aaaaaa", "other/x.py")
    halted_withheld_index.record_claim(repo, run_id)
    peer_hunk_gate._index_live_sibling(repo, run_id, (LANDING,))
    assert run_id in str(_holds(repo))


def test_the_gate_opens_no_record_of_a_halted_run_declaring_no_landing_path(repo, monkeypatch):
    run_id = _stamped("aaaaaa")
    rdir = _declare(repo, run_id, "other/x.py")
    halted_run._write(rdir, {"status": "halted", "run_artifacts": {"withheld": {"other/x.py": "left"}}})
    halted_withheld_index.record_claim(repo, run_id)
    got, seen = _opened(monkeypatch, repo, lambda: _holds(repo))
    assert got == []
    assert _records_of(seen, run_id) == []


def test_a_corrupt_halt_marker_on_any_unlanded_run_holds_every_wanted_path(repo):
    run_id = _live(repo, "aaaaaa", "other/x.py")
    rdir = repo / "state" / "warp" / run_id
    halted_run._write(rdir, {"status": "halted", "run_artifacts": {"withheld": {}}})
    halted_withheld_index.record_claim(repo, run_id)
    (rdir / "halted.json").write_text("{corrupt", encoding="utf-8")
    with call_io_scope.call_io_scope():
        got = land_run.foreign_halted_withheld(repo, OWN, None, [LANDING, "src/b.py"])
    assert got == {LANDING: land_run.UNREADABLE_HALT_RECORD, "src/b.py": land_run.UNREADABLE_HALT_RECORD}


def test_the_marker_scan_opens_no_marker_a_row_was_derived_from(repo, monkeypatch):
    run_id = _stamped("aaaaaa")
    rdir = _declare(repo, run_id, "other/x.py")
    halted_run._write(rdir, {"status": "halted", "run_artifacts": {"withheld": {}}})
    halted_withheld_index.record_claim(repo, run_id)
    _got, seen = _opened(monkeypatch, repo, lambda: land_run._read_markers_strict(repo, OWN))
    assert _records_of(seen, run_id) == []


def test_an_unreadable_journal_is_never_skipped(repo):
    run_id = _live(repo, "aaaaaa", "other/x.py")
    own_edit_journal.journal_path(repo / "state" / "warp" / run_id).write_text("torn\n", encoding="utf-8")
    halted_withheld_index.record_claim(repo, run_id)
    assert _peers(repo) == [run_id]
    with pytest.raises(ValueError), call_io_scope.call_io_scope():
        list(hunk_provenance._peer_records(repo, OWN, None, LANDING))
