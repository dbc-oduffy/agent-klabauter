"""review.reverify classes a write-set red that is green at the run base but red at the current HEAD as pre_existing."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from coordinator_core.git import run as git_run
from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops import reverify_base_measure
from coordinator_core.ops.tests.test_review_reverify import (
    _NOWIN,
    _REAL_POPEN,
    PREFIX,
    SESSION,
    _manifest_path,
    _set_base,
    world,  # noqa: F401  (fixture)
)
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

NODE = "tests/test_plain.py::test_p"


def _git(root, *argv) -> str:
    return git_setup.run(
        ["git", "-C", str(root), *argv], check=True, capture_output=True, text=True, creationflags=_NOWIN
    ).stdout.strip()


@pytest.fixture
def moved(world, monkeypatch):  # noqa: F811
    """A committed seed (the run base) plus one later commit (HEAD); ``measured`` logs each measure_ids call."""
    root, _orig, _ = world
    monkeypatch.setattr(subprocess, "Popen", _REAL_POPEN)
    for argv in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                 ["add", "pkg", "tests"], ["commit", "-q", "-m", "seed"]):
        _git(root, *argv)
    base = _git(root, "rev-parse", "HEAD")
    _git(root, "commit", "-q", "--allow-empty", "-m", "later")
    head = _git(root, "rev-parse", "HEAD")
    _set_base(root, base)
    measured: list = []
    verdicts = {"head": ({NODE}, set(), None)}

    def measure_ids(sha, ids, cwd, timeout_s=None):
        measured.append((sha, list(ids)))
        if sha == base:
            return set(), set(ids), None
        red, green, err = verdicts["head"]
        return set(red) & set(ids), set(green) | (set(ids) - set(red)), err

    monkeypatch.setattr(reverify_base_measure, "measure_ids", measure_ids)
    return SimpleNamespace(root=root, base=base, head=head, measured=measured, verdicts=verdicts)


def _call(m, **kw):
    return rr.review_reverify(m.root, base=m.base, slice_prefix=PREFIX, session_id=SESSION, failing=[NODE], **kw)


def _record(m, out) -> dict:
    return json.loads((m.root / out["record"]).read_text(encoding="utf-8"))


def test_a_red_at_head_that_is_green_at_base_is_pre_existing(moved) -> None:
    out = _call(moved)

    assert out["error"] is None
    assert out["pre_existing"] == [NODE]
    assert out["unattributed"] == [] and out["reverted"] == []
    assert [sha for sha, _ in moved.measured] == [moved.base, moved.head]
    assert moved.measured[1][1] == [NODE]


def test_the_head_verdict_is_recorded_under_its_sha_and_never_as_a_recorded_pre_existing(moved) -> None:
    record = _record(moved, _call(moved))

    assert record["head_measured"] == {"sha": moved.head, "red": [NODE], "green": []}
    assert record["pre_existing"] == []
    assert NODE in record["base_measured"]["green"] and NODE not in record["base_measured"]["red"]


def test_a_head_verdict_is_reused_while_head_is_unchanged(moved) -> None:
    _call(moved)
    moved.measured.clear()

    out = _call(moved)

    assert out["pre_existing"] == [NODE]
    assert moved.measured == []


def test_a_head_that_moved_on_to_a_fix_stops_excusing_the_id(moved) -> None:
    assert _call(moved)["pre_existing"] == [NODE]
    _git(moved.root, "commit", "-q", "--allow-empty", "-m", "fix")
    moved.verdicts["head"] = (set(), {NODE}, None)
    moved.measured.clear()

    out = _call(moved)

    assert out["pre_existing"] == []
    assert [sha for sha, _ in moved.measured] == [_git(moved.root, "rev-parse", "HEAD")]


def test_a_green_at_head_id_is_not_pre_existing(moved) -> None:
    moved.verdicts["head"] = (set(), {NODE}, None)

    out = _call(moved)

    assert out["pre_existing"] == []
    assert _record(moved, out)["head_measured"] == {"sha": moved.head, "red": [], "green": [NODE]}


def test_an_unmeasured_head_excuses_nothing(moved) -> None:
    moved.verdicts["head"] = (set(), set(), "base export failed")

    out = _call(moved)

    assert out["pre_existing"] == []
    assert out["head_measure_error"] == "base export failed"


def test_head_equal_to_the_base_runs_no_head_measure(moved) -> None:
    _git(moved.root, "reset", "-q", "--hard", moved.base)

    out = _call(moved)

    assert out["pre_existing"] == []
    assert [sha for sha, _ in moved.measured] == [moved.base]


def test_a_red_at_base_is_measured_once_and_gets_no_head_pass(moved, monkeypatch) -> None:
    monkeypatch.setattr(reverify_base_measure, "measure_ids", lambda sha, ids, cwd, t=None: (set(ids), set(), None))

    out = _call(moved)

    assert out["pre_existing"] == [NODE]
    assert "head_measure_error" not in out


def _record_candidate(moved, sha) -> None:
    path = _manifest_path(moved.root)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["commits"] = [sha]
    path.write_text(json.dumps(data), encoding="utf-8")


def test_a_head_that_carries_the_runs_own_commit_keeps_the_id_blocking(moved) -> None:
    _record_candidate(moved, moved.head)

    out = _call(moved)

    assert NODE not in out["pre_existing"]
    assert [sha for sha, _ in moved.measured] == [moved.base]


def test_a_head_descending_from_the_runs_own_commit_keeps_the_id_blocking(moved) -> None:
    _record_candidate(moved, moved.head)
    _git(moved.root, "commit", "-q", "--allow-empty", "-m", "peer")

    out = _call(moved)

    assert NODE not in out["pre_existing"]
    assert [sha for sha, _ in moved.measured] == [moved.base]


def test_a_head_apart_from_the_runs_own_commit_still_excuses_the_id(moved) -> None:
    _git(moved.root, "checkout", "-q", "-b", "side", moved.base)
    _git(moved.root, "commit", "-q", "--allow-empty", "-m", "own")
    own = _git(moved.root, "rev-parse", "HEAD")
    _git(moved.root, "checkout", "-q", "-")
    _record_candidate(moved, own)

    out = _call(moved)

    assert out["pre_existing"] == [NODE]


def test_a_failed_ancestry_probe_counts_as_carried(moved, monkeypatch) -> None:
    _record_candidate(moved, "c" * 40)
    monkeypatch.setattr(git_run, "run_git", lambda *a, **k: SimpleNamespace(returncode=128, stdout="", stderr=""))

    out = _call(moved)

    assert NODE not in out["pre_existing"]
    assert [sha for sha, _ in moved.measured] == [moved.base]
