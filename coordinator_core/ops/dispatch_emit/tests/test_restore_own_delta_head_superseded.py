"""restore_own_delta writes only over the record base; a path HEAD already holds is left alone and its record dropped."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import write_object
from coordinator_core.ops.dispatch_emit import halt_tree_evict as hte
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.dispatch_emit.restore_evicted_op import _handler
from coordinator_core.ops.dispatch_emit.tests.test_halt_tree_evict import RUN, _git

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

OLD = b"a = 1\n"
NEW_HEAD = b"a = 2\n"
OWN = b"a = 1\nown = 1\n"


def _manifest(repo: Path, baseline: dict | None = None) -> Path:
    rec = repo / "state" / "warp" / RUN
    rec.mkdir(parents=True, exist_ok=True)
    doc = {"rows": [], "doc_writes": [], "review_declared_paths": ["t.py"]}
    if baseline is not None:
        doc["write_baseline"] = baseline
    (rec / "manifest.json").write_text(json.dumps(doc), encoding="utf-8")
    return rec


def _world(tmp_path: Path, *, entry: dict | None, baseline: dict | None = None, head: bytes = NEW_HEAD,
           tree: bytes = NEW_HEAD) -> tuple[Path, Path]:
    """Repo whose HEAD holds `head` for t.py, tree holding `tree`, a record carrying `OWN` as its own delta."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "t.py").write_bytes(head)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "H")
    (repo / "t.py").write_bytes(tree)
    rec = _manifest(repo, baseline)
    oid = write_object(resolve_git_common_dir(repo), b"blob", OWN)
    (rec / "withheld-blobs").mkdir()
    (rec / "withheld-blobs" / oid).write_bytes(OWN)
    parked = {"blob": oid, "head": oid}
    if entry is not None:
        parked.update(entry)
    (rec / "evicted.json").write_text(json.dumps({"t.py": parked}), encoding="utf-8")
    (rec / WITHHELD_OWN_DELTA_FILE).write_text(json.dumps({"paths": {"t.py": {"blob": oid}}}), encoding="utf-8")
    return repo, rec


def _records(rec: Path) -> tuple[dict, dict]:
    return (json.loads((rec / "evicted.json").read_text(encoding="utf-8")),
            json.loads((rec / WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))["paths"])


def test_a_head_equal_file_is_left_untouched_and_the_record_is_dropped(tmp_path):
    repo, rec = _world(tmp_path, entry={"base": blob_sha(OLD)})

    result = hte.restore_own_delta(repo, rec, RUN)

    assert result == {"t.py": {"status": "head-superseded"}}
    assert (repo / "t.py").read_bytes() == NEW_HEAD
    evicted, withheld = _records(rec)
    assert "t.py" not in evicted and "t.py" not in withheld


def test_a_tree_holding_the_record_base_still_restores_the_own_delta(tmp_path):
    repo, rec = _world(tmp_path, entry={"base": blob_sha(OLD)}, head=OLD, tree=OLD)

    assert hte.restore_own_delta(repo, rec, RUN) == {"t.py": {"status": "restored"}}
    assert (repo / "t.py").read_bytes() == OWN
    assert "t.py" in _records(rec)[0]


def test_bytes_differing_from_both_base_and_head_write_nothing(tmp_path):
    foreign = b"a = 3\n"
    repo, rec = _world(tmp_path, entry={"base": blob_sha(OLD)}, tree=foreign)

    assert hte.restore_own_delta(repo, rec, RUN) == {"t.py": {"status": "skipped", "reason": "restore-drift"}}
    assert (repo / "t.py").read_bytes() == foreign
    assert "t.py" in _records(rec)[0]


def test_a_record_with_no_recoverable_base_writes_nothing_and_does_not_refuse(tmp_path):
    repo, rec = _world(tmp_path, entry=None, head=OLD, tree=OLD)

    assert hte.restore_own_delta(repo, rec, RUN) == {"t.py": {"status": "skipped", "reason": "unknown-base"}}
    assert (repo / "t.py").read_bytes() == OLD
    assert "refused" not in _handler({"run_id": RUN}, repo)


def test_a_write_baseline_names_the_base_of_a_legacy_record(tmp_path):
    repo, rec = _world(tmp_path, entry=None, baseline={"t.py": blob_sha(OLD)}, head=OLD, tree=OLD)

    assert hte.restore_own_delta(repo, rec, RUN) == {"t.py": {"status": "restored"}}
    assert (repo / "t.py").read_bytes() == OWN


def test_a_write_baseline_older_than_head_marks_a_legacy_record_superseded(tmp_path):
    repo, rec = _world(tmp_path, entry=None, baseline={"t.py": blob_sha(OLD)})

    assert hte.restore_own_delta(repo, rec, RUN) == {"t.py": {"status": "head-superseded"}}
    assert (repo / "t.py").read_bytes() == NEW_HEAD


def test_the_op_counts_head_superseded_as_settled(tmp_path):
    repo, rec = _world(tmp_path, entry={"base": blob_sha(OLD)})

    out = _handler({"run_id": RUN}, repo)

    assert "refused" not in out
    assert out["paths"]["t.py"]["status"] == "head-superseded"
    assert (repo / "t.py").read_bytes() == NEW_HEAD


def test_evict_stamps_the_head_blob_as_base_and_null_for_an_untracked_path(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "t.py").write_bytes(OLD)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "H")
    (repo / "t.py").write_bytes(OWN)
    (repo / "n.py").write_bytes(b"new\n")

    index = hte.evict(repo, tmp_path / "rec", ["t.py", "n.py"])

    assert index["t.py"]["base"] == blob_sha(OLD)
    assert index["n.py"]["base"] is None
