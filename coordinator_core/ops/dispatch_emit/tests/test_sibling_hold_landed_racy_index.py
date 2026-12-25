"""Landed work stays landed when git's index is as old as the file and so proves nothing."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from coordinator_core.git.scoped_changed import scoped_changed
from coordinator_core.ops.dispatch_emit import sibling_hold
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "ask-20261225T010203-aaaaaa"


def _git(root, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false", "-C", str(root), *args],
        check=True, capture_output=True, text=True,
    )
    return done.stdout.strip()


@pytest.mark.parametrize("left,landed", [("a2\n", True), ("a3\n", False)])
def test_contents_decide_when_the_index_cannot(tmp_path, left, landed):
    _git(tmp_path, "init", "-q")
    path = tmp_path / "a.py"
    path.write_bytes(b"a1\n")
    _git(tmp_path, "add", "a.py")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    path.write_bytes(b"a2\n")
    _git(tmp_path, "commit", "-q", "-am", "product")
    stamped = path.stat().st_mtime_ns
    path.write_bytes(left.encode())
    os.utime(path, ns=(stamped, stamped))
    whole = stamped // 1_000_000_000 * 1_000_000_000  # some gits keep whole seconds in the index
    os.utime(tmp_path / ".git" / "index", ns=(whole, whole))
    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "halted": "x", "run_base_sha": base}), encoding="utf-8")
    (rd / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": ["a.py"]}]}), encoding="utf-8")
    assert scoped_changed(tmp_path, ["a.py"], [], []) is None  # the gap itself
    assert bool(sibling_hold.predecessor_closed(tmp_path, RUN)) is landed
