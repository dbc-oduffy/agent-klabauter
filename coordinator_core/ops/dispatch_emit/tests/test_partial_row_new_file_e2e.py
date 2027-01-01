"""A PARTIAL row's declared file, new or modified, flows review.prep (with run_id), the composed prep guard
and dispatch.terminal_commit to a commit while the row stays open; a file that predates the stage halts partial-delivery."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import terminal_commit, write_baseline
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    RUN_DIR_ROOT,
    ManifestRow,
    StageManifest,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_halt_refire_non_refire_refusals import _no_change_halt
from coordinator_core.ops.review_mint.tests.test_execute_review import _run_prep_block_with_replies
from coordinator_core.ops.tests.conftest import stub_own_write_claims
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "run-c5"
PLAN = "docs/plans/p.md"
SESSION = "sess-own"
NEIGHBOUR = "neighbour.txt"
_PARTIAL = "PARTIAL: wrote the file\nNot done: `rebuild` AC, EM must run it\n"
_PY_BODY = "value = 1\n" * 40
_MD_BODY = "# notes\n\nbody\n" * 10

#: (declared path, seeded at HEAD, written body)
CASES = {
    "new-md": ("notes.md", False, _MD_BODY),
    "modified-md": ("docs/guide.md", True, _MD_BODY),
    "new-py": ("pkg/mod.py", False, _PY_BODY),
}


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _write(root, ".gitignore", "scratch/\n.coordinator-local/\n")
    _write(root, "README.md", "seed\n")
    _write(root, "docs/guide.md", "guide\n")
    _write(root, PLAN, "---\nplan_id: pln-test-1\n---\n\n# p\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


def _stage(root: Path, rel: str) -> None:
    """Stage run RUN with row C1 declaring `rel`, its PARTIAL report and the pre-stage write baseline."""
    run_dir = f"{RUN_DIR_ROOT}/{RUN}"
    row = ManifestRow(id="C1", agent_type="x", model="m", brief_path="b.md", writes=(rel,), wave=0)
    manifest = StageManifest(
        run_dir=run_dir, rows=(row,), review_declared_paths=(rel,), marker_path=f"{run_dir}/commit-request.txt",
        write_baseline=write_baseline.capture(root, (rel,)),
    )
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="row", paths=(rel,), report="report-C1.md"),))
    _write(root, "report-C1.md", _PARTIAL)
    _write(root, f"{run_dir}/commit-request.txt", render_marker(request) + "\n")
    _write(root, f"{run_dir}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, "run.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{run_dir}/manifest.json\n")


def _prep(root: Path) -> dict:
    """review.prep with the run's own session holding the write claim for the call only, so the commit sees no peer."""
    with pytest.MonkeyPatch.context() as claims:
        stub_own_write_claims(claims, SESSION)
        return rp._handler(
            {
                "base": _git(root, "rev-parse", "HEAD").strip(), "worktree": True, "run_id": RUN,
                "slice_prefix": "prep-c5", "plan_path": PLAN, "session_id": SESSION,
            },
            root,
        )


def _slice_files(reply: dict) -> list:
    return [f for s in reply.get("slices") or [] for f in s.get("files") or []]


def _commit(root: Path, review: dict) -> dict:
    return terminal_commit._handler(
        {"script_path": "run.mjs", "incomplete_chunks": ["C1"], "inline_review": review}, repo_root=root / ".git"
    )


def _review(reply: dict, delivery: str) -> dict:
    return {
        **reviewed(),
        "prep": {
            "run_base_sha": reply["run_base_sha"], "product_files": reply["product_files"],
            "foreign_claims": [], "slice_files": _slice_files(reply),
        },
        "delivery": {"verdict": delivery, "product_files": reply["product_files"]},
        "integration": {"sidecar": "s", "unresolved": [], "confinement_violations": 0},
    }


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_partial_rows_declared_file_reaches_review_passes_the_guard_and_lands_with_the_row_open(repo, case):
    rel, seeded, body = CASES[case]
    _stage(repo, rel)
    _write(repo, rel, body)
    _write(repo, NEIGHBOUR, "not declared\n")

    reply = _prep(repo)
    assert reply["error"] is None, reply
    assert reply["product_files"] >= 1, reply
    if rel.endswith(".py"):
        assert rel in _slice_files(reply)
    else:
        assert reply["review_skip"]["kind"] == "records-only" and reply["changed_declared"] == [rel]

    guard = _run_prep_block_with_replies([json.loads(json.dumps(reply))])
    assert "halted" not in guard and "error" not in guard, guard

    out = _commit(repo, _review(reply, "FAIL" if rel.endswith(".py") else "PASS"))
    assert out["committed"] is True, out
    assert out["partial_committed"] == ["C1"] and out["chunks_committed"] == []
    assert out.get("rows_coded", {}) == {}
    assert "rebuild" in out["blockers"]["C1"]
    assert rel in _git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert NEIGHBOUR not in _git(repo, "ls-files").splitlines()
    assert f"?? {NEIGHBOUR}" in _git(repo, "status", "--porcelain")


def test_a_file_that_predates_the_stage_refuses_no_change_and_the_halt_is_partial_delivery(repo):
    rel = "notes.md"
    _write(repo, rel, _MD_BODY)
    _stage(repo, rel)

    out = _commit(repo, reviewed())
    assert out["committed"] is False and out["refused"] == write_baseline.NO_CHANGE_REFUSAL, out
    assert rel not in _git(repo, "ls-files").splitlines()

    halted = _no_change_halt(out, "let _incompleteChunks=['C1'];")
    assert halted["halted"] == "partial-delivery"
    assert rel in halted["files"] and rel in halted["reason"]
    assert "no-op" not in json.dumps(halted)
