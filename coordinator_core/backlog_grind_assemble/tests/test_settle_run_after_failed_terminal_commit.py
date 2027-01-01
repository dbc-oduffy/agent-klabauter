"""End to end: a terminal commit that met a stale post image, then `grind-row settle-run`, lands the product and closes the row.

Before the stale-post repair the first `commit_grind_rows` call held the row as `no fix path changed`,
reopened it, and settle-run answered `nothing_to_commit` with the fix still dirty.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.backlog_grind_assemble import grind_fix_paths, grind_rows
from coordinator_core.testing import git_setup
from coordinator_core.backlog_grind_assemble.tests.test_grind_rows import _write_profile
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import write_object
from coordinator_core.ops.dispatch_emit import grind_commit_contract as contract
from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import params_path
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "20261208T170151Z"
PROFILE = "bug"
ROW = "r1"
PRODUCT = "pkg/product.py"
QUEUE = "state/bug-backlog"
ARCHIVE = "archive/bug-backlog/2026-12"
EVIDENCE = f"state/queue-grind/{PROFILE}/evidence/{RUN}"
OLD = "FLAG = 1\n"
FIXED = "FLAG = 2\n"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    _write(root, PRODUCT, OLD)
    _write(root, f"{QUEUE}/{ROW}.yaml", f"id: {ROW}\n")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    _write_profile(tmp_path / "profiles", archive_path="archive/bug-backlog", schema_rel="schema/bug.schema.json")
    return root


def _stale_run(root: Path, *, archived: bool) -> None:
    """The failed-terminal-commit shape: pre == post == HEAD blob, the fix on disk, fix-leg record and params persisted."""
    sha = write_object(resolve_git_common_dir(root), b"blob", OLD.encode("utf-8"))
    images = root / contract.row_images_rel(RUN, ROW)
    images.mkdir(parents=True)
    (images / contract.IMAGE_RECORD_FILE).write_text(
        json.dumps({"pre": {PRODUCT: sha}, "post": {PRODUCT: sha}}), encoding="utf-8"
    )
    _write(root, PRODUCT, FIXED)
    _write(root, f"{EVIDENCE}/{ROW}.done.md", "done\n")
    grind_fix_paths.write(root / "scratch" / "warp" / RUN, ROW, [PRODUCT], [], [])
    if archived:
        (root / QUEUE / f"{ROW}.yaml").rename(_archive_target(root))
    row = {
        "row_id": ROW, "outcome": "done", "paths": [PRODUCT, f"{ARCHIVE}/{ROW}.yaml"],
        "deleted_paths": [f"{QUEUE}/{ROW}.yaml"], "fix_paths": [PRODUCT],
    }
    persisted = params_path(root, RUN)
    persisted.parent.mkdir(parents=True, exist_ok=True)
    persisted.write_text(json.dumps({"grind": {"profile": PROFILE, "rows": [row]}}), encoding="utf-8")


def _archive_target(root: Path) -> Path:
    target = root / ARCHIVE / f"{ROW}.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _settle(tmp_path: Path, root: Path, capsys: pytest.CaptureFixture[str]) -> tuple:
    code = grind_rows.main([
        "settle-run", "--profile-dir", str(tmp_path / "profiles"), "--profile", PROFILE, "--run-id", RUN,
        "--queue", QUEUE, "--repo-root", str(root),
    ])
    out = capsys.readouterr().out.strip()
    return code, json.loads(out)


def _assert_landed(root: Path, code: int, reply: dict) -> None:
    assert code == 0 and reply["committed"] is True
    assert reply.get("nothing_to_commit") is not True
    assert _git(["show", f"HEAD:{PRODUCT}"], root) == FIXED
    tree = _git(["ls-tree", "-r", "--name-only", "HEAD"], root).split()
    assert f"{ARCHIVE}/{ROW}.yaml" in tree and f"{QUEUE}/{ROW}.yaml" not in tree
    assert PRODUCT not in _git(["status", "--porcelain"], root)


def test_settle_run_lands_the_product_of_an_archived_row_with_a_stale_post_image(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _stale_run(repo, archived=True)
    code, reply = _settle(tmp_path, repo, capsys)
    _assert_landed(repo, code, reply)
    assert reply["source"] == "params-file"


def test_settle_run_closes_a_reopened_row_and_lands_its_product(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _stale_run(repo, archived=False)
    code, reply = _settle(tmp_path, repo, capsys)
    _assert_landed(repo, code, reply)
    assert not (repo / QUEUE / f"{ROW}.yaml").exists()


def test_a_dirty_product_with_no_fix_leg_record_is_never_nothing_to_commit(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _stale_run(repo, archived=False)
    (repo / "scratch" / "warp" / RUN / "fix-paths" / f"{ROW}.json").unlink()
    code, reply = _settle(tmp_path, repo, capsys)
    assert code == 1 and reply["committed"] is False
    assert reply["product_dirty"] == [PRODUCT] and reply["nothing_to_commit"] is False
    assert (repo / PRODUCT).read_text(encoding="utf-8") == FIXED
