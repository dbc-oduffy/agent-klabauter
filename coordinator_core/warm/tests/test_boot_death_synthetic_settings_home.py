"""End-to-end boot-death repro through the op CLI under a synthetic settings home.

Drives `python -m coordinator_core.invoke ping` twice as real subprocesses against a stamped
hard-linked engine copy, a tmp settings home whose registry lacks `repos.agent_klabauter`, and
the suite's isolated runtime base, so no live svc dir or server is touched. A real detached
warm-server child is spawned and dies at boot; the record, the boot-death pointer and
the respawn backoff are read back off disk and stderr.

The registry gap alone does not kill the child: it derives its engine root from its own file
location. The death is induced by a `sitecustomize` that runs only in the spawned child (keyed on
the spawner's `COORDINATOR_WARM_BOOT_DEATH_PATH`) and points `COORDINATOR_ENGINE_ROOT` at a
deleted tree, which `engine_root_divergence_message` refuses with exit 2.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import yaml

from coordinator_core.warm import boot_death, breadcrumb, skew

_PKG = Path(__file__).resolve().parents[2]
_REPO = _PKG.parent

_SITECUSTOMIZE = """\
import os

if os.environ.get({env!r}):
    os.environ["COORDINATOR_ENGINE_ROOT"] = {gone!r}
"""


def _link_or_copy(src: str, dst: str) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _build_engine_copy(dest: Path) -> Path:
    # invariant: a link/copy under `dest`, never a symlink -- `current_engine_clone()` resolves
    # symlinks, and the client declines an unstamped root, so the copy carries its own stamp.
    shutil.copytree(
        _PKG,
        dest / "coordinator_core",
        # The Python server's boot is under test; a tree carrying the native engine starts that one.
        ignore=shutil.ignore_patterns("tests", ".pytest_cache", "native"),
        copy_function=_link_or_copy,
    )
    shutil.copy2(_REPO / "pyproject.toml", dest / "pyproject.toml")
    skew.write_engine_stamp(dest, "sha:synthetic-boot-death-repro")
    return dest


def _build_settings_home(home: Path, engine: Path) -> None:
    machine_local = home / "machine-local"
    machine_local.mkdir(parents=True)
    (machine_local / "registry.local.toml").write_text(
        f'[repos]\nagent_klabauter = "{engine.as_posix()}"\n', encoding="utf-8"
    )


def _run_ping(engine: Path, env: dict) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "ping"],
        cwd=str(engine),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _death_rows(record: Path) -> list:
    if not record.exists():
        return []
    rows = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines() if line]
    return [r for r in rows if r.get("kind") == "death"]


def _wait_for_death_row(record: Path, deadline_secs: float = 60.0) -> list:
    deadline = time.monotonic() + deadline_secs
    while time.monotonic() < deadline:
        rows = _death_rows(record)
        if rows:
            return rows
        time.sleep(0.1)
    return _death_rows(record)


def test_boot_death_leaves_record_names_it_and_backs_off(tmp_path: Path) -> None:
    engine = _build_engine_copy(tmp_path / "engine")
    home = tmp_path / "settings-home"
    _build_settings_home(home, engine)
    inject = tmp_path / "inject"
    inject.mkdir()
    (inject / "sitecustomize.py").write_text(
        _SITECUSTOMIZE.format(
            env=boot_death.BOOT_DEATH_PATH_ENV, gone=str(tmp_path / "deleted-engine-root")
        ),
        encoding="utf-8",
    )

    runtime_base = Path(os.environ[breadcrumb.RUNTIME_BASE_ENV])
    svc = breadcrumb.svc_dir(engine)
    assert runtime_base in svc.parents
    record = boot_death.boot_death_path(svc)
    stderr_capture = boot_death.boot_stderr_path(svc)

    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COORDINATOR"))
    }
    env.update(
        {
            "COORDINATOR_SETTINGS_HOME": str(home),
            "COORDINATOR_WARM_RUNTIME_BASE": str(runtime_base),
            "COORDINATOR_WARM": "1",
            "COORDINATOR_WARM_BOOT_WAIT_SECS": "30",
            # invariant: the suite's HOME quarantine hides a user-site `yaml` from the child.
            "PYTHONPATH": os.pathsep.join(
                [str(engine), str(inject), str(Path(yaml.__file__).resolve().parents[1])]
            ),
        }
    )

    first = _run_ping(engine, env)

    rows = _wait_for_death_row(record)
    assert len(rows) == 1, (rows, first.stderr)
    row = rows[0]
    assert "engine-root" in row["stage"], (row, first.stderr)
    assert row["exit_code"] == 2
    assert row["reason"]

    unreachable = [ln for ln in first.stderr.splitlines() if "The warm server died at boot" in ln]
    assert unreachable, (first.returncode, first.stdout, first.stderr)
    assert str(record) in unreachable[0]
    assert str(stderr_capture) in unreachable[0]
    assert "ENGINE UNREACHABLE" not in first.stderr
    assert row["stage"] not in unreachable[0]
    detail_log = (home / "state" / "engine-unreachable.log").read_text(encoding="utf-8")
    assert row["stage"] in detail_log and "exit 2" in detail_log
    assert stderr_capture.exists()
    assert "refusing to boot" in stderr_capture.read_text(encoding="utf-8")

    before = stderr_capture.stat().st_mtime_ns
    second = _run_ping(engine, env)

    assert len(_death_rows(record)) == 1
    assert stderr_capture.stat().st_mtime_ns == before
    unreachable_again = [ln for ln in second.stderr.splitlines() if "The warm server died at boot" in ln]
    assert unreachable_again, second.stderr
    assert "next respawn in" in unreachable_again[0]
    assert str(record) in unreachable_again[0]
