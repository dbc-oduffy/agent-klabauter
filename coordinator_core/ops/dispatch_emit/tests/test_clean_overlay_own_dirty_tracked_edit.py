"""The reverify mirror carries the run's own dirty edit to a tracked module (run 821606: a test used a constant defined only in that edit)."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _isolated_system_temp, _repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runDirtyTracked"
TRACKED = "t/roots_mod.py"
PEER_TRACKED = "t/peer_mod.py"
TEST = "t/test_uses_new_constant.py"
_TEST_SRC = "from roots_mod import PYTEST_TEMPROOT_ENV\n\n\ndef test_constant():\n    assert PYTEST_TEMPROOT_ENV == 'X'\n"


def _world(tmp_path, *, declared):
    root, _ = _repo(tmp_path)
    _write(root, TRACKED, "BASE = 1\n")
    _write(root, PEER_TRACKED, "PEER = 1\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "tracked")
    head = _git(root, "rev-parse", "HEAD").strip()
    _write(root, TRACKED, "BASE = 1\nPYTEST_TEMPROOT_ENV = 'X'\n")
    _write(root, PEER_TRACKED, "PEER = 2\n")
    _write(root, TEST, _TEST_SRC)
    manifest = cov.measured_rev_record_path(root, RUN).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": list(declared)}), encoding="utf-8")
    return root, head


def test_the_run_s_own_dirty_edit_to_a_tracked_module_is_named_with_its_worktree_bytes(tmp_path):
    root, head = _world(tmp_path, declared=[TRACKED, TEST])

    paths, overrides = cov.own_dirty_tracked_writes(root, RUN, head)

    assert paths == [TRACKED] and overrides == {}


def test_a_dirty_tracked_path_outside_the_write_set_is_never_named(tmp_path):
    root, head = _world(tmp_path, declared=[TRACKED, TEST])

    paths, _ = cov.own_dirty_tracked_writes(root, RUN, head)

    assert PEER_TRACKED not in paths


def test_a_candidate_that_already_carries_the_edit_names_nothing(tmp_path):
    root, _ = _world(tmp_path, declared=[TRACKED, TEST])
    _git(root, "add", "--", TRACKED)
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "carry the edit")
    carrying = _git(root, "rev-parse", "HEAD").strip()

    assert cov.own_dirty_tracked_writes(root, RUN, carrying) == ([], {})


def test_a_peer_named_path_the_run_cannot_split_keeps_its_worktree_bytes(tmp_path, monkeypatch):
    root, head = _world(tmp_path, declared=[TRACKED, TEST])
    monkeypatch.setattr(cov, "own_hunk_overrides", lambda *_a, **_k: {})
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.review_edits.live_sibling_declared", lambda *_a, **_k: {TRACKED: "peer-run"},
    )

    assert cov.own_dirty_tracked_writes(root, RUN, head) == ([TRACKED], {})


def test_a_peer_named_path_carries_only_the_run_s_own_hunks(tmp_path, monkeypatch):
    root, head = _world(tmp_path, declared=[TRACKED, TEST])
    own = b"BASE = 1\nPYTEST_TEMPROOT_ENV = 'X'\n"
    monkeypatch.setattr(cov, "own_hunk_overrides", lambda *_a, **_k: {TRACKED: own})
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.review_edits.live_sibling_declared", lambda *_a, **_k: {TRACKED: "peer-run"},
    )

    assert cov.own_dirty_tracked_writes(root, RUN, head) == ([TRACKED], {TRACKED: own})


def test_the_mirror_resolves_a_constant_defined_only_in_the_run_s_dirty_tracked_edit(tmp_path):
    root, head = _world(tmp_path, declared=[TRACKED, TEST])

    out = cov.verify(root, RUN, head, [TEST], touched=[TEST])

    assert out.verdict == "green", out
    assert "1 passed" in out.detail


from coordinator_core.ops.dispatch_emit.tests.test_run_dir_committed_at_terminal import (  # noqa: E402,F401
    RUN as HALT_RUN, RUN_DIR as HALT_RUN_DIR, TRACKED_RECORD, _git as _halt_git, _halt, _write as _halt_write, repo,
)
from coordinator_core.ops.dispatch_emit.halted_record_commit import HALT_PRODUCT_CODE  # noqa: E402
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha  # noqa: E402


def _head_text(root, rel):
    return _halt_git(root, "show", f"HEAD:{rel}")


def test_a_halted_terminal_keeps_the_run_s_own_edit_to_a_tracked_product_write_in_the_tree(repo):
    _halt_write(repo, TRACKED_RECORD, "edited by the run\n")
    _halt_write(repo, f"{HALT_RUN_DIR}/write_prints.json", json.dumps({TRACKED_RECORD: blob_sha(b"edited by the run\n")}))

    out = _halt(repo)

    assert out["withheld"][TRACKED_RECORD].startswith(HALT_PRODUCT_CODE), out["withheld"]
    assert _head_text(repo, TRACKED_RECORD) == "seed\n"
    assert (repo / TRACKED_RECORD).read_text(encoding="utf-8") == "edited by the run\n"


def test_a_halted_terminal_leaves_a_tracked_record_edit_it_holds_no_write_print_for(repo):
    _halt_write(repo, TRACKED_RECORD, "a peer's edit\n")

    out = _halt(repo)

    assert _head_text(repo, TRACKED_RECORD) == "seed\n"
    assert _halt_git(repo, "diff", "--name-only", "--", TRACKED_RECORD).split() == [TRACKED_RECORD]
    assert TRACKED_RECORD in (out.get("record_withheld") or {}), {k: out.get(k) for k in ("committed", "refused", "error", "record_withheld")}
