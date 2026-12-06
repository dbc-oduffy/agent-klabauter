"""landing_closure: the closed set of halted own-deltas over transitive uncommitted imports."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import landing_closure as lc

A, B, C, D = "ask-A", "ask-B", "ask-C", "ask-D"


class World:
    """Records seam: per-run own deltas (path -> source), uncommitted paths, HEAD sources, owners, live runs."""

    def __init__(self) -> None:
        self.deltas: dict = {}
        self.head: dict = {}
        self.owners: dict = {}
        self.live: set = set()
        self.uncommitted: set | None = set()
        self.blobs: dict = {}

    def run(self, run_id: str, files: dict) -> None:
        self.deltas[run_id] = {}
        for path, text in files.items():
            sha = f"sha-{run_id}-{path}"
            self.blobs[sha] = text.encode()
            self.deltas[run_id][path] = sha
            self.uncommitted.add(path)
            self.owners.setdefault(path, []).append(run_id)


@pytest.fixture
def world(monkeypatch) -> World:
    w = World()
    monkeypatch.setattr(lc, "_own_deltas", lambda root, rid: dict(w.deltas.get(rid, {})))
    monkeypatch.setattr(lc, "_blob_bytes", lambda root, sha: w.blobs.get(sha))
    monkeypatch.setattr(lc, "_head_sources", lambda root, rels: {r: w.head.get(r) for r in rels})
    monkeypatch.setattr(lc, "_uncommitted", lambda root: None if w.uncommitted is None else set(w.uncommitted))

    def owner_state(root, path, seed):
        named = [r for r in w.owners.get(path, []) if r != seed]
        return [r for r in named if r not in w.live], [r for r in named if r in w.live]

    monkeypatch.setattr(lc, "_owner_state", owner_state)
    return w


ROOT = Path("/unused")


def test_chain_a_b_c_yields_runs_with_own_delta_paths_only(world):
    world.run(A, {"pkg/a.py": "from pkg.b import fb\n"})
    world.run(B, {"pkg/b.py": "from pkg.c import fc\ndef fb(): pass\n"})
    world.run(C, {"pkg/c.py": "def fc(): pass\n"})
    world.run(D, {"pkg/d.py": "def fd(): pass\n"})
    out = lc.closure(ROOT, A)
    assert out["runs"] == [A, B, C]
    assert out["paths"] == ["pkg/a.py", "pkg/b.py", "pkg/c.py"]
    assert out["edges"] == [[A, "pkg/b.py", B], [B, "pkg/c.py", C]]
    assert out["unresolved"] == []
    assert D not in out["runs"] and "pkg/d.py" not in out["paths"]


def test_import_satisfied_at_head_needs_no_owner(world):
    world.run(A, {"pkg/a.py": "from pkg.b import fb\n"})
    world.run(B, {"pkg/b.py": "def fb(): pass\n"})
    world.head["pkg/b.py"] = b"def fb(): pass\n"
    assert lc.closure(ROOT, A)["runs"] == [A]


def test_missing_import_owned_by_no_halted_run_is_unresolved(world):
    world.run(A, {"pkg/a.py": "from pkg.ghost import g\n"})
    world.uncommitted.add("pkg/ghost.py")
    out = lc.closure(ROOT, A)
    assert out["runs"] == [A]
    assert out["unresolved"] == [["pkg/a.py", "pkg.ghost", lc.NO_OWNER]]


def test_symbol_absent_at_head_is_listed_by_symbol(world):
    world.run(A, {"pkg/a.py": "from pkg.b import fb, fz\n"})
    world.uncommitted.add("pkg/b.py")
    world.head["pkg/b.py"] = b"def fb(): pass\n"
    out = lc.closure(ROOT, A)
    assert out["unresolved"] == [["pkg/a.py", "pkg.b", "fz"]]


def test_live_owner_goes_to_unresolved_not_the_closure(world):
    world.run(A, {"pkg/a.py": "from pkg.b import fb\n"})
    world.run(B, {"pkg/b.py": "def fb(): pass\n"})
    world.live.add(B)
    out = lc.closure(ROOT, A)
    assert out["runs"] == [A]
    assert out["unresolved"] == [["pkg/a.py", "pkg.b", lc.LIVE_OWNER]]


def test_path_with_two_owners_goes_to_unresolved(world):
    world.run(A, {"pkg/a.py": "from pkg.b import fb\n"})
    world.run(B, {"pkg/b.py": "def fb(): pass\n"})
    world.run(C, {"pkg/b.py": "def fb(): pass\n"})
    out = lc.closure(ROOT, A)
    assert out["runs"] == [A]
    assert out["unresolved"] == [["pkg/a.py", "pkg.b", lc.MANY_OWNERS]]


def test_seed_without_own_delta_is_unresolved_never_empty_success(world):
    out = lc.closure(ROOT, A)
    assert out["runs"] == [A] and out["paths"] == []
    assert out["unresolved"] == [[A, "", lc.NO_DELTA]]


def test_owner_with_empty_own_delta_is_unresolved_not_added(world):
    world.run(A, {"pkg/a.py": "from pkg.b import fb\n"})
    world.uncommitted.add("pkg/b.py")
    world.owners["pkg/b.py"] = [B]
    out = lc.closure(ROOT, A)
    assert out["runs"] == [A]
    assert out["unresolved"] == [["pkg/a.py", "pkg.b", lc.NO_DELTA]]


def test_cycle_enters_each_run_once(world):
    world.run(A, {"pkg/a.py": "from pkg.b import fb\ndef fa(): pass\n"})
    world.run(B, {"pkg/b.py": "from pkg.a import fa\ndef fb(): pass\n"})
    out = lc.closure(ROOT, A)
    assert out["runs"] == [A, B]


def test_unreadable_worktree_status_is_unresolved(world):
    world.run(A, {"pkg/a.py": "x = 1\n"})
    world.uncommitted = None
    out = lc.closure(ROOT, A)
    assert out["unresolved"] == [[A, "", lc.STATUS_UNREADABLE]]


def test_grow_adds_halted_owner_of_failing_path_and_its_imports(world):
    world.run(A, {"pkg/a.py": "x = 1\n"})
    world.run(B, {"pkg/b.py": "from pkg.c import fc\ndef fb(): pass\n"})
    world.run(C, {"pkg/c.py": "def fc(): pass\n"})
    base = lc.closure(ROOT, A)
    assert base["runs"] == [A]
    grown = lc.grow(ROOT, base, ["pkg/b.py"])
    assert grown["runs"] == [A, B, C]
    assert grown["paths"] == ["pkg/a.py", "pkg/b.py", "pkg/c.py"]
    assert base["runs"] == [A]


def test_grow_failing_path_with_no_halted_owner_is_unresolved(world):
    world.run(A, {"pkg/a.py": "x = 1\n"})
    base = lc.closure(ROOT, A)
    grown = lc.grow(ROOT, base, ["pkg/none.py"])
    assert grown["runs"] == [A]
    assert grown["unresolved"] == [["", "pkg/none.py", lc.NO_OWNER]]


def test_owner_state_splits_halted_and_live(monkeypatch):
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, run_token

    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: (B, C))
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: rid == C)
    assert lc._owner_state(ROOT, "pkg/b.py", A) == ([B], [C])
