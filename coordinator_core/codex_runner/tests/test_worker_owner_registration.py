"""The engine's Codex worker launch registers the worker's thread as owned by the run's session."""

from __future__ import annotations

import json
import subprocess
import threading
import types
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coordinator_core import atomic_replace
from coordinator_core.codex_runner import workflow as agents
from coordinator_core.codex_runner import worker_attribution as wa
from coordinator_core.hooks import track_dispatched_agents
from coordinator_core.ops.dispatch_emit import cli_write_claim
from coordinator_core.session import core as session_core
from coordinator_core.win_portability import no_console_creationflags

PARENT = "5e1f0000-0000-4000-8000-0000000000c2"
THREAD = "d6e3aafe-f5e7-49cb-81f5-77c7036ed1bb"
RUN = "warp-2026-12-12-owner-reg-cccccc-20261212T000000-dddddd"
ROW = "C1"
DECLARED = "data/recipe-diff.json"
PROC = types.SimpleNamespace(pid=1)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                "GIT_CEILING_DIRECTORIES", "COORDINATOR_SVC_ROOT", "MACHINE_LOCAL_REGISTRY_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "settings"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_LOCK_ROOT", str(tmp_path / "locks"))
    monkeypatch.setenv("COORDINATOR_SESSION_ID", PARENT)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(root), check=True, **no_console_creationflags())
    session_core.init(PARENT, cwd=str(root))
    record = root / "scratch" / "warp" / RUN
    record.mkdir(parents=True)
    (record / "manifest.json").write_text(
        json.dumps({"rows": [{"id": ROW, "writes": [DECLARED]}]}), encoding="utf-8", newline=""
    )
    (root / "data").mkdir()
    (root / DECLARED).write_text('{"a": 1}\n', encoding="utf-8", newline="")
    (root / "data" / "other.json").write_text("{}\n", encoding="utf-8", newline="")
    return root, {wa.RUN_ENV: RUN, wa.ROW_ENV: ROW}


def _launch(rig, thread_id=THREAD):
    root, env = rig
    agents._record_worker_attribution(env, PROC, PARENT, root / "artifact", thread_id=thread_id, repo_root=root)


def _launch_with_observer(rig, monkeypatch):
    root, env = rig
    artifact_dir = root / ".git" / "artifact"
    artifact_dir.mkdir()
    host = types.SimpleNamespace(admission_file=lambda: None, read_recorded_peak=lambda *_: None)
    monkeypatch.setattr(agents.capacity, "_load_box_memory_host", lambda: host)
    monkeypatch.setattr(agents.capacity, "admit_before_spawn", lambda *a, **kw:
                        types.SimpleNamespace(admitted=True, peak_gib=0.125))
    monkeypatch.setattr(agents.capacity, "release_spawn", lambda *a, **kw: None)
    monkeypatch.setattr(agents.admission_post, "post", lambda *a, **kw: {})
    monkeypatch.setattr(agents, "_native_child_facts", lambda *a: {})
    monkeypatch.setattr(agents, "_child_birth", lambda _: None)

    def spawn(*args, stdout, **kwargs):
        stdout.write((json.dumps({"type": "thread.started", "thread_id": THREAD}) + "\n").encode())
        stdout.flush()
        return types.SimpleNamespace(pid=PROC.pid, returncode=0, communicate=lambda *a, **kw: None,
                                     kill=lambda: None)

    monkeypatch.setattr(agents.subprocess, "Popen", spawn)
    observed = []
    with (artifact_dir / "stdout.jsonl").open("w+b") as stdout:
        agents._run_admitted(["codex"], "work", env=env, repo_root=root, artifact_dir=artifact_dir,
                             backend="codex", options={}, parent_session_id=PARENT, timeout_s=5,
                             on_spawn=None, stdout=stdout, stderr=None, on_native_thread=observed.append)
    assert [event["session_id"] for event in observed] == [THREAD]


def _claim(root: Path, agent_id: str, path: str = DECLARED) -> dict:
    return cli_write_claim._handler(
        {"run_id": RUN, "row_id": ROW, "path": path, "cli": "recipe-diff", "agent_id": agent_id}, repo_root=root / ".git"
    )


def _pointer(root: Path, name: str) -> Path:
    return Path(session_core.sessions_dir(str(root))) / ".agents" / name / "em-session-id.txt"


