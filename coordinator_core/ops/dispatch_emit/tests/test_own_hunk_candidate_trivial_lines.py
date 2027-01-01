"""`own_hunk_candidate.candidate`: a line that is short or recorded by many peers is no evidence that a peer wrote a
coarse hunk; a contiguous run or a distinctive line from one peer still names that peer."""

from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from coordinator_core.ops import review_prep
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PATH = "pkg/big.py"
RUN = "ask-20261218T023150-b6681d"
OWNERS = 30
COMMON = 'raise NotImplementedError("subclass must implement")'
DISTINCT = "result = compute_unique_marker_value(alpha_channel)"


def _rows(middle: str) -> list:
    return [f"head_{i} = {i}" for i in range(600)] + [f"{middle}_{i} = {i}" for i in range(300)] + [
        f"tail_{i} = {i}" for i in range(600)
    ]


def _text(rows: list) -> bytes:
    return ("\n".join(rows) + "\n").encode("utf-8")


def _head() -> bytes:
    return _text(_rows("m"))


def _tree(extras: list) -> bytes:
    rows = _rows("own")
    for n, line in enumerate(extras):
        rows.insert(50 + 7 * n, line)
    return _text(rows)


def _peer_blob(extras: list) -> bytes:
    return _text(_rows("m") + extras)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)

    def git(*args, data=None):
        return git_setup.run(["git", *args], cwd=str(root), input=data, capture_output=True, check=True,
                              **no_console_creationflags()).stdout.decode().strip()

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    git("config", "core.autocrlf", "false")
    (root / PATH).write_bytes(_head())
    git("add", ".")
    git("commit", "-q", "-m", "seed")
    (root / RECORD_DIR_ROOT / RUN).mkdir(parents=True)
    return root, git


def _peer(repo, n: int, extras: list, stamp: str = "") -> str:
    root, git = repo
    stamp = stamp or time.strftime("%Y%m%dT%H%M", time.gmtime())
    name = f"ask-{stamp}{n:02d}-a0{n:04x}"
    sha = git("hash-object", "-w", "--stdin", data=_peer_blob(extras))
    rdir = root / RECORD_DIR_ROOT / name
    rdir.mkdir(parents=True)
    (rdir / "kept.json").write_text(json.dumps({"chunks": {"C1": {"paths": {PATH: sha}}}}), encoding="utf-8")
    return name


def _own(repo, tree: bytes) -> bytes:
    root, git = repo
    sha = git("hash-object", "-w", "--stdin", data=tree)
    (root / RECORD_DIR_ROOT / RUN / "kept.json").write_text(
        json.dumps({"chunks": {"C1": {"paths": {PATH: sha}}}}), encoding="utf-8")
    return tree


def _coincident_owners(repo) -> list:
    return [_peer(repo, n, [COMMON, f"v_{n} = 1"]) for n in range(OWNERS)]


def _extras(*more: str) -> list:
    return [COMMON, *[f"v_{n} = 1" for n in range(OWNERS)], *more]


def test_thirty_owners_sharing_only_trivial_lines_name_nobody(repo):
    root, _git = repo
    _coincident_owners(repo)

    start = time.process_time()
    res = ohc.candidate(root, RUN, PATH, _head(), _own(repo, _tree(_extras())), declared=True)
    elapsed = time.process_time() - start

    assert res.get("refused") != ohc.COARSE and "peers" not in res
    assert res == {"bytes": _tree(_extras()), "excluded": []}
    assert elapsed < 0.5


def test_a_distinctive_line_names_exactly_its_owner(repo):
    root, _git = repo
    _coincident_owners(repo)
    real = _peer(repo, OWNERS, [DISTINCT])

    res = ohc.candidate(root, RUN, PATH, _head(), _own(repo, _tree(_extras(DISTINCT))), declared=True)

    assert res["refused"] == ohc.COARSE and res["owner"] == real
    assert res["peers"] == {real: 1}


def test_a_contiguous_run_of_short_lines_names_its_owner(repo):
    root, _git = repo
    _coincident_owners(repo)
    run = ["a_1 = 1", "b_2 = 2", "c_3 = 3"]
    real = _peer(repo, OWNERS, run)
    tree_rows = _rows("own")
    tree_rows[100:100] = run
    tree = _text(tree_rows)

    res = ohc.candidate(root, RUN, PATH, _head(), _own(repo, tree), declared=True)

    assert res["refused"] == ohc.COARSE and res["owner"] == real
    assert res["peers"] == {real: 3}


