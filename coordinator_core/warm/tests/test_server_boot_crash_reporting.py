"""Tests for `coordinator_core.warm.server`'s boot-crash reporting guard.

Spec backlink: state/subagent-share/1c9c881e-02dd-4b91-b65c-5275748a2fa4/
coordinatorexecutor-f461a99c.md's BLINDFOLD #1 -- before this guard,
`main()` had no top-level try/except: a crash between resolving the engine
clone and `serve_forever`'s own setup wrote an uncaught traceback to
`sys.stderr`, which `detached_spawn.spawn_detached` opens as
`subprocess.DEVNULL` for the real spawn path, and reached no log, no
telemetry, nothing.

`test_main_reports_run_guarded_crash_and_reraises` proves the LOGIC
in-process (fast, deterministic, no subprocess): a `_run_guarded` failure
is reported via `record_child_failure` before `main()` re-raises.

`test_boot_crash_surfaces_under_devnull_stdio` proves the property the
audit's fix is actually FOR: that the report reaches disk even when the
process's own stdio is fully redirected to DEVNULL, exactly as
`detached_spawn.spawn_detached` configures every real detached child. This
is the one claim an in-process test cannot make on its own -- DEVNULL
redirection only exists at the OS-process boundary -- so it runs the
guard in a real subprocess. It does NOT start a warm server: `_run_guarded`
is monkeypatched to raise before any election, pipe bind, or breadcrumb
write happens, so no `%LOCALAPPDATA%\\coordinator\\warm\\` breadcrumb
directory is ever created and there is nothing to clean up afterward.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.warm import server

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def test_main_reports_run_guarded_crash_and_reraises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `_run_guarded` failure must reach `record_child_failure` with the
    real exception, and `main()` must still raise -- not swallow it into a
    quiet non-zero return, per PM ruling: die audibly, not gracefully."""
    boom = RuntimeError("boot exploded before election")

    def _raise():
        raise boom

    monkeypatch.setattr(server, "_run_guarded", _raise)
    monkeypatch.setattr(server.sys, "platform", "win32")

    recorded = {}

    def _fake_record_child_failure(repo_root, script_path, *, exit_code=None, exc=None) -> None:
        recorded["repo_root"] = repo_root
        recorded["script_path"] = script_path
        recorded["exc"] = exc

    monkeypatch.setattr(
        "coordinator_core.ops.ceremony.detached_spawn.record_child_failure",
        _fake_record_child_failure,
    )

    with pytest.raises(RuntimeError):
        server.main()

    assert recorded["exc"] is boom
    assert recorded["script_path"] == server.__file__


