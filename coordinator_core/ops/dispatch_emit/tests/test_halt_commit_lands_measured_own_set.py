"""A review_blocked halt commit (`halted_record_commit._land`, reached through `dispatch.terminal_commit`) leaves HEAD
holding a run's own test and its own source together or neither, whether the run's edits are staged or not, and never
lands a peer's hunk of a shared file."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import RUN, _git, repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

REVIEW_BLOCKED = {"halted": "review_blocked", "blocker": "failing_test", "failing": ["pkg/tests/test_headless_x.py::test_x"]}
SOURCE = "pkg/headless.py"
TEST = "pkg/tests/test_headless_x.py"
NEW_SOURCE = "pkg/fresh_mod.py"
NEW_TEST = "pkg/tests/test_fresh_mod_x.py"
SHARED = "pkg/shared.py"
SOURCE_HEAD = "OLD = 1\n"
SOURCE_TREE = "OLD = 1\n\n\ndef fresh():\n    return 1\n"
TEST_TREE = "from pkg import headless\n\n\ndef test_x():\n    assert headless.fresh() == 1\n"
NEW_SOURCE_TREE = "VALUE = 3\n"
NEW_TEST_TREE = "from pkg import fresh_mod\n\n\ndef test_y():\n    assert fresh_mod.VALUE == 3\n"
SHARED_HEAD = "".join(f"line{i:02d}\n" for i in range(1, 21))
SHARED_OWN = SHARED_HEAD.replace("line02\n", "OWN\n")
SHARED_BOTH = SHARED_OWN.replace("line18\n", "PEER\n")


def _write(root, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _blob(root, text: str, rel: str) -> str:
    _write(root, rel, text)
    return _git(["hash-object", "-w", rel], root).strip()


def _seed_head(root, files: dict) -> None:
    for rel, text in files.items():
        _write(root, rel, text)
    _git(["add", *files], root)
    _git(["commit", "-q", "-m", "pkg"], root)


def _halted_run(root, *, edited: dict, baseline: dict, stage: bool = False) -> None:
    """HEAD holds the old files; the worktree holds the run's edits, staged only when `stage`; the manifest declares them."""
    record = f"{RECORD_DIR_ROOT}/{RUN}"
    _write(root, f"{record}/halted.json", json.dumps({"status": "halted", **REVIEW_BLOCKED}))
    _write(root, f"{record}/manifest.json", json.dumps({
        "rows": [], "write_baseline": baseline, "review_declared_paths": sorted(edited),
    }))
    for rel, text in edited.items():
        _write(root, rel, text)
    if stage:
        _git(["add", *edited], root)


def _land(root) -> dict:
    return terminal_commit._handler({"run_id": RUN, HALTED_RECORD_PARAM: REVIEW_BLOCKED}, repo_root=root / ".git")


def _at_head(root, rel: str):
    listed = _git(["ls-tree", "-r", "--name-only", "HEAD", "--", rel], root).strip()
    return _git(["show", f"HEAD:{rel}"], root) if listed else None


@pytest.mark.parametrize("stage", [False, True], ids=["unstaged", "staged"])
def test_an_own_source_edit_and_its_test_land_together_or_neither(repo, stage):
    _seed_head(repo, {SOURCE: SOURCE_HEAD})
    baseline = {SOURCE: _blob(repo, SOURCE_HEAD, SOURCE)}
    _halted_run(repo, edited={SOURCE: SOURCE_TREE, TEST: TEST_TREE}, baseline=baseline, stage=stage)

    out = _land(repo)

    assert out.get("committed") is True, out
    source_landed = _at_head(repo, SOURCE) == SOURCE_TREE
    test_landed = _at_head(repo, TEST) == TEST_TREE
    assert source_landed == test_landed, f"HEAD holds one of the pair: source={source_landed} test={test_landed}"
    assert (repo / SOURCE).read_text(encoding="utf-8") == SOURCE_TREE
    assert (repo / TEST).read_text(encoding="utf-8") == TEST_TREE


@pytest.mark.parametrize("stage", [False, True], ids=["unstaged", "staged"])
def test_a_new_own_module_and_its_test_land_together_or_neither(repo, stage):
    _halted_run(repo, edited={NEW_SOURCE: NEW_SOURCE_TREE, NEW_TEST: NEW_TEST_TREE}, baseline={}, stage=stage)

    out = _land(repo)

    assert out.get("committed") is True, out
    assert (_at_head(repo, NEW_SOURCE) is not None) == (_at_head(repo, NEW_TEST) is not None)
    assert (repo / NEW_SOURCE).read_text(encoding="utf-8") == NEW_SOURCE_TREE
    assert (repo / NEW_TEST).read_text(encoding="utf-8") == NEW_TEST_TREE