def test_launch_registers_both_thread_forms_and_the_exact_claim_is_accepted(rig, monkeypatch):
    root, _ = rig
    assert _claim(root, THREAD)["ok"] is False
    _launch_with_observer(rig, monkeypatch)
    assert _pointer(root, THREAD).read_text(encoding="utf-8") == PARENT + "\n"
    assert _pointer(root, uuid.UUID(THREAD).hex).read_text(encoding="utf-8") == PARENT + "\n"
    for agent_id in (THREAD, uuid.UUID(THREAD).hex):
        out = _claim(root, agent_id)
        assert out["ok"] is True and out["claimed"] == DECLARED


def test_a_registered_worker_still_cannot_claim_an_undeclared_path(rig, monkeypatch):
    root, _ = rig
    _launch_with_observer(rig, monkeypatch)
    out = _claim(root, THREAD, "data/other.json")
    assert out["ok"] is False and DECLARED in out["error"]


def test_no_thread_yet_registers_nothing(rig):
    root, env = rig
    agents._record_worker_attribution(env, PROC, PARENT, root / "artifact", thread_id=None, repo_root=root)
    assert not _pointer(root, THREAD).exists()
    assert not _pointer(root, str(uuid.UUID(THREAD).hex)).exists()


def test_a_run_without_workflow_ids_registers_nothing(rig):
    root, _ = rig
    agents._record_worker_attribution({}, PROC, PARENT, root / "artifact", thread_id=THREAD, repo_root=root)
    assert not _pointer(root, THREAD).exists()


def test_an_existing_back_pointer_is_kept(rig):
    root, _ = rig
    pointer = _pointer(root, THREAD)
    pointer.parent.mkdir(parents=True)
    pointer.write_text("other-owner\n", encoding="utf-8", newline="")
    _launch(rig)
    assert pointer.read_text(encoding="utf-8") == "other-owner\n"


@pytest.mark.parametrize("legacy_empty", [False, True])
def test_owner_pointer_is_published_in_one_step(rig, monkeypatch, legacy_empty):
    root, _ = rig
    pointer = _pointer(root, uuid.UUID(THREAD).hex)
    if legacy_empty:
        pointer.parent.mkdir(parents=True)
        pointer.touch()

    replace = atomic_replace._replace_with_retry
    publications = []

    def observe_replace(src, dst):
        if Path(dst) == pointer:
            assert pointer.exists() is legacy_empty
            assert Path(src).read_bytes() == (PARENT + "\n").encode()
            publications.append(dst)
        return replace(src, dst)

    monkeypatch.setattr(atomic_replace, "_replace_with_retry", observe_replace)
    agents._register_worker_owner(root, THREAD, PARENT)
    track_dispatched_agents._write_backpointer_sync(str(pointer), "other-owner")
    assert publications == [str(pointer)]
    assert pointer.read_text(encoding="utf-8") == PARENT + "\n"


def test_launch_and_hook_publish_only_one_owner(rig, monkeypatch):
    root, _ = rig
    pointer = _pointer(root, uuid.UUID(THREAD).hex)
    pointer.parent.mkdir(parents=True)
    ready = threading.Barrier(2, timeout=5)
    publish = track_dispatched_agents.publish_owner_backpointer
    replace = atomic_replace._replace_with_retry
    publications = []

    def start_together(target, session_id):
        if target == pointer:
            ready.wait()
        publish(target, session_id)

    def observe_replace(src, dst):
        if Path(dst) == pointer:
            publications.append(Path(src).read_bytes())
        return replace(src, dst)

    monkeypatch.setattr(track_dispatched_agents, "publish_owner_backpointer", start_together)
    monkeypatch.setattr(atomic_replace, "_replace_with_retry", observe_replace)
    with ThreadPoolExecutor(max_workers=2) as threads:
        launch = threads.submit(agents._register_worker_owner, root, THREAD, PARENT)
        hook = threads.submit(track_dispatched_agents._write_backpointer_sync, str(pointer), "other-owner")
        launch.result(timeout=5)
        hook.result(timeout=5)

    owner = pointer.read_bytes()
    assert owner in ((PARENT + "\n").encode(), b"other-owner\n")
    assert publications == [owner]


def test_a_bad_thread_id_never_halts_the_worker(rig):
    root, _ = rig
    (root / "artifact").mkdir()
    _launch(rig, thread_id="not-a-uuid")
    assert not _pointer(root, THREAD).exists()
