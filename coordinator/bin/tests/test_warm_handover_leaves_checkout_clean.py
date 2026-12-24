"""A warm-engine handover leaves the published engine checkout's `git status` clean.

Drives `pair_stop.restart_warm_pair` (the call `warm-engine-stop.py` makes by default) against a
git-committed engine tree shaped like the published mirror: stamp records committed, the mirror's
`.gitignore` as the publish transform ships it (`dist/klabauter-toplevel/.gitignore`). Process seams
(spawn, successor probe, pair stop, supervisor, front door) are stubbed; the handover's own file
writes are real. A failure names each dirty path and the writer that produced it.
"""

from __future__ import annotations

import os
import subprocess
import types
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb, client, front_door, handover, pair_stop, skew, supervisor
from coordinator_core.testing import git_setup
from coordinator_core.warm.door import build as door_build

_REPO = Path(__file__).resolve().parents[3]
_MIRROR_GITIGNORE = _REPO / "dist" / "klabauter-toplevel" / ".gitignore"
_STAMP = "sha:bbb4d1bfb1521b15ab37234f8dfca0edad8c4c5c\n"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Dirty path -> the writer that produced it (the diagnosis a fix targets).
_WRITERS = {
    "coordinator_core/_engine_stamp": "warm.handover._replace_stamp_with_retry -> skew.replace_engine_stamp_bytes "
    "(pair_stop.restart_warm_pair rotates the stamp with a +restart-<nonce> suffix)",
    "coordinator_core/_engine_source_head": "warm.handover._replace_source_head_with_retry -> "
    "skew.replace_engine_source_head_bytes (pair_stop.restart_warm_pair rotates the head the same way)",
    "coordinator_core/warm/door/door": "door install build (warm.door.build_posix), not the handover",
    "coordinator_core/warm/door/door.provenance.json": "door install build (warm.door.build_posix), not the handover",
    "coordinator_core/warm/door/door.engine-root.txt": "warm.door.build.write_sidecar, not the handover",
}


def _git(root: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    done = git_setup.run(["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True,
                          creationflags=_NO_WINDOW)
    return done.stdout


def _dirty(root: Path) -> list[str]:
    return [line for line in _git(root, "status", "--porcelain", "--untracked-files=all").splitlines() if line]


def _explain(lines: list[str]) -> str:
    rows = []
    for line in lines:
        path = line[3:]
        rows.append(f"  {line}  <- {_WRITERS.get(path, 'unknown writer')}")
    return "the engine checkout is dirty:\n" + "\n".join(rows)


@pytest.fixture
def engine_root(tmp_path: Path) -> Path:
    root = tmp_path / "engine"
    (root / "coordinator_core" / "warm" / "door").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_text(_STAMP, encoding="utf-8", newline="")
    (root / "coordinator_core" / "_engine_source_head").write_text(_STAMP, encoding="utf-8", newline="")
    (root / client.SERVER_ENTRY_SCRIPT).write_text("# warm server entry\n", encoding="utf-8")
    (root / ".gitignore").write_bytes(_MIRROR_GITIGNORE.read_bytes())
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "published engine")
    assert _dirty(root) == []
    return root


def _stub_process_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pair_stop, "find_pair_processes", lambda root, **k: [types.SimpleNamespace(pid=999999)])
    monkeypatch.setattr(client, "spawn_detached", lambda *a, **k: True)
    monkeypatch.setattr(breadcrumb, "wait_for_successor_answer", lambda *a, **k: {"pid": 4242})
    monkeypatch.setattr(pair_stop, "stop_warm_pair", lambda *a, **k: types.SimpleNamespace(
        ok=lambda: True, render_survivors=lambda: ""))
    monkeypatch.setattr(handover, "_write_restart_marker", lambda svc_dir: None)
    monkeypatch.setattr(handover, "_drain_fail_open_friction", lambda root: None)
    monkeypatch.setattr(supervisor, "ensure_listener", lambda root: None)
    monkeypatch.setattr(front_door, "ensure_front_door", lambda root: "http://stub")
    monkeypatch.setattr(breadcrumb, "holder_successor_spawn", lambda: __import__("contextlib").nullcontext())


def test_a_warm_handover_leaves_the_engine_checkout_clean(engine_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_process_seams(monkeypatch)

    result = pair_stop.restart_warm_pair(engine_root)

    assert result.outcome == pair_stop.RESTART_RESTARTED
    assert skew.read_engine_stamp_bytes(engine_root) is not None
    dirty = _dirty(engine_root)
    assert dirty == [], _explain(dirty)


def test_a_built_door_leaves_the_engine_checkout_clean(engine_root: Path) -> None:
    door_dir = engine_root / "coordinator_core" / "warm" / "door"
    door_build.write_sidecar(door_dir / "door", engine_root)
    (door_dir / "door").write_bytes(b"\x7fELF")
    (door_dir / "door.provenance.json").write_text("{}\n", encoding="utf-8")

    dirty = _dirty(engine_root)
    assert dirty == [], _explain(dirty)
