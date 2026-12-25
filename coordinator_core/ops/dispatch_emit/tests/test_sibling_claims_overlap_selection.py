"""A landing weighs only the halted runs that can claim one of its paths; every holder still holds."""

from __future__ import annotations

import builtins
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core import atomic_replace
from coordinator_core.git import call_io_scope
from coordinator_core.ops.dispatch_emit import (
    halted_hold_release,
    halted_holder_lookup,
    halted_run,
    halted_withheld_index,
    run_token,
    sibling_claims,
    stage_wait,
)
from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at
from coordinator_core.session import core as session_core

SELF = "5e1f0000-0000-4000-8000-0000000000b1"
OWN = "ask-own"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(halted_run, "_deferring", lambda: False)
    session_core.init(SELF, cwd=str(root))
    return root


def _stamped(tag: str) -> str:
    return f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{tag}"


def _declare(repo: Path, run_id: str, *writes: str) -> Path:
    rdir = repo / "state" / "warp" / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": list(writes)}], "doc_writes": []}), encoding="utf-8",
    )
    return rdir


def _halt(repo: Path, run_id: str, declared: tuple, withheld: tuple = ()) -> Path:
    rdir = _declare(repo, run_id, *declared)
    for rel in withheld:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("dirty\n", encoding="utf-8")
    halted_run._write(rdir, {"status": "halted", "run_artifacts": {"withheld": {p: "left" for p in withheld}}})
    halted_withheld_index.record_claim(repo, run_id)
    return rdir


class _Opened:
    """Every path opened for reading under `state/warp` or the wait directory."""

    def __init__(self, monkeypatch, *needles: str):
        self.paths: list = []
        real_open, real_io = builtins.open, io.open

        def spy(real):
            def opening(file, mode="r", *a, **k):
                text = os.fspath(file) if not isinstance(file, int) else ""
                if not any(c in mode for c in "wax+") and any(n in str(text) for n in needles) and os.path.isfile(text):
                    self.paths.append(str(text))
                return real(file, mode, *a, **k)

            return opening

        monkeypatch.setattr(builtins, "open", spy(real_open))
        monkeypatch.setattr(io, "open", spy(real_io))


def _unlanded(repo: Path, *landing: str, **kw) -> list:
    return sibling_claims._unlanded_run_ids(repo, OWN, landing=landing, **kw)


def test_overlapping_halted_run_still_holds(repo):
    run_id = _stamped("aaaaa1")
    _halt(repo, run_id, ("other/b.py",), withheld=("other/b.py",))
    assert _unlanded(repo, "other/b.py") == [run_id]
    assert sibling_claims.sibling_run_claims(repo, OWN, ["other/b.py"]) == {"other/b.py": run_id}


def test_halted_run_only_declaring_a_landing_path_is_still_weighed(repo):
    run_id = _stamped("aaaaa2")
    _halt(repo, run_id, ("other/b.py", "other/c.py"), withheld=("other/c.py",))
    assert _unlanded(repo, "other/b.py") == [run_id]


def test_shared_dir_holds_on_another_file_of_a_landing_directory(repo):
    run_id = _stamped("aaaaa3")
    _halt(repo, run_id, ("pkg/theirs.py",), withheld=("pkg/theirs.py",))
    assert sibling_claims.shared_dir_holds(repo, OWN, ["pkg/mine.py"], ["pkg/stray.py"]) == ["pkg/stray.py"]
    assert _unlanded(repo, "pkg/mine.py") == []


def test_run_with_an_unreadable_record_still_holds(repo):
    run_id = _stamped("aaaaa4")
    rdir = _halt(repo, run_id, ("far/x.py",), withheld=("far/x.py",))
    (rdir / "halted.json").write_text("{not json", encoding="utf-8")
    assert _unlanded(repo, "other/b.py") == [run_id]


def test_halted_run_missing_from_the_withheld_index_still_holds(repo):
    run_id = _stamped("aaaaa5")
    _halt(repo, run_id, ("other/b.py",), withheld=("other/b.py",))
    halted_withheld_index.remove_run(repo, run_id)
    (repo / halted_withheld_index.INDEX_DIR).mkdir(parents=True, exist_ok=True)
    (repo / halted_withheld_index.INDEX_DIR / halted_withheld_index.SENTINEL).touch()
    with halted_hold_release.release_scope():
        halted_hold_release.record_stamps(repo)
        assert _unlanded(repo, "other/b.py") == [run_id]


def test_overlapping_live_run_still_holds(repo):
    _declare(repo, "run-b", "other/b.py")
    run_token.mint(repo, "run-b", "b.mjs", session_id=SELF)
    assert sibling_claims.sibling_run_claims(repo, OWN, ["other/b.py"]) == {"other/b.py": "run-b"}


