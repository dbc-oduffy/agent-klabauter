"""``dispatch.record_halted_run_landed`` is not blocked by another run's untracked halt record kept in this
run's chain; this run's own record and product paths still refuse."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run_landed as hrl
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RID = "warp-2026-11-09-x-20261109T000000-abcdef"
OTHER = "warp-2026-11-09-y-20261109T000000-f925b7"


@pytest.fixture(autouse=True)
def _no_launch(monkeypatch):
    monkeypatch.setattr(hrl, "_launch", lambda root, run_id: True)
    monkeypatch.setattr("coordinator_core.machine_resolver.registry_get", lambda key: None)


def _fixture(tmp_path: Path, kept_rel: str):
    """A halted run whose product landed and whose kept.json names *kept_rel*, a file not at HEAD."""
    def git(*a):
        return git_setup.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=str(tmp_path),
                              check=True, capture_output=True, text=True, **no_console_creationflags()).stdout.strip()

    git("init", "-q", "-b", "main")
    (tmp_path / "prod.py").write_text("v0\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "prod.py").write_text("work\n", encoding="utf-8")
    git("commit", "-q", "-am", "product")
    landed = git("rev-parse", "HEAD")
    target = tmp_path / kept_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('{"status": "halted"}\n', encoding="utf-8")
    blob = git("hash-object", "-w", kept_rel)
    d = tmp_path / "state" / "warp" / RID
    d.mkdir(parents=True, exist_ok=True)
    (d / "halted.json").write_text(json.dumps({
        "status": "halted", "halted": "x", "sizing_rel": None, "run_base_sha": base,
        "run_artifacts": {"withheld": {"prod.py": "halt-record-only", kept_rel: "halt-record-only"}},
    }), encoding="utf-8")
    (d / "kept.json").write_text(json.dumps({"post_checkpoint": {kept_rel: blob}}), encoding="utf-8")
    return landed


def test_another_runs_untracked_halt_record_does_not_block(tmp_path):
    landed = _fixture(tmp_path, f"state/warp/{OTHER}/halted.json")

    out = hrl._handler({"run_id": RID, "sha": landed}, tmp_path)

    assert out["ok"] is True and out["written"] is True, out


@pytest.mark.parametrize("kept_rel", [f"state/warp/{RID}/notes.json", "other.py"])
def test_own_record_and_product_paths_still_refuse(tmp_path, kept_rel):
    landed = _fixture(tmp_path, kept_rel)

    out = hrl._handler({"run_id": RID, "sha": landed}, tmp_path)

    assert out["ok"] is False and kept_rel in out["error"], out
