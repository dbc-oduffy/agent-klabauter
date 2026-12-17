"""A publish that fails part-way never leaves new staged bodies under the old manifest: the run's prompts dir reads
the old (bodies, manifest) pair or the new, so `verify` holds across a same-ID recompose that aborts."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ops.dispatch_emit import ask_staged_prompts as asp
from coordinator_core.ops.dispatch_emit.tests import _same_id_refire_fixture as fx

pytestmark = pytest.mark.timeout(120)

OLD = {"plan": "plan stage body\n", "review-reverify": "the pinned original\n"}
NEW = {"plan": "plan stage body\n", "review-reverify": "a recomposed body\n", "extra": "a third body\n"}


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    asp.publish_bodies(tmp_path / asp.PROMPTS_DIR, dict(OLD))
    return tmp_path


def _failing_second_write(path: Path, data: bytes) -> None:
    if path.name == "extra.md":
        raise OSError("disk stalled")
    atomic_write_bytes(path, data)


def test_a_publish_that_fails_after_rewriting_a_body_restores_the_old_pair(run_dir):
    before = asp._read_manifest(run_dir / asp.PROMPTS_DIR)
    with pytest.raises(OSError):
        asp.publish_bodies(run_dir / asp.PROMPTS_DIR, dict(NEW), _failing_second_write)
    asp.verify(run_dir)
    assert asp._read_manifest(run_dir / asp.PROMPTS_DIR) == before
    assert (run_dir / "prompts" / "review-reverify.md").read_text(encoding="utf-8") == OLD["review-reverify"]
    assert not (run_dir / "prompts" / "extra.md").exists()


def test_a_manifest_write_failure_restores_the_old_bodies(run_dir, monkeypatch):
    def refuse(prompts_dir, manifest):
        raise OSError("manifest replace failed")

    monkeypatch.setattr(asp, "write_manifest", refuse)
    with pytest.raises(OSError):
        asp.publish_bodies(run_dir / asp.PROMPTS_DIR, dict(NEW))
    monkeypatch.undo()
    asp.verify(run_dir)
    assert (run_dir / "prompts" / "review-reverify.md").read_text(encoding="utf-8") == OLD["review-reverify"]


def test_a_publish_that_completes_lands_the_new_pair(run_dir):
    merged = asp.publish_bodies(run_dir / asp.PROMPTS_DIR, dict(NEW))
    asp.verify(run_dir)
    assert merged == asp.manifest_of(NEW)
    assert (run_dir / "prompts" / "review-reverify.md").read_text(encoding="utf-8") == NEW["review-reverify"]


def test_a_same_id_refire_leaves_the_parked_runs_bodies_and_manifest_as_published(tmp_path, monkeypatch):
    monkeypatch.setattr(fx.hook, "_spawn_recompose", lambda root, run_id: False)
    parked = fx.parked_run(tmp_path / "repo")
    fx.same_id_refire(parked.repo, parked.run_id)
    asp.verify(parked.rd)
    assert asp._read_manifest(parked.rd / asp.PROMPTS_DIR) == parked.manifest
