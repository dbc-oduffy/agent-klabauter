"""A run's parent ask id is the run's own lineage: `inseparable_peer_hunks` never names it a peer; a true peer is still named."""
from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import co_tenant_owner, hunk_provenance
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

RUN = "warp-2026-12-19-x-015d4b-20261219T002343-50739c"
PARENT = "ask-20261219T002233-015d4b"
REL = "pkg/mod.py"


def _git(root, *args):
    git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    )


@pytest.fixture
def world(tmp_path, monkeypatch):
    """HEAD holds a module; the tree edits it; the run's record names PARENT as `chain_parent`."""
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    _git(root, "init", "-q")
    (root / REL).write_bytes(b"A = 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    (root / REL).write_bytes(b"A = 2\n")
    rdir = record_dir(root, RUN)
    rdir.mkdir(parents=True)
    (rdir / "run.json").write_text(json.dumps({"chain_parent": PARENT}), encoding="utf-8")
    monkeypatch.setattr(cov, "_peer_trimmed", lambda *_a, kept_whole=None, **_k: kept_whole.append((1, 1, "merged")) or None)
    return root


def _holders(monkeypatch, *names):
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda _r, _p, *, exclude_run_id: tuple(names))


def test_parent_ask_id_is_read_from_the_run_record(world):
    assert hunk_provenance.parent_ask_ids(world, RUN) == [PARENT]


def test_parent_ask_hunks_are_not_a_peer(world, monkeypatch):
    _holders(monkeypatch, PARENT)
    assert cov.inseparable_peer_hunks(world, RUN, [REL]) == []


def test_true_peer_is_still_named(world, monkeypatch):
    _holders(monkeypatch, "ask-20261219T000000-aaaaaa")
    found = cov.inseparable_peer_hunks(world, RUN, [REL])
    assert [(e["path"], e["run"]) for e in found] == [(REL, "ask-20261219T000000-aaaaaa")]


def test_parent_beside_a_true_peer_names_only_the_peer(world, monkeypatch):
    _holders(monkeypatch, PARENT, "ask-20261219T000000-aaaaaa")
    found = cov.inseparable_peer_hunks(world, RUN, [REL])
    assert [e["run"] for e in found] == ["ask-20261219T000000-aaaaaa"]


def test_own_chain_ids_carries_the_parent(world):
    assert cov._own_chain_ids(world, RUN) == [RUN, PARENT]
