"""A superseded or abandoned run holds no line; a line only it recorded is never the current run's."""

from __future__ import annotations

import hashlib
import json
import time
import zlib
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "warp-2026-12-23-current-000000-20261223T060000-aaaaaa"
PEER = f"warp-peer-000000-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-bbbbbb"
PATH = "catalog.json"
REPEATED = [b'      "additionalProperties": false,\n', b'      "description": "repeated wording",\n']
HEAD = b"one\ntwo\nthree\nfour\n"
OWN = b"one\nOWN_ADDED_LINE = 1\ntwo\nthree\nfour\n"
THEIRS = b"one\ntwo\nthree\nTHEIR_ADDED_LINE = 2\nfour\n"
BOTH = b"one\nOWN_ADDED_LINE = 1\ntwo\nthree\nTHEIR_ADDED_LINE = 2\nfour\n"

DEAD = [
    {"status": "superseded"},
    {"status": "halted", "halted": "abandoned"},
]


def _blob(root: Path, data: bytes) -> str:
    raw = b"blob %d\0" % len(data) + data
    sha = hashlib.sha1(raw).hexdigest()
    target = root / ".git" / "objects" / sha[:2] / sha[2:]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(zlib.compress(raw))
    return sha


def _run(root: Path, run_id: str, data: bytes, marker: dict | None = None) -> Path:
    rdir = record_dir(root, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "write_prints.json").write_text(json.dumps({PATH: _blob(root, data)}), encoding="utf-8")
    if marker is not None:
        (rdir / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    return rdir


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / ".git" / "objects").mkdir(parents=True)
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("marker", DEAD)
def test_a_dead_runs_line_is_left_out_and_owned_by_no_one(root: Path, marker: dict) -> None:
    _run(root, RUN, OWN)
    _run(root, PEER, THEIRS, marker)

    res = ohc.candidate(root, RUN, PATH, HEAD, BOTH, declared=True)

    assert res["bytes"] == OWN
    assert [e["owner"] for e in res["excluded"]] == [ohc.UNKNOWN_OWNER]


def test_a_halted_runs_line_still_names_it(root: Path) -> None:
    _run(root, RUN, OWN)
    _run(root, PEER, THEIRS, {"status": "halted", "halted": "review_blocked"})

    res = ohc.candidate(root, RUN, PATH, HEAD, BOTH, declared=True)

    assert res["bytes"] == OWN
    assert [e["owner"] for e in res["excluded"]] == [PEER]


def _whole(root: Path, tree: bytes) -> dict:
    peers = {PEER: record_dir(root, PEER)}
    own = set(ohc._recorded(record_dir(root, RUN), PATH))
    return ohc._whole_file_own(root, root / ".git", RUN, PATH, HEAD, tree, own, peers, None)


def test_repeated_catalog_lines_in_a_superseded_record_block_nothing(root: Path) -> None:
    tree = HEAD + b"".join(REPEATED) * 3
    _run(root, RUN, HEAD)
    _run(root, PEER, HEAD + b"".join(REPEATED) + b"x\n", {"status": "superseded"})

    assert _whole(root, tree) == {"bytes": tree, "excluded": []}


def test_repeated_catalog_lines_name_no_live_owner(root: Path) -> None:
    tree = HEAD + b"".join(line + b"      {},\n" for line in REPEATED * 3)
    _run(root, RUN, HEAD)
    _run(root, PEER, HEAD + b"".join(REPEATED) + b"x\n")

    assert _whole(root, tree) == {"bytes": tree, "excluded": []}


def test_a_superseded_runs_own_line_is_unproven_in_a_whole_file(root: Path) -> None:
    _run(root, RUN, HEAD)
    _run(root, PEER, THEIRS, {"status": "superseded"})

    res = _whole(root, BOTH)

    assert res["refused"] == ohc.NO_EVIDENCE
    assert res["owner"] == ohc.UNKNOWN_OWNER
    assert res["unproven"] == 1
