"""record_halted_run_landed accepts a path whose HEAD blob holds the run's own hunks after a later merge added another
lineage's hunk beside them (the 0a1356 shape), and still refuses a path whose own hunk is missing from HEAD."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_tree_evict, halted_hold_release
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_run_landed as op
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "warp-2026-12-10-reverify-0a1356-20261210T163414-af6da5"
REL = "mod.py"
BASE = "X = 1\n\ndef f():\n    return X\n"
OWN = "X = 2\n\ndef f():\n    return X\n"
PEER_TAIL = "\n\ndef g():\n    X = 1\n    return X\n"


def _git(repo: Path, *args: str) -> str:
    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(repo), check=True,
        capture_output=True, text=True, **no_console_creationflags(),
    )
    return done.stdout.strip()


def _commit(repo: Path, text: str, msg: str) -> str:
    (repo / REL).write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "add", "--", REL)
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _stub_launch(monkeypatch):
    monkeypatch.setattr(op, "_launch", lambda root, run_id: True)


def _halted_run(root: Path, base_sha: str) -> None:
    """The run's evicted blob is OWN over `base_sha`; its marker withholds `REL`."""
    (root / REL).write_text(OWN, encoding="utf-8", newline="\n")
    rdir = record_dir(root, RUN)
    rdir.mkdir(parents=True, exist_ok=True)
    halt_tree_evict.evict(root, rdir, [REL])
    (rdir / "halted.json").write_text(
        json.dumps({
            "status": "halted", "halted": "x", "sizing_rel": None, "run_base_sha": base_sha,
            "run_artifacts": {"withheld": {REL: "r"}},
        }),
        encoding="utf-8",
    )
    (root / REL).write_text(BASE, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path: Path):
    _git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("state/\nscratch/\n", encoding="utf-8")
    _git(tmp_path, "add", "--", ".gitignore")
    base = _commit(tmp_path, BASE, "base")
    _halted_run(tmp_path, base)
    return tmp_path, base


def test_a_later_merge_adding_a_recurring_removed_line_still_records_landed(repo) -> None:
    root, _base = repo
    landed = _commit(root, OWN, "land the run's hunk")
    _commit(root, OWN + PEER_TAIL, "merge another lineage's hunk, which recurs the removed line")

    assert not halted_hold_release._hunks_present(BASE, OWN, OWN + PEER_TAIL)  # the anchored check alone refuses
    out = op._handler({"run_id": RUN, "sha": landed}, root)

    assert out["ok"], out
    assert land_run.chain_blobs_off_head(root, RUN) == []


def test_a_path_whose_own_hunk_is_missing_from_head_still_refuses(repo) -> None:
    root, _base = repo
    landed = _commit(root, BASE + "# unrelated\n", "land something else on the path")
    _commit(root, BASE + "# unrelated\n" + PEER_TAIL, "merge another lineage's hunk")

    out = op._handler({"run_id": RUN, "sha": landed}, root)

    assert not out["ok"], out
    assert REL in json.dumps(out) and "is not at HEAD" in json.dumps(out)
    assert land_run.chain_blobs_off_head(root, RUN) == [REL]


def test_a_removed_block_still_present_where_the_run_removed_it_refuses(repo) -> None:
    root, _base = repo
    _commit(root, BASE.replace("return X", "return X + 1") + PEER_TAIL, "peer edits the same function")

    assert land_run.chain_blobs_off_head(root, RUN) == [REL]
