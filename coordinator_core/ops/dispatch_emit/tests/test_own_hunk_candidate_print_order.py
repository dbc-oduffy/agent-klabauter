"""`own_hunk_candidate.candidate`: a block both runs recorded is attributed by print order from `print_log.jsonl`.

Peer first proves the block foreign, own first keeps it, a null or overlapping window is a tie (kept own and
named in `ambiguous`), and a dropped print proves nothing."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

X = "pkg/shared.py"
OWN = "ask-20261130T100000-aaaaaa"
PEER = "ask-20261130T100001-bbbbbb"
LINES = 200
SHARED = "x_110 = 'SHARED'"
OWN_LINE = "x_50 = 'OWN'"


def _git(args, cwd: Path) -> str:
    return git_setup.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
                          **no_console_creationflags()).stdout.strip()


def _body(**edits: str) -> bytes:
    rows = [f"x_{i} = {i}" for i in range(1, LINES + 1)]
    for line, text in edits.items():
        rows[int(line[1:]) - 1] = text
    return ("\n".join(rows) + "\n").encode("utf-8")


def _blob(root: Path, data: bytes) -> str:
    return subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=str(root), input=data, capture_output=True,
                          check=True, **no_console_creationflags()).stdout.decode().strip()


def _rdir(root: Path, run_id: str) -> Path:
    path = root / RECORD_DIR_ROOT / run_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _print(root: Path, run_id: str, data: bytes, at: float, window_start, *, latest: bool = True) -> str:
    """Log a print of X holding `data`; `latest` also makes it the run's `write_prints.json` entry."""
    sha = _blob(root, data)
    rdir = _rdir(root, run_id)
    with (rdir / "print_log.jsonl").open("a", encoding="utf-8", newline="\n") as log:
        log.write(json.dumps({"path": X, "sha": sha, "at": at, "window_start": window_start}) + "\n")
    if latest:
        (rdir / "write_prints.json").write_text(json.dumps({X: sha}), encoding="utf-8")
    return sha


def _drop(root: Path, run_id: str) -> None:
    with (_rdir(root, run_id) / "print_log.jsonl").open("a", encoding="utf-8", newline="\n") as log:
        log.write(json.dumps({"path": X, "at": 1.0, "drop": True}) + "\n")