def test_boot_crash_surfaces_under_devnull_stdio(tmp_path: Path) -> None:
    """Real-subprocess proof: a `_run_guarded` crash still lands a "CHILD
    FAILED" record in `state/housekeeping-failures.log` when the child's
    own stdin/stdout/stderr are all `subprocess.DEVNULL`, matching
    `detached_spawn.spawn_detached`'s exact stdio configuration for every
    real spawn."""
    repo_root = Path(server.__file__).resolve().parents[2]
    fake_repo_root = tmp_path / "fake-repo-root"
    fake_repo_root.mkdir()

    worker = tmp_path / "_boot_crash_worker.py"
    worker.write_text(
        "import sys\n"
        "sys.path.insert(0, %r)\n"
        "from coordinator_core.warm import server\n"
        "def _raise():\n"
        "    raise RuntimeError('synthetic boot crash under DEVNULL')\n"
        "server._run_guarded = _raise\n"
        "server._engine_clone_root = lambda: %r\n"
        "sys.exit(server.main())\n"
        % (str(repo_root), str(fake_repo_root)),
        encoding="utf-8",
    )

    # trap: an inherited engine root differs from the fake clone, so main() returns before the crash.
    env = {k: v for k, v in os.environ.items() if k != "COORDINATOR_ENGINE_ROOT"}
    proc = subprocess.run(
        [sys.executable, str(worker)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    assert proc.returncode != 0  # died, audibly -- not a quiet 0

    log_path = fake_repo_root / "state" / "housekeeping-failures.log"
    content = log_path.read_text(encoding="utf-8")
    assert "CHILD FAILED" in content
    assert "RuntimeError" in content
    assert "synthetic boot crash under DEVNULL" in content


def _run_entry_worker(tmp_path: Path, body: str, record: Path) -> "subprocess.CompletedProcess":
    repo_root = Path(server.__file__).resolve().parents[2]
    worker = tmp_path / "_entry_worker.py"
    worker.write_text(
        "import sys\n"
        "sys.path.insert(0, %r)\n"
        "from coordinator_core.warm import server\n"
        "server.scrub_test_env = lambda: None\n"
        "%s\n"
        "sys.exit(server._process_entry())\n" % (str(repo_root), body),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["COORDINATOR_WARM_BOOT_DEATH_PATH"] = str(record)
    return subprocess.run(
        [sys.executable, str(worker)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _rows(record: Path) -> list:
    import json

    return [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]


def test_boot_crash_leaves_boot_death_row_under_devnull(tmp_path: Path) -> None:
    record = tmp_path / "svc" / "server-boot-death.jsonl"
    proc = _run_entry_worker(
        tmp_path,
        "server._engine_clone_root = lambda: (_ for _ in ()).throw(RuntimeError('registry key missing'))",
        record,
    )
    assert proc.returncode != 0
    rows = _rows(record)
    assert len(rows) == 1
    assert rows[0]["kind"] == "death"
    assert rows[0]["stage"] == "engine-root-resolution"
    assert "registry key missing" in rows[0]["reason"]
    assert rows[0]["exit_code"] == 1


def test_divergence_refusal_records_once_with_exit_2(tmp_path: Path) -> None:
    record = tmp_path / "server-boot-death.jsonl"
    proc = _run_entry_worker(
        tmp_path,
        "server._engine_clone_root = lambda: %r\n"
        "server.engine_root_divergence_message = lambda root: 'engine root diverged'"
        % str(tmp_path),
        record,
    )
    assert proc.returncode == 2
    rows = _rows(record)
    assert [(r["stage"], r["reason"], r["exit_code"]) for r in rows] == [
        ("engine-root-divergence", "engine root diverged", 2)
    ]


def test_clean_zero_return_records_nothing(tmp_path: Path) -> None:
    record = tmp_path / "server-boot-death.jsonl"
    proc = _run_entry_worker(
        tmp_path,
        "server._engine_clone_root = lambda: %r\n"
        "server.engine_root_divergence_message = lambda root: None\n"
        "server._run_guarded = lambda: 0" % str(tmp_path),
        record,
    )
    assert proc.returncode == 0
    assert not record.exists()


def test_accept_ready_records_served_and_clears_streak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.warm import boot_death

    record = tmp_path / "server-boot-death.jsonl"
    boot_death.record_boot_death(record, stage="x", reason="y", exit_code=1, pid=1)
    monkeypatch.setenv(boot_death.BOOT_DEATH_PATH_ENV, str(record))
    monkeypatch.setattr(server, "_boot_served", False)
    server._note_boot_served(tmp_path)
    assert boot_death.latest(record) is None
    server._note_boot_death("late", "after serving", 1)
    assert boot_death.latest(record) is None


def test_spawn_detached_captures_child_stderr(tmp_path: Path) -> None:
    import time

    from coordinator_core.ops.ceremony import detached_spawn

    script = tmp_path / "boom.py"
    script.write_text("import sys\nsys.stderr.write('pre-guard death\\n')\n", encoding="utf-8")
    err = tmp_path / "svc" / "stderr.log"
    spawned = detached_spawn.spawn_detached(
        str(tmp_path), str(script), stderr_path=err
    )
    if not spawned:
        pytest.skip("spawn refused under test (spawn gate)")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not (err.exists() and err.read_text()):
        time.sleep(0.1)
    assert "pre-guard death" in err.read_text()