def test_short_lines_scattered_in_the_tree_are_not_a_run(repo):
    root, _git = repo
    real = _peer(repo, 0, ["a_1 = 1", "b_2 = 2", "c_3 = 3"])
    tree_rows = _rows("own")
    for n, line in enumerate(["a_1 = 1", "b_2 = 2", "c_3 = 3"]):
        tree_rows.insert(100 + 9 * n, line)

    res = ohc.candidate(root, RUN, PATH, _head(), _own(repo, _text(tree_rows)), declared=True)

    assert real not in str(res.get("owner", "")) and "bytes" in res


def test_one_distinctive_line_from_a_week_old_peer_names_nobody(repo):
    root, _git = repo
    old = time.strftime("%Y%m%dT%H%M", time.gmtime(time.time() - ohc.LONE_LINE_PEER_AGE_S - 86400))
    _peer(repo, OWNERS, [DISTINCT], stamp=old)

    res = ohc.candidate(root, RUN, PATH, _head(), _own(repo, _tree(_extras(DISTINCT))), declared=True)

    assert res.get("refused") != ohc.COARSE and "peers" not in res


def _unreadable_peer(repo, stamp: str) -> str:
    root, _git = repo
    name = f"ask-{stamp}00-a0dead"
    rdir = root / RECORD_DIR_ROOT / name
    rdir.mkdir(parents=True)
    (rdir / "kept.json").write_text(json.dumps({"chunks": {"C1": {"paths": {PATH: "1" * 40}}}}), encoding="utf-8")
    return name


def test_a_week_old_peer_whose_recorded_blob_is_gone_names_nobody(repo):
    root, _git = repo
    _unreadable_peer(repo, time.strftime("%Y%m%dT%H%M", time.gmtime(time.time() - ohc.LONE_LINE_PEER_AGE_S - 86400)))

    res = ohc.candidate(root, RUN, PATH, _head(), _own(repo, _tree(_extras(DISTINCT))), declared=True)

    assert res.get("refused") != ohc.COARSE and "peers" not in res


def test_a_young_peer_whose_recorded_blob_is_gone_is_still_named(repo):
    root, _git = repo
    young = _unreadable_peer(repo, time.strftime("%Y%m%dT%H%M", time.gmtime()))

    res = ohc.candidate(root, RUN, PATH, _head(), _own(repo, _tree(_extras(DISTINCT))), declared=True)

    assert res["refused"] == ohc.COARSE and res["peers"] == {young: 1}
    assert res["missing"] == {young: ["1" * 12]}
    why = review_prep._refusal_why(RUN, res, young, root, PATH)
    assert f"blob is missing from this repo, so its lines cannot be compared ({young}: {'1' * 12})" in why
    assert "adds lines the file also adds" not in why
    assert "dispatch.release_halted_path" in why and "lapses 7 days" in why


def _halt(root, name: str, **marker) -> None:
    (root / RECORD_DIR_ROOT / name / "halted.json").write_text(
        json.dumps({"run_id": name, "status": "halted", **marker}), encoding="utf-8")


@pytest.mark.parametrize("marker", [
    {"released_paths": {PATH: {"reason": "not mine", "at": "2026-12-20T00:00:00Z"}}},
    {"status": "superseded"},
])
def test_a_young_peer_that_gave_the_path_up_no_longer_claims_it_by_a_missing_blob(repo, marker):
    root, _git = repo
    _halt(root, _unreadable_peer(repo, time.strftime("%Y%m%dT%H%M", time.gmtime())), **marker)

    res = ohc.candidate(root, RUN, PATH, _head(), _own(repo, _tree(_extras(DISTINCT))), declared=True)

    assert res.get("refused") != ohc.COARSE and "peers" not in res


def test_a_released_peers_readable_lines_still_name_it(repo):
    root, _git = repo
    real = _peer(repo, OWNERS, [DISTINCT])
    _halt(root, real, released_paths={PATH: {"reason": "not mine", "at": "2026-12-20T00:00:00Z"}})

    res = ohc.candidate(root, RUN, PATH, _head(), _own(repo, _tree(_extras(DISTINCT))), declared=True)

    assert res["refused"] == ohc.COARSE and res["peers"] == {real: 1} and "missing" not in res
    assert "blob is missing" not in review_prep._refusal_why(RUN, res, real, root, PATH)
