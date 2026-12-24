"""review.prep worktree mode derives the run's own delta for declared paths a halt's eviction left at base."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.testing import git_setup
from coordinator_core.git.git_objects import write_object
from coordinator_core.ops import review_prep as rp
from coordinator_core.ops.dispatch_emit import halt_tree_evict, land_run, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

RUN = "ask-20261210T000000-abcdef"
FILES = ["pkg/one.ts", "pkg/two.ts"]


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


def _body(tag: str = "") -> bytes:
    return "".join(f"line{i}\n" if not (tag and i == 5) else f"{tag}\n" for i in range(1, 11)).encode()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    (tmp_path / ".git" / "info" / "exclude").write_text("state/warp/\n.coordinator-local/\n", encoding="utf-8")
    for rel in FILES:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(_body())
    plan = tmp_path / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("---\nplan_id: pln-test-1\n---\n\n# p\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    base = _git(tmp_path, "rev-parse", "HEAD")
    rdir = record_dir(tmp_path, RUN)
    rdir.mkdir(parents=True)
    (rdir / "halted.json").write_text(json.dumps({"status": "halted", "run_base_sha": base}), encoding="utf-8")
    (rdir / "manifest.json").write_text(
        json.dumps({"review_declared_paths": FILES, "write_baseline": {}}), encoding="utf-8"
    )
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda root, rid, plan, paths: {})
    return tmp_path


def _prep(repo: Path) -> dict:
    return rp._handler(
        {
            "base": _git(repo, "rev-parse", "HEAD"), "slice_prefix": "prep-evict", "plan_path": "docs/plans/p.md",
            "worktree": True, "session_id": "sess-own", "run_id": RUN,
        },
        repo,
    )


def _evict(repo: Path) -> None:
    """The run wrote both files (journaled), a halt parked them with their own-delta blobs, the tree went back to base."""
    rdir = record_dir(repo, RUN)
    deltas = {}
    for rel in FILES:
        own = _body("OWN " + rel)
        own_edit_journal.append(rdir, rel, own_edit_journal.KIND_EDIT, "line5", "OWN " + rel)
        (repo / rel).write_bytes(own)
        deltas[rel] = {"blob": write_object(resolve_git_common_dir(repo), b"blob", own)}
    halt_tree_evict.evict(repo, rdir, FILES)
    (rdir / WITHHELD_OWN_DELTA_FILE).write_text(json.dumps({"paths": deltas}), encoding="utf-8")
    for rel in FILES:
        (repo / rel).write_bytes(_body())


def test_two_evicted_parked_own_files_get_one_whole_diff_slice_covering_both(repo):
    _evict(repo)
    reply = _prep(repo)
    assert reply["error"] is None
    assert reply["review_skip"] is None
    assert reply["product_files"] == 2
    assert [(s["id"], sorted(s["files"])) for s in reply["slices"]] == [("whole-diff", sorted(FILES))]
    diff = Path(reply["slices"][0]["diff_path"]).read_text(encoding="utf-8")
    for rel in FILES:
        assert f"+OWN {rel}" in diff and "-line5" in diff
    assert _git(repo, "status", "--porcelain", "--", *FILES) == ""


def test_a_run_with_no_own_writes_gets_an_empty_diff_verdict_not_an_incomplete_reply(repo):
    reply = _prep(repo)
    assert reply["error"] is None
    assert reply["slices"] == []
    assert reply["verdict"] == rp.EMPTY_DIFF_VERDICT == "empty-diff"
    assert reply["review_skip"] == {"kind": "empty-diff", "paths": FILES}


def test_an_evicted_path_whose_recorded_blob_is_unreadable_is_never_empty_diff(repo):
    _evict(repo)
    (record_dir(repo, RUN) / WITHHELD_OWN_DELTA_FILE).write_text(json.dumps({"paths": {}}), encoding="utf-8")
    reply = _prep(repo)
    assert reply["error"] is None
    assert reply["review_skip"] is None
    assert reply["verdict"] != rp.EMPTY_DIFF_VERDICT


def test_a_derive_that_raises_is_never_empty_diff(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import own_delta_live

    def boom(*a, **k):
        raise RuntimeError("derive down")

    monkeypatch.setattr(own_delta_live, "derive_own_delta", boom)
    reply = _prep(repo)
    assert reply["review_skip"] is None
    assert reply["verdict"] != rp.EMPTY_DIFF_VERDICT


def test_a_path_with_a_real_worktree_delta_is_still_sliced_from_the_tree(repo):
    (repo / FILES[0]).write_bytes(_body("TREE EDIT"))
    reply = _prep(repo)
    assert reply["error"] is None
    assert reply["review_skip"] is None
    assert [f for s in reply["slices"] for f in s["files"]] == [FILES[0]]
