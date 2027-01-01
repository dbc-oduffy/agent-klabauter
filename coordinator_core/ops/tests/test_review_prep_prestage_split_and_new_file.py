"""review.prep freezes the run's own delta from the stage preimage, and reads a path new in the tree as its own."""

from __future__ import annotations

import subprocess
from pathlib import Path

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
from coordinator_core.win_portability import no_console_creationflags

PATH = "pkg/mod.py"
BIG = 400


def _rows(**edits: str) -> bytes:
    rows = [f"line_{i} = {i}" for i in range(1, BIG + 1)]
    for key, text in edits.items():
        rows[int(key.split("_")[1]) - 1] = text
    return ("\n".join(rows) + "\n").encode()


def test_pre_stage_view_drops_foreign_hunks_of_a_coarse_file() -> None:
    head = _rows()
    edits = {f"l_{i}": f"line_{i} = 'PRE'" for i in range(5, 395, 2)}
    pre = _rows(**edits)
    tree = _rows(**edits, l_200="line_200 = 'OWN'")
    # head against pre and tree: changed middle past the match bound, so only anchored matching splits it
    from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc
    from coordinator_core.ops.dispatch_emit.own_hunk_candidate import _key

    assert rhc.exceeds_match_bound(_key(head), _key(tree))
    view = rp._pre_stage_view(head, pre, tree)
    assert view is not None
    lines = view.decode().splitlines()
    assert lines[199] == "line_200 = 'OWN'"
    assert "line_5 = 'PRE'" not in lines and lines[4] == "line_5 = 5"


def _repo(tmp_path: Path, tracked: bool) -> Path:
    def git(*a: str) -> None:
        git_setup.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True, **no_console_creationflags())

    git("init", "-q")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    (tmp_path / "seed.txt").write_text("x\n")
    if tracked:
        (tmp_path / PATH).parent.mkdir()
        (tmp_path / PATH).write_bytes(_rows())
        git("add", "-A")
    else:
        git("add", "seed.txt")
    git("commit", "-q", "-m", "seed")
    return tmp_path


def test_pre_stage_dirt_refusal_falls_back_to_the_stage_preimage(tmp_path, monkeypatch) -> None:
    repo = _repo(tmp_path, tracked=True)
    (repo / PATH).write_bytes(_rows(l_9="line_9 = 'OWN'"))
    monkeypatch.setattr(
        ohc, "candidate",
        lambda *a, **k: {"refused": ohc.PRE_STAGE_DIRT, "lines": "all", "owner": ohc.UNKNOWN_OWNER, "foreign": [], "unexplained": 54},
    )
    monkeypatch.setattr(ohc, "_peer_dirs", lambda *a: {})
    marker = _rows(l_9="line_9 = 'OWN'")
    monkeypatch.setattr(rp, "_pre_stage_views", lambda root, run, paths, skip=(): {PATH: marker})
    view = rp._own_hunk_views(repo, "run-a", [PATH])[PATH]
    assert view.view == marker and view.has_view and not view.drop and view.named == (("pre-stage", "pre-stage"),)
    # a live peer declaring the path, or any other run's record of it, keeps the refusal
    monkeypatch.setattr(ohc, "_peer_dirs", lambda *a: {"run-c": tmp_path})
    assert rp._own_hunk_views(repo, "run-a", [PATH])[PATH].view is None
    monkeypatch.setattr(ohc, "_peer_dirs", lambda *a: {})
    kept = rp._own_hunk_views(repo, "run-a", [PATH], {PATH: ("run-b",)})[PATH]
    assert kept.view is None and kept.named[0][0] == "refused"


def test_pre_stage_dirt_without_a_snapshot_still_refuses(tmp_path, monkeypatch) -> None:
    repo = _repo(tmp_path, tracked=True)
    (repo / PATH).write_bytes(_rows(l_9="line_9 = 'OWN'"))
    monkeypatch.setattr(
        ohc, "candidate",
        lambda *a, **k: {"refused": ohc.PRE_STAGE_DIRT, "lines": "all", "owner": ohc.UNKNOWN_OWNER, "foreign": [], "unexplained": 3},
    )
    monkeypatch.setattr(rp, "_pre_stage_views", lambda root, run, paths, skip=(): {})
    assert rp._own_hunk_views(repo, "run-a", [PATH])[PATH].named[0][0] == "refused"


def test_path_new_in_the_tree_reaches_the_candidate_against_empty_head(tmp_path, monkeypatch) -> None:
    repo = _repo(tmp_path, tracked=False)
    (repo / PATH).parent.mkdir()
    (repo / PATH).write_bytes(_rows())
    seen = {}

    def cand(root, run_id, path, head, tree, declared=None):
        seen["head"] = head
        return {"bytes": tree, "excluded": []}

    monkeypatch.setattr(ohc, "candidate", cand)
    view = rp._own_hunk_views(repo, "run-a", [PATH], {PATH: ()})[PATH]
    assert seen["head"] == b"" and view.has_view and view.named == ()


def test_a_literal_pathspec_is_read_as_its_file_and_keyed_as_given(tmp_path, monkeypatch) -> None:
    repo = _repo(tmp_path, tracked=True)
    (repo / PATH).write_bytes(_rows(l_9="line_9 = 'OWN'"))
    monkeypatch.setattr(ohc, "candidate", lambda root, run, path, head, tree, declared=None: {"bytes": tree, "excluded": []})
    spec = f":(literal){PATH}"
    views = rp._own_hunk_views(repo, "run-a", [spec], {spec: ()})
    assert list(views) == [spec] and views[spec].has_view and views[spec].named == ()
