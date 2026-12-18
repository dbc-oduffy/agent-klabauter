"""An EM's post-run hand edit of a run-declared path is recorded as the run's own write via ``hand_edit_paths``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import hand_edit_record
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.restore_evicted_op import _handler
from coordinator_core.ops.tests.test_review_prep_shared_file_own_journal import (  # noqa: F401
    RUN, SHARED, _own_and_foreign, _prep, _worktree, repo,
)

pytestmark = pytest.mark.spawns_process


def _refusal_text(reply: dict) -> str:
    return json.dumps(reply, default=str)


def test_coarse_refusal_names_the_record_op_for_a_declared_path_only(repo: Path) -> None:
    from coordinator_core.ops import review_prep as rp

    res = {"refused": "coarse", "lines": "all"}
    declared = rp._refusal_why(RUN, res, "", repo, SHARED)
    other = rp._refusal_why(RUN, res, "", repo, "not/declared.py")
    assert "hand_edit_paths" in declared and SHARED in declared and "re-run the chunk" not in declared
    assert "re-run the chunk" in other and "hand_edit_paths" not in other


def test_the_recorded_hand_edit_is_a_blob_the_run_records_for_the_path(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate

    _worktree(repo, _own_and_foreign())
    assert not own_hunk_candidate._recorded(record_dir(repo, RUN), SHARED)

    out = _handler({"run_id": RUN, "hand_edit_paths": [SHARED], "session_id": "em"}, repo)

    assert list(out["recorded"]) == [SHARED] and out["recorded"][SHARED]
    assert own_hunk_candidate._recorded(record_dir(repo, RUN), SHARED) == {out["recorded"][SHARED]}
    lines = (record_dir(repo, RUN) / hand_edit_record.HAND_EDITS_FILE).read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0])["kind"] == hand_edit_record.HAND_EDIT_KIND


def test_an_undeclared_path_is_refused_and_nothing_is_recorded(repo: Path) -> None:
    (repo / "other.py").write_text("x = 1\n", encoding="utf-8")

    out = _handler({"run_id": RUN, "hand_edit_paths": ["other.py"]}, repo)

    assert "not in run" in out["refused"] and "recorded" not in out
    assert not (record_dir(repo, RUN) / hand_edit_record.HAND_EDITS_FILE).exists()
    assert not (record_dir(repo, RUN) / "write_prints.json").exists()


def test_a_bad_paths_value_and_an_absent_file_refuse(repo: Path) -> None:
    assert "refused" in _handler({"run_id": RUN, "hand_edit_paths": "x"}, repo)
    (repo / SHARED).unlink()
    assert "no such file" in _handler({"run_id": RUN, "hand_edit_paths": [SHARED]}, repo)["refused"]
