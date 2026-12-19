"""review.prep gives a plan's untrack row (acceptance leads with `untracked`) a slice, so a run that
changes no byte still passes the emitted script's slices guard and the review floor."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.ops.dispatch_emit import review_floor
from coordinator_core.ops.tests.test_review_prep import _base, _git, _write, repo  # noqa: F401

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

PLAN = "docs/plans/p.md"
_PLAN_TEXT = """---
plan_id: pln-test-1
---

# p

## Tasks

```yaml plan-tasks
- id: C1
  title: untrack
  writes:
    - {untrack}
  disposition: open
  acceptance: "untracked: git ls-files prints nothing"
- id: C2
  title: edit
  writes:
    - edited.py
  disposition: open
  acceptance: "pytest passes"
```
"""


def _stage(repo: Path, untrack: str) -> None:
    f = repo / untrack
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("blob\n", encoding="utf-8")
    (repo / "edited.py").write_text("v = 0\n", encoding="utf-8")
    (repo / PLAN).write_text(_PLAN_TEXT.format(untrack=untrack), encoding="utf-8")
    _git(repo, "add", "-f", "-A")
    _git(repo, "commit", "-q", "-m", "tracked")


def _prep(repo: Path, paths: list[str]) -> dict:
    return rp.review_prep(
        repo, base=_base(repo), paths=paths, slice_prefix="prep-u", plan_path=PLAN, session_id="sess-own"
    )


def _handler(repo: Path, paths: list[str]) -> dict:
    return rp._handler(
        {"base": _base(repo), "plan_path": PLAN, "paths": paths, "session_id": "sess-own", "worktree": True,
         "slice_prefix": "prep-u"},
        repo,
    )


def _assert_reviewable(reply: dict, code: list[str]) -> None:
    assert reply["error"] is None
    assert reply["slices"], "the emitted slices guard halts a reply with no slice"
    assert "review_skip" not in reply
    assert review_floor.floor_reason(code, 1) is None


def test_an_untrack_only_run_replies_a_slice_naming_the_declared_path(repo) -> None:
    _stage(repo, "blobs/x.bin")
    reply = _handler(repo, ["blobs/x.bin"])
    _assert_reviewable(reply, [])
    untrack = [s for s in reply["slices"] if s["id"] == "untrack"][0]
    assert untrack["files"] == ["blobs/x.bin"]
    assert reply["product_files"] == 1
    assert "blobs/x.bin" in reply["reviewed_sha256"]
    body = Path(untrack["diff_path"]).read_text(encoding="utf-8")
    assert "diff --git a/blobs/x.bin b/blobs/x.bin" in body and "blob" not in body.replace("blobs", "")


def test_an_untrack_row_beside_an_ordinary_edit_reviews_both(repo) -> None:
    _stage(repo, "blobs/x.bin")
    (repo / "edited.py").write_text("v = 1\n" * 3, encoding="utf-8")
    reply = _handler(repo, ["blobs/x.bin", "edited.py"])
    _assert_reviewable(reply, ["edited.py"])
    assert sorted(f for s in reply["slices"] for f in s["files"]) == ["blobs/x.bin", "edited.py"]


def test_a_state_warp_untrack_path_counts_as_a_product_file(repo) -> None:
    _stage(repo, "state/warp/run-x/blob.json")
    reply = _handler(repo, ["state/warp/run-x/blob.json"])
    _assert_reviewable(reply, [])
    assert reply["product_files"] == 1


def test_a_plan_with_no_untrack_row_replies_as_before(repo) -> None:
    _stage(repo, "blobs/x.bin")
    (repo / PLAN).write_text("---\nplan_id: pln-test-1\n---\n\n# p\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "plain plan")
    reply = _handler(repo, ["blobs/x.bin"])
    assert not any(s["id"] == "untrack" for s in reply.get("slices") or [])
    assert reply["product_files"] == 0 or reply["verdict"] != "untrack"