@pytest.mark.parametrize("stage", [False, True], ids=["unstaged", "staged"])
def test_a_shared_file_never_lands_with_a_peer_s_hunk(repo, stage):
    from coordinator_core.ops.dispatch_emit import run_write_prints

    _seed_head(repo, {SHARED: SHARED_HEAD})
    baseline = {SHARED: _blob(repo, SHARED_HEAD, SHARED)}
    _halted_run(repo, edited={SHARED: SHARED_OWN}, baseline=baseline)
    run_write_prints.record(repo, RUN, [SHARED])
    _write(repo, SHARED, SHARED_BOTH)
    if stage:
        _git(["add", SHARED], repo)

    _land(repo)

    assert _at_head(repo, SHARED) in (SHARED_HEAD, SHARED_OWN), "a peer's hunk landed with the run's"
    assert (repo / SHARED).read_text(encoding="utf-8") == SHARED_BOTH


# ---- `dispatch.land_run` halted mode (`land_run_halt.land`) lands the measured own set ------------------------------

from coordinator_core.ops.dispatch_emit import land_run_halt, review_edits  # noqa: E402
from coordinator_core.ops.dispatch_emit.tests.test_land_run_halt_record import (  # noqa: E402
    RUN as HALT_RUN,
    _call as halt_call,
    _chunks as halt_chunks,
    _git as hgit,
    _record as halt_record,
    _write as hwrite,
    repo as halt_repo,
)

BLOCKED = {"halted": "review_blocked", "blocker": "failing_test", "failing": ["pkg/tests/test_ask_x.py::test_x"]}
CALLEE = "pkg/emit.py"
CALLER = "pkg/op.py"
CALLEE_HEAD = "def emit_script(a):\n    return a\n"
CALLEE_TREE = "def emit_script(a, prelaunch_out=None):\n    return a\n"
CALLER_HEAD = "from pkg.emit import emit_script\n\n\ndef run():\n    return emit_script(1)\n"
CALLER_TREE = "from pkg.emit import emit_script\n\n\ndef run():\n    return emit_script(1, prelaunch_out=2)\n"
SRC = "pkg/ask_compose.py"
TST = "pkg/tests/test_ask_compose_x.py"
SRC_HEAD = "OLD = 1\n"
SRC_TREE = "OLD = 1\nNEW = 2\n"
TST_TREE = "from pkg import ask_compose\n\n\ndef test_new():\n    assert ask_compose.NEW == 2\n"


def _seed(root, files: dict) -> None:
    for rel, text in files.items():
        hwrite(root, rel, text)
    hgit(root, "add", *files)
    hgit(root, "commit", "-q", "-m", "seed pkg")


def _declare(root, chunks: dict, *, measured=()) -> None:
    halt_record(root)
    halt_chunks(root, chunks)
    if measured:
        hwrite(root, f"{RECORD_DIR_ROOT}/{HALT_RUN}/measured-rev.json", json.dumps({"paths": list(measured), "removed": []}))


def _head(root, rel: str):
    listed = hgit(root, "ls-tree", "-r", "--name-only", "HEAD", "--", rel).strip()
    return hgit(root, "show", f"HEAD:{rel}") if listed else None


def _no_peers(monkeypatch, named=None) -> None:
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: dict(named or {}))


@pytest.mark.parametrize("stage", [False, True], ids=["unstaged", "staged"])
def test_a_review_blocked_halt_lands_the_declared_source_edit_with_its_test(halt_repo, monkeypatch, stage):
    _no_peers(monkeypatch)
    _seed(halt_repo, {SRC: SRC_HEAD})
    _declare(halt_repo, {"C1": [SRC, TST]})
    hwrite(halt_repo, SRC, SRC_TREE)
    hwrite(halt_repo, TST, TST_TREE)
    if stage:
        hgit(halt_repo, "add", SRC, TST)

    out = halt_call(halt_repo, BLOCKED)

    assert out["committed"] is True, out
    assert _head(halt_repo, SRC) == SRC_TREE and _head(halt_repo, TST) == TST_TREE
    assert (halt_repo / SRC).read_text(encoding="utf-8") == SRC_TREE


def test_a_review_blocked_halt_lands_an_own_path_only_the_measured_record_names(halt_repo, monkeypatch):
    _no_peers(monkeypatch)
    _seed(halt_repo, {SRC: SRC_HEAD})
    _declare(halt_repo, {"C1": [TST]}, measured=[SRC])
    hwrite(halt_repo, SRC, SRC_TREE)
    hwrite(halt_repo, TST, TST_TREE)

    out = halt_call(halt_repo, BLOCKED)

    assert out["committed"] is True, out
    assert _head(halt_repo, SRC) == SRC_TREE and _head(halt_repo, TST) == TST_TREE