def test_halted_run_naming_no_landing_path_opens_no_record(repo, monkeypatch):
    run_id = _stamped("aaaaa6")
    _halt(repo, run_id, ("far/x.py",), withheld=("far/x.py",))
    assert sibling_claims._unlanded_run_ids(repo, OWN) == [run_id]
    call_io_scope.invalidate()
    # The holder lookup's first build reads every record once, on a thread of its own; only the landing is counted.
    monkeypatch.setattr(halted_holder_lookup, "_start_rebuild", lambda _root: None)
    opened = _Opened(monkeypatch, run_id + os.sep)
    assert _unlanded(repo, "other/b.py") == []
    assert sibling_claims.sibling_run_claims(repo, OWN, ["other/b.py"]) == {}
    assert sibling_claims.shared_dir_holds(repo, OWN, ["other/b.py"], ["other/s.py"]) == []
    assert opened.paths == []


def test_without_landing_paths_the_list_is_complete(repo):
    run_id = _stamped("aaaaa7")
    _halt(repo, run_id, ("far/x.py",), withheld=("far/x.py",))
    assert sibling_claims._unlanded_run_ids(repo, OWN) == [run_id]


def test_parked_behind_opens_no_stored_record_and_rereads_a_rewritten_one(repo, monkeypatch):
    blocker, other, waiter = _stamped("bbbbb0"), _stamped("bbbbb1"), _stamped("bbbbb2")
    stage_wait.park(repo, waiter, [other], ["far/x.py"])
    assert halted_hold_release._parked_behind(repo, blocker) == []
    with monkeypatch.context() as patch:
        opened = _Opened(patch, str(stage_wait._wait_dir(repo)))
        assert halted_hold_release._parked_behind(repo, blocker) == []
        assert opened.paths == []
    stage_wait.park(repo, waiter, [blocker], ["far/x.py"])
    assert halted_hold_release._parked_behind(repo, blocker) == [waiter]


def test_a_reader_in_another_process_sees_a_whole_answer_while_a_park_row_is_being_written(repo, monkeypatch):
    blocker, other, waiter = _stamped("cccccc"), _stamped("ccccc1"), _stamped("ccccc2")
    stage_wait.park(repo, waiter, [other], ["far/x.py"])
    halted_hold_release._parked_behind(repo, blocker)
    stage_wait.park(repo, waiter, [blocker], ["far/x.py"])
    code = (
        "import sys, pathlib; from coordinator_core.ops.dispatch_emit import halted_hold_release as h; "
        "print(h._parked_behind(pathlib.Path(sys.argv[1]), sys.argv[2]))"
    )
    real = atomic_replace.atomic_write_bytes
    seen: list = []

    def paused(target, data, **kw):
        if str(target).endswith(os.path.basename(halted_hold_release.PARK_ROWS_FILE)):
            child = subprocess.run(
                [sys.executable, "-c", code, str(repo), blocker], capture_output=True, text=True, timeout=30,
                env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[4])},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            seen.append(child.stdout.strip())
        return real(target, data, **kw)

    monkeypatch.setattr(atomic_replace, "atomic_write_bytes", paused)
    assert halted_hold_release._parked_behind(repo, blocker) == [waiter]
    assert seen == [str([waiter])]


def test_successor_landed_opens_no_record_of_an_unrelated_run(repo, monkeypatch):
    halted, unbound, successor = "plan-20260101T000000-aaaaaa", "plan-20260102T000000-bbbbbb", "plan-20260103T000000-cccccc"
    for run_id, body in ((unbound, {"run_id": unbound}), (successor, {"run_id": successor, "sizing_rel": "s/a.yaml"})):
        rdir = _declare(repo, run_id, "far/x.py")
        (rdir / "run.json").write_text(json.dumps(body), encoding="utf-8")
    assert halted_hold_release._successor_landed(repo, halted, "s/a.yaml") is False
    with monkeypatch.context() as patch:
        opened = _Opened(patch, unbound + os.sep)
        assert halted_hold_release._successor_landed(repo, halted, "s/a.yaml") is False
        assert opened.paths == []
    (repo / "state" / "warp" / unbound / "run.json").write_text(
        json.dumps({"run_id": unbound, "sizing_rel": "s/a.yaml"}), encoding="utf-8",
    )
    halted_run._write(repo / "state" / "warp" / unbound, {"status": "landed"})
    assert halted_hold_release._successor_landed(repo, halted, "s/a.yaml") is True