def _kept(root: Path, run_id: str, sha: str) -> None:
    (_rdir(root, run_id) / "kept.json").write_text(json.dumps({"chunks": {"C1": {"paths": {X: sha}}}}), encoding="utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    _git(["config", "core.autocrlf", "false"], root)
    (root / "pkg").mkdir()
    (root / X).write_bytes(_body())
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    return root


def _head(root: Path) -> bytes:
    return subprocess.run(["git", "show", f"HEAD:{X}"], cwd=str(root), capture_output=True, check=True,
                          **no_console_creationflags()).stdout


def _run(root: Path, tree: bytes) -> dict:
    return ohc.candidate(root, OWN, X, _head(root), tree, declared=False)


TREE = _body(l50=OWN_LINE, l110=SHARED)
OWN_ONLY = _body(l50=OWN_LINE)


def test_the_peer_printing_first_makes_the_shared_block_foreign_and_keeps_the_own_hunk(repo):
    _print(repo, PEER, _body(l110=SHARED), at=100.0, window_start=99.0)
    _print(repo, OWN, TREE, at=201.0, window_start=200.0)

    out = _run(repo, TREE)

    assert out == {"bytes": OWN_ONLY, "excluded": [{"lines": "110", "owner": PEER}]}


def test_the_run_printing_first_keeps_the_shared_block_and_names_no_tie(repo):
    _print(repo, OWN, TREE, at=100.0, window_start=99.0)
    _print(repo, PEER, _body(l110=SHARED), at=201.0, window_start=200.0)

    assert _run(repo, TREE) == {"bytes": TREE, "excluded": []}


@pytest.mark.parametrize(
    ("peer", "own"),
    [
        pytest.param((100.0, None), (200.0, None), id="null-windows"),
        pytest.param((150.0, 149.0), (160.0, 140.0), id="overlapping-windows"),
        pytest.param((100.0, 99.0), (201.0, None), id="own-window-unknown"),
    ],
)
def test_a_tie_keeps_the_block_own_and_names_it_ambiguous(repo, peer, own):
    _print(repo, PEER, _body(l110=SHARED), at=peer[0], window_start=peer[1])
    _print(repo, OWN, TREE, at=own[0], window_start=own[1])

    out = _run(repo, TREE)

    assert out == {"bytes": TREE, "excluded": [], "ambiguous": [{"lines": "110", "owner": PEER}]}


def test_the_boundary_peer_at_equal_to_the_run_window_start_is_foreign(repo):
    _print(repo, PEER, _body(l110=SHARED), at=200.0, window_start=199.0)
    _print(repo, OWN, TREE, at=201.0, window_start=200.0)

    assert _run(repo, TREE)["excluded"] == [{"lines": "110", "owner": PEER}]


def test_a_kept_blob_of_the_run_lineage_holding_the_block_keeps_it_own_even_when_the_peer_printed_first(repo):
    _print(repo, PEER, _body(l110=SHARED), at=100.0, window_start=99.0)
    _print(repo, OWN, TREE, at=201.0, window_start=200.0)
    _kept(repo, OWN, _blob(repo, _body(l110=SHARED)))

    out = _run(repo, TREE)

    assert out["excluded"] == [] and out["bytes"] == TREE and "ambiguous" not in out


def test_a_dropped_peer_print_proves_nothing_and_the_block_stays_own_as_a_tie(repo):
    _print(repo, PEER, _body(l110=SHARED), at=100.0, window_start=99.0)
    _drop(repo, PEER)
    _print(repo, OWN, TREE, at=201.0, window_start=200.0)

    out = _run(repo, TREE)

    assert out == {"bytes": TREE, "excluded": [], "ambiguous": [{"lines": "110", "owner": PEER}]}


def test_a_dropped_run_print_proves_nothing_so_the_block_it_alone_held_is_not_own(repo):
    _print(repo, OWN, TREE, at=100.0, window_start=99.0, latest=False)
    _drop(repo, OWN)
    _print(repo, OWN, OWN_ONLY, at=300.0, window_start=299.0)
    _print(repo, PEER, _body(l110=SHARED), at=201.0, window_start=200.0)

    assert _run(repo, TREE) == {"bytes": OWN_ONLY, "excluded": [{"lines": "110", "owner": PEER}]}


def test_a_block_only_in_an_earlier_run_print_is_own_when_that_print_predates_the_peer_window(repo):
    _print(repo, OWN, TREE, at=100.0, window_start=99.0, latest=False)
    _print(repo, OWN, OWN_ONLY, at=300.0, window_start=299.0)
    _print(repo, PEER, _body(l110=SHARED), at=201.0, window_start=200.0)

    assert _run(repo, TREE) == {"bytes": TREE, "excluded": []}


def test_a_block_only_in_an_earlier_run_print_that_postdates_the_peer_window_stays_foreign(repo):
    _print(repo, PEER, _body(l110=SHARED), at=100.0, window_start=99.0)
    _print(repo, OWN, TREE, at=250.0, window_start=249.0, latest=False)
    _print(repo, OWN, OWN_ONLY, at=300.0, window_start=299.0)

    assert _run(repo, TREE) == {"bytes": OWN_ONLY, "excluded": [{"lines": "110", "owner": PEER}]}


def test_an_excluded_block_sharing_a_changed_line_with_a_run_print_block_is_mixed(repo):
    _print(repo, PEER, _body(l110=SHARED), at=100.0, window_start=99.0)
    _print(repo, OWN, _body(l50=OWN_LINE, l110="x_110 = 'OWN VARIANT'"), at=201.0, window_start=200.0)

    out = _run(repo, TREE)

    assert out["excluded"] == [{"lines": "110", "owner": PEER, "mixed": True}]
    assert out["bytes"] == OWN_ONLY


def test_every_hunk_proved_foreign_keeps_the_refusal_with_its_owner(repo):
    _print(repo, PEER, _body(l110=SHARED), at=100.0, window_start=99.0)
    _print(repo, OWN, _body(l110=SHARED), at=201.0, window_start=200.0)

    out = _run(repo, _body(l110=SHARED))

    assert out["refused"] == ohc.NO_EVIDENCE and out["owner"] == PEER and "bytes" not in out
