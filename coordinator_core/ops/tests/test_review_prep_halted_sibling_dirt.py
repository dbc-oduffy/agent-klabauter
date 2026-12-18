"""A path a halted, unlanded sibling run owns is the sibling's: review.prep adopts none of it for this run.

Drives ``rp._without_foreign_claimed`` (stage-snapshot dirt) and ``rp._without_sibling_owned`` (measured
paths) over synthetic record dirs: the halted sibling's manifest, edit journal or withheld set names the
path and the run's own edit journal never wrote it; a landed sibling, or a path the run itself journaled, is
still adopted.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import land_run, own_edit_journal, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session import claim_index, touch_record

pytestmark = pytest.mark.cadence

RUN = "ask-20261218T144029-d8c441"
SIB = "ask-20261218T160955-6b4102"
SESSION = "sess-own"
THEIRS = "plugin/Tests/native-tools-expected.json"
MINE = "server/src/headless/capture-health-check.test.ts"
JOURNALED_BY_SIB = "plugin/Source/ManageMetahuman.cpp"


class _Table(dict):
    recorded_kind: dict = {}


def _journal(repo: Path, run: str, path: str) -> None:
    rdir = record_dir(repo, run)
    rdir.mkdir(parents=True, exist_ok=True)
    entry = {"kind": own_edit_journal.KIND_WRITE, "path": path, "run_id": run, "old": "", "new": "x\n"}
    with own_edit_journal.journal_path(rdir).open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(entry) + "\n")


def _sibling(repo: Path, status: str) -> None:
    rdir = record_dir(repo, SIB)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": [THEIRS]}), encoding="utf-8")
    (rdir / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")
    _journal(repo, SIB, JOURNALED_BY_SIB)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    record_dir(tmp_path, RUN).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(wrd, "_peer_view", lambda *a, **kw: [])
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: False)
    monkeypatch.setattr(land_run, "_firing_sessions", lambda *a, **kw: {SESSION})
    monkeypatch.setattr(land_run, "_prior_pass_sessions", lambda *a, **kw: set())
    monkeypatch.setattr(land_run, "_bounded_claim_lookup", lambda _ci, paths, root: _Table({p: [SESSION] for p in paths}))
    monkeypatch.setattr(touch_record, "kind_blocks_a_peer_commit", lambda kind: True)
    monkeypatch.setattr(rp, "lineage_self_sessions", lambda *a, **kw: set())
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **kw: _Table({p: [SESSION] for p in paths}))
    return tmp_path


def test_a_halted_siblings_declared_and_journaled_dirt_is_not_adopted(repo: Path) -> None:
    _sibling(repo, "halted")
    _journal(repo, RUN, MINE)

    kept = rp._without_foreign_claimed(repo, [THEIRS, JOURNALED_BY_SIB, MINE], SESSION, RUN)

    assert kept == [MINE]


def test_a_halted_siblings_path_is_not_a_measured_adoption(repo: Path) -> None:
    _sibling(repo, "halted")
    _journal(repo, RUN, MINE)

    assert rp._without_sibling_owned(repo, [THEIRS, JOURNALED_BY_SIB, MINE], RUN) == [MINE]


def test_a_path_the_runs_own_journal_wrote_is_adopted_though_the_sibling_names_it(repo: Path) -> None:
    _sibling(repo, "halted")
    _journal(repo, RUN, THEIRS)

    assert rp._without_foreign_claimed(repo, [THEIRS], SESSION, RUN) == [THEIRS]
    assert rp._without_sibling_owned(repo, [THEIRS], RUN) == [THEIRS]


def test_a_landed_sibling_does_not_suppress_adoption(repo: Path) -> None:
    _sibling(repo, "landed")

    assert rp._without_foreign_claimed(repo, [THEIRS, JOURNALED_BY_SIB], SESSION, RUN) == [THEIRS, JOURNALED_BY_SIB]
    assert rp._without_sibling_owned(repo, [THEIRS], RUN) == [THEIRS]
