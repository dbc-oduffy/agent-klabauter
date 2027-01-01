"""`machine-local set` of a data key to a scratch path warns on stderr and still writes."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

_IMPL = Path(__file__).resolve().parents[2] / "templates" / "bin" / "_machine_local.py"
_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_MARK = "path in scratch"


@pytest.fixture
def box(tmp_path):
    reg = tmp_path / "reg"
    reg.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    (reg / "registry.local.toml").write_text(
        f"schema = 1\n\"paths.scratch_root\" = '{tmp_path / 'scratch'}'\n"
        f"\"paths.durable_root\" = '{tmp_path / 'durable'}'\n\"repos.x\" = '{repo}'\n",
        encoding="utf-8",
    )
    env = dict(os.environ, MACHINE_LOCAL_REGISTRY_DIR=str(reg), HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    env.pop("REPO_X", None)

    def run(*argv):
        return subprocess.run(
            [sys.executable, str(_IMPL), *argv],
            env=env, capture_output=True, text=True, timeout=60, creationflags=_NO_CONSOLE,
        )

    return run, reg, tmp_path


def _warned(proc):
    assert proc.returncode == 0, proc.stderr
    if _MARK not in proc.stderr:
        return False
    assert "paths.durable_root" in proc.stderr and "paths.build_root" in proc.stderr
    assert "credential" in proc.stderr and "A-NEEDED-FILE-IN-SCRATCH-IS-ALREADY-LOST" in proc.stderr
    return True


def test_a_store_under_scratch_root_is_written_and_warned_without_the_value(box):
    run, reg, tmp = box
    value = str(tmp / "scratch" / "demo")

    proc = run("set", "stores.demo.path", value)

    assert _warned(proc)
    assert "stores.demo.path" in proc.stderr and value not in proc.stderr
    assert proc.stdout.startswith("machine-local: added 'stores.demo.path'")
    assert value in (reg / "registry.local.toml").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "value",
    [
        "${repos.x}/scratch/d",
        "${repos.x}/state/scratch/d",
        "scratch/x",
        "state/scratch/x",
        "scratch\\x",
        "~/scratch/d",
    ],
)
def test_scratch_spellings_warn(box, value):
    run, _, _ = box

    assert _warned(run("set", "demo.model", value))


def test_the_scratch_root_itself_counts_for_a_data_key(box):
    run, _, tmp = box

    assert _warned(run("set", "paths.data_root", str(tmp / "scratch")))


@pytest.mark.parametrize("key", ["paths.build_root", "demo.staging_dir"])
def test_a_key_that_holds_no_data_is_silent(box, key):
    run, _, tmp = box

    assert not _warned(run("set", key, str(tmp / "scratch" / "d")))


@pytest.mark.parametrize("value", ["~/durable/d", "~/scratch-other/d", "${repos.x}/scratchpad/d"])
def test_a_value_outside_scratch_is_silent(box, value):
    run, _, _ = box

    assert not _warned(run("set", "demo.model", value))


def test_dry_run_warns_and_writes_nothing(box):
    run, reg, tmp = box
    before = (reg / "registry.local.toml").read_bytes()

    assert _warned(run("set", "--dry-run", "stores.demo.path", str(tmp / "scratch" / "d")))
    assert (reg / "registry.local.toml").read_bytes() == before


def test_a_global_set_warns(box):
    run, reg, tmp = box

    assert _warned(run("set", "--global", "stores.demo.path", str(tmp / "scratch" / "d")))
    assert (reg / "registry.toml").exists()


@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
def test_a_concern_set_warns(box, flags):
    run, reg, tmp = box

    assert _warned(run("set", *flags, "--concern", "demo", "demo.model", str(tmp / "scratch" / "d")))
    assert (reg / "demo.local.toml").exists() is not bool(flags)


def test_an_error_in_the_note_never_fails_the_caller(monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("_machine_local_under_test", _IMPL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def boom(*args):
        raise RuntimeError("x")

    monkeypatch.setattr(module, "_scratch_data_key_note", boom)

    assert module._print_scratch_data_key_note("r", "demo.model", "scratch/x") is None
    assert capsys.readouterr().err == ""
