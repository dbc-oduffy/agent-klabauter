"""A checkpoint leaves out lineage-withheld paths and every op-catalog entry that is not the run's."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.contract.emit_op_catalog import render_contracts
from coordinator_core.testing import git_setup
from coordinator_core.contract.landing_render import GENERATED
from coordinator_core.git import checkpoint_hunks as ch
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import read_object
from coordinator_core.ops.dispatch_emit import run_withhold
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261222T100000-aaaaaa"
PRED = "ask-20261222T090000-pppppp"
PEER = "ask-20261222T100001-bbbbbb"
CATALOG = GENERATED[0]
TRACKED = "pkg/tracked.py"
NEW = "pkg/new.py"
OWN_MODULE = "coordinator_core/ops/a_mine.py"
PEER_MODULE = "coordinator_core/ops/b_peer.py"
_KEYS = ("op-catalog.json", "mcp-tools.json", "op-catalog.md")


def _git(repo: Path, *args: str, data: bytes | None = None) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], input=data, capture_output=True, check=True, **no_console_creationflags()
    ).stdout.decode().strip()


def _op(name: str, doc: str) -> dict:
    return {
        "name": name, "description": doc, "summary": doc, "op_class": "mutating", "timeout_s": 30.0,
        "module": "coordinator_core.ops." + name.replace(".", "_"),
        "params_schema": {"type": "object", "properties": {"name": {"type": "string"}}},
    }


def _files(mine: str, peer: str) -> dict:
    rendered = render_contracts([_op("a.mine", mine), _op("b.peer", peer)])
    return {path: rendered[key].encode("utf-8") for path, key in zip(GENERATED, _KEYS)}


def _write(repo: Path, rel: str, data: bytes) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_bytes(data)


def _record(repo: Path, run_id: str, written, doc: dict | None = None) -> None:
    rdir = record_dir(repo, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "run.json").write_text(json.dumps(doc or {}), encoding="utf-8")
    prints = {p: _git(repo, "hash-object", "-w", "--stdin", data=(repo / p).read_bytes()) for p in written}
    (rdir / "write_prints.json").write_text(json.dumps(prints), encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    for rel, data in {
        **_files("old mine", "old peer"), OWN_MODULE: b"A = 1\n", PEER_MODULE: b"B = 1\n", TRACKED: b"x = 1\n",
    }.items():
        _write(tmp_path, rel, data)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    _write(tmp_path, TRACKED, b"x = 2\n")
    _write(tmp_path, NEW, b"y = 1\n")
    return tmp_path


def _blob(repo: Path, sha: str) -> bytes:
    return read_object(resolve_git_common_dir(repo), sha)[1]


def _checkpoint(repo: Path, paths, **kw) -> tuple:
    reasons: dict = {}
    blobs, withheld = ch.checkpoint_own_blobs(repo, RUN, list(paths), "", reasons, **kw)
    return blobs, withheld, reasons


@pytest.mark.parametrize("holder", [RUN, PRED])
def test_an_own_or_inherited_withhold_holds_a_tracked_and_a_new_file(repo: Path, holder: str) -> None:
    _record(repo, PRED, [])
    _record(repo, RUN, [TRACKED, NEW], {"resumed_from": PRED})
    run_withhold.record(
        record_dir(repo, holder), [{"path": p, "reason": "not ours"} for p in (TRACKED, NEW)], "2026-12-22T00:00:00Z"
    )

    blobs, withheld, reasons = _checkpoint(repo, [TRACKED, NEW])

    assert blobs == {}
    assert withheld == [NEW, TRACKED]
    assert reasons == {TRACKED: "not ours", NEW: "not ours"}


def test_a_released_withhold_is_committed(repo: Path) -> None:
    _record(repo, PRED, [])
    _record(repo, RUN, [TRACKED, NEW], {"resumed_from": PRED})
    run_withhold.record(record_dir(repo, PRED), [{"path": NEW, "reason": "not ours"}], "2026-12-22T00:00:00Z")
    run_withhold.release(
        record_dir(repo, RUN), [{"path": NEW, "reason": "ours"}], "2026-12-22T01:00:00Z",
        record_dirs=run_withhold.lineage_dirs(repo, RUN),
    )

    blobs, withheld, _ = _checkpoint(repo, [NEW])

    assert withheld == []
    assert _blob(repo, blobs[NEW]) == b"y = 1\n"


@pytest.mark.parametrize("later", [False, True])
def test_a_catalog_printed_whole_commits_only_the_runs_entry(repo: Path, later: bool) -> None:
    _write(repo, OWN_MODULE, b"A = 2\n")
    _write(repo, PEER_MODULE, b"B = 2\n")
    for rel, data in _files("new mine", "new peer").items():
        _write(repo, rel, data)
    _record(repo, PEER, [PEER_MODULE])
    _record(repo, RUN, [OWN_MODULE, *GENERATED])

    blobs, withheld, _ = _checkpoint(repo, GENERATED, later_own_edits=later)

    assert withheld == []
    assert {p: _blob(repo, s) for p, s in blobs.items()} == _files("new mine", "old peer")


def test_a_catalog_with_no_own_entry_is_withheld_with_a_reason(repo: Path) -> None:
    _write(repo, PEER_MODULE, b"B = 2\n")
    _write(repo, CATALOG, _files("old mine", "new peer")[CATALOG])
    _record(repo, PEER, [PEER_MODULE])
    _record(repo, RUN, [CATALOG])

    blobs, withheld, reasons = _checkpoint(repo, [CATALOG])

    assert (blobs, withheld) == ({}, [CATALOG])
    assert "b.peer" in reasons[CATALOG]


def test_an_unsplittable_catalog_is_withheld_with_its_reason(repo: Path) -> None:
    _write(repo, CATALOG, b"{not json\n")
    _record(repo, RUN, [CATALOG])

    blobs, withheld, reasons = _checkpoint(repo, [CATALOG])

    assert (blobs, withheld) == ({}, [CATALOG])
    assert CATALOG in reasons[CATALOG]


def test_an_ordinary_new_file_is_supplied_whole(repo: Path) -> None:
    _record(repo, RUN, [NEW])

    blobs, withheld, _ = _checkpoint(repo, [NEW])

    assert withheld == []
    assert _blob(repo, blobs[NEW]) == b"y = 1\n"