def test_a_withheld_own_source_takes_its_test_with_it(halt_repo, monkeypatch):
    from coordinator_core.ops.ceremony import commit_v2

    _no_peers(monkeypatch)
    _seed(halt_repo, {SRC: SRC_HEAD})
    _declare(halt_repo, {"C1": [SRC, TST]})
    hwrite(halt_repo, SRC, SRC_TREE)
    hwrite(halt_repo, TST, TST_TREE)

    def peer_holds_source(root, paths, holds=None, own_sid=None, abandoned_holds=None, held_out=None):
        holds.extend((p, "peer-sid") for p in paths if p == SRC)
        return []

    monkeypatch.setattr(commit_v2, "_peer_claim_warnings", peer_holds_source)

    out = halt_call(halt_repo, BLOCKED)

    assert out["withheld"][SRC] == land_run_halt.PEER_HELD
    assert TST in out["withheld"] and out["withheld"][TST] != land_run_halt.PEER_HELD
    assert _head(halt_repo, SRC) == SRC_HEAD and _head(halt_repo, TST) is None


def test_a_call_site_never_lands_without_its_withheld_own_callee(halt_repo, monkeypatch):
    from coordinator_core.ops.ceremony import commit_v2

    _no_peers(monkeypatch)
    _seed(halt_repo, {CALLEE: CALLEE_HEAD, CALLER: CALLER_HEAD})
    _declare(halt_repo, {"C1": [CALLEE, CALLER]})
    hwrite(halt_repo, CALLEE, CALLEE_TREE)
    hwrite(halt_repo, CALLER, CALLER_TREE)

    def peer_holds_callee(root, paths, holds=None, own_sid=None, abandoned_holds=None, held_out=None):
        holds.extend((p, "peer-sid") for p in paths if p == CALLEE)
        return []

    monkeypatch.setattr(commit_v2, "_peer_claim_warnings", peer_holds_callee)

    out = halt_call(halt_repo, BLOCKED)

    assert out["withheld"][CALLER].startswith("consumer of a withheld producer")
    assert _head(halt_repo, CALLER) == CALLER_HEAD and _head(halt_repo, CALLEE) == CALLEE_HEAD


def test_a_call_site_and_its_callee_land_together_when_neither_is_held(halt_repo, monkeypatch):
    _no_peers(monkeypatch)
    _seed(halt_repo, {CALLEE: CALLEE_HEAD, CALLER: CALLER_HEAD})
    _declare(halt_repo, {"C1": [CALLEE, CALLER]})
    hwrite(halt_repo, CALLEE, CALLEE_TREE)
    hwrite(halt_repo, CALLER, CALLER_TREE)

    out = halt_call(halt_repo, BLOCKED)

    assert out["committed"] is True, out
    assert _head(halt_repo, CALLER) == CALLER_TREE and _head(halt_repo, CALLEE) == CALLEE_TREE


def test_a_shared_file_lands_only_the_run_s_own_hunk(halt_repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_write_prints

    _no_peers(monkeypatch, {SHARED: "peer-run"})
    _seed(halt_repo, {SHARED: SHARED_HEAD})
    _declare(halt_repo, {"C1": [SHARED]})
    hwrite(halt_repo, SHARED, SHARED_OWN)
    run_write_prints.record(halt_repo, HALT_RUN, [SHARED])
    hwrite(halt_repo, SHARED, SHARED_BOTH)

    out = halt_call(halt_repo, BLOCKED)

    assert out["committed"] is True, out
    assert _head(halt_repo, SHARED) == SHARED_OWN, "a peer's hunk landed, or the run's own did not"
    assert (halt_repo / SHARED).read_text(encoding="utf-8") == SHARED_BOTH
    assert SHARED in out["foreign_hunks"]


def test_a_shared_file_with_no_recorded_own_hunk_is_withheld_whole(halt_repo, monkeypatch):
    _no_peers(monkeypatch, {SHARED: "peer-run"})
    _seed(halt_repo, {SHARED: SHARED_HEAD})
    _declare(halt_repo, {"C1": [SHARED]})
    hwrite(halt_repo, SHARED, SHARED_BOTH)

    halt_call(halt_repo, BLOCKED)

    assert _head(halt_repo, SHARED) == SHARED_HEAD


def test_a_halt_that_is_not_a_failing_test_review_block_still_lands_the_record_only(halt_repo, monkeypatch):
    _no_peers(monkeypatch)
    _seed(halt_repo, {SRC: SRC_HEAD})
    _declare(halt_repo, {"C1": [SRC, TST]})
    hwrite(halt_repo, SRC, SRC_TREE)
    hwrite(halt_repo, TST, TST_TREE)

    out = halt_call(halt_repo, {"halted": "review_blocked", "reason": "findings unapplied"})

    assert _head(halt_repo, SRC) == SRC_HEAD and _head(halt_repo, TST) is None
    assert out["withheld"][SRC] != land_run_halt.PEER_HELD
