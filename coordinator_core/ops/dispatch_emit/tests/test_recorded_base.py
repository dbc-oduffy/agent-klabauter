"""recorded_base_image prefers the snapshot blob, then the run base blob; rebase_onto_head keeps only the run's hunks."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from coordinator_core.ops.dispatch_emit import recorded_base, stage_dirt_snapshot as snap
from coordinator_core.testing import git_setup

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, creationflags=_NOWIN,
    ).stdout.strip()


def _repo(tmp_path: Path, content: bytes) -> tuple[Path, str]:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "f.txt").write_bytes(content)
    _git(root, "add", "f.txt")
    _git(root, "commit", "-q", "-m", "base")
    return root, _git(root, "rev-parse", "HEAD")


def _record(tmp_path: Path, run_base: str | None, snapshot: dict | None = None) -> Path:
    rdir = tmp_path / "run"
    rdir.mkdir()
    if run_base:
        (rdir / "manifest.json").write_text(json.dumps({"head_sha": run_base}), encoding="utf-8")
    for path, data in (snapshot or {}).items():
        sha = snap._blob_sha(data)
        blobs = rdir / snap.PRE_STAGE_BLOB_DIR
        blobs.mkdir(exist_ok=True)
        (blobs / sha).write_bytes(data)
        (rdir / snap.SNAPSHOT_FILE).write_text(
            json.dumps({"schema": snap._SCHEMA, "pre_stage": {path: sha}}), encoding="utf-8"
        )
    return rdir


def test_snapshot_blob_wins_over_run_base(tmp_path):
    root, base = _repo(tmp_path, b"run base\n")
    rdir = _record(tmp_path, base, {"f.txt": b"dirty before stage\n"})
    assert recorded_base.recorded_base_image(root, rdir, "f.txt") == b"dirty before stage\n"


def test_run_base_blob_used_when_snapshot_silent(tmp_path):
    root, base = _repo(tmp_path, b"run base\n")
    rdir = _record(tmp_path, base)
    assert recorded_base.recorded_base_image(root, rdir, "f.txt") == b"run base\n"


def test_none_when_neither(tmp_path):
    root, base = _repo(tmp_path, b"run base\n")
    assert recorded_base.recorded_base_image(root, None, "f.txt") is None
    assert recorded_base.recorded_base_image(root, _record(tmp_path, None), "f.txt") is None
    other = tmp_path / "other"
    other.mkdir()
    (other / "manifest.json").write_text(json.dumps({"head_sha": base}), encoding="utf-8")
    assert recorded_base.recorded_base_image(root, other, "missing.txt") is None


def test_rebase_unchanged_head_returns_image():
    assert recorded_base.rebase_onto_head(b"a\nb\n", b"a\nB\n", b"a\nb\n") == b"a\nB\n"


def test_rebase_carries_only_own_hunk_onto_changed_head():
    base = b"one\ntwo\nthree\nfour\nfive\nsix\nseven\neight\n"
    image = base.replace(b"two\n", b"TWO\n")
    head = base.replace(b"seven\n", b"foreign\n")
    out = recorded_base.rebase_onto_head(base, image, head)
    assert out == base.replace(b"two\n", b"TWO\n").replace(b"seven\n", b"foreign\n")


def test_rebase_collision_is_none():
    base = b"one\ntwo\nthree\n"
    assert recorded_base.rebase_onto_head(base, b"one\nTWO\nthree\n", b"one\nPEER\nthree\n") is None
