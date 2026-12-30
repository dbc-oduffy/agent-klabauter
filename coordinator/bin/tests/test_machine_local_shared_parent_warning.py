"""`machine-local set` of a documented root proposes one parent on stderr and never refuses for it."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

_IMPL = Path(__file__).resolve().parents[2] / "templates" / "bin" / "_machine_local.py"
_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@pytest.fixture
def box(tmp_path):
    reg = tmp_path / "reg"
    reg.mkdir()
    env = dict(os.environ, MACHINE_LOCAL_REGISTRY_DIR=str(reg))

    def run(*argv):
        return subprocess.run(
            [sys.executable, str(_IMPL), *argv],
            env=env, capture_output=True, text=True, timeout=60, creationflags=_NO_CONSOLE,
        )

    return run, reg, tmp_path


def _set(run, key, path):
    proc = run("set", key, str(path))
    assert proc.returncode == 0, proc.stderr
    return proc


def test_a_root_under_another_parent_is_written_and_proposed_elsewhere(box):
    run, reg, tmp = box
    _set(run, "paths.scratch_root", tmp / "one" / "scratch")

    proc = _set(run, "paths.build_root", tmp / "two" / "builds")

    assert str(tmp / "one" / "builds") in proc.stderr
    assert 'machine-local set paths.build_root "%s"' % (tmp / 'one' / 'builds') in proc.stderr
    assert proc.stdout.startswith("machine-local: added 'paths.build_root'")
    assert str(tmp / "two" / "builds") in (reg / "registry.local.toml").read_text(encoding="utf-8")


@pytest.mark.parametrize("key, leaf", [("paths.durable_root", "durable"), ("paths.scratch_root", "scratch"),
                                       ("paths.tools_root", "tools")])
def test_the_proposed_leaf_matches_the_key(box, key, leaf):
    run, _, tmp = box
    _set(run, "paths.build_root", tmp / "one" / "builds")

    assert str(tmp / "one" / leaf) in _set(run, key, tmp / "two" / "x").stderr


def test_matching_parents_are_silent(box):
    run, _, tmp = box
    _set(run, "paths.scratch_root", tmp / "one" / "scratch")

    assert _set(run, "paths.build_root", tmp / "one" / "builds").stderr == ""


def test_disagreeing_others_follow_scratch(box):
    run, _, tmp = box
    _set(run, "paths.scratch_root", tmp / "s" / "scratch")
    _set(run, "paths.build_root", tmp / "b" / "builds")

    assert str(tmp / "s" / "durable") in _set(run, "paths.durable_root", tmp / "b" / "durable").stderr
    assert _set(run, "paths.durable_root", tmp / "s" / "durable").stderr == ""


def test_without_scratch_the_build_parent_is_proposed(box):
    run, _, tmp = box
    _set(run, "paths.build_root", tmp / "b" / "builds")
    _set(run, "paths.durable_root", tmp / "d" / "durable")

    assert str(tmp / "b" / "scratch") in _set(run, "paths.scratch_root", tmp / "x" / "scratch").stderr


def test_with_no_other_root_the_given_parent_is_proposed_for_the_unset_ones(box):
    run, _, tmp = box

    proc = _set(run, "paths.scratch_root", tmp / "one" / "scratch")

    assert 'machine-local set paths.build_root "%s"' % (tmp / 'one' / 'builds') in proc.stderr
    assert 'machine-local set paths.durable_root "%s"' % (tmp / 'one' / 'durable') in proc.stderr
    assert 'machine-local set paths.tools_root "%s"' % (tmp / 'one' / 'tools') in proc.stderr


def test_a_key_reference_in_another_root_is_expanded_and_an_unresolvable_one_ignored(box):
    run, _, tmp = box
    _set(run, "paths.base", tmp / "one")
    _set(run, "paths.scratch_root", "${paths.base}/scratch")
    _set(run, "paths.durable_root", "${paths.nothing}/durable")

    assert str(tmp / "one" / "builds") in _set(run, "paths.build_root", tmp / "two" / "builds").stderr


def test_dry_run_warns_and_writes_nothing(box):
    run, reg, tmp = box
    _set(run, "paths.scratch_root", tmp / "one" / "scratch")
    before = (reg / "registry.local.toml").read_bytes()

    proc = run("set", "--dry-run", "paths.build_root", str(tmp / "two" / "builds"))

    assert proc.returncode == 0 and str(tmp / "one" / "builds") in proc.stderr
    assert (reg / "registry.local.toml").read_bytes() == before


def test_a_key_that_is_not_a_root_is_silent(box):
    run, _, tmp = box
    _set(run, "paths.scratch_root", tmp / "one" / "scratch")

    assert _set(run, "demo.dir", tmp / "two" / "demo").stderr == ""


def test_a_global_set_warns_too(box):
    run, reg, tmp = box
    _set(run, "paths.scratch_root", tmp / "one" / "scratch")

    proc = run("set", "--global", "paths.build_root", str(tmp / "two" / "builds"))

    assert proc.returncode == 0 and str(tmp / "one" / "builds") in proc.stderr
    assert (reg / "registry.toml").exists()


def _module():
    spec = importlib.util.spec_from_file_location("_machine_local_under_test", _IMPL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("scratch_volume, warned", [(1, True), (2, False), (None, False)])
def test_only_a_root_on_the_same_volume_is_compared(tmp_path, monkeypatch, scratch_volume, warned):
    module = _module()
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "registry.local.toml").write_text(
        f"\"paths.scratch_root\" = '{tmp_path / 'one' / 'scratch'}'\n"
        f"\"paths.durable_root\" = '{tmp_path / 'one' / 'durable'}'\n"
        f"\"paths.tools_root\" = '{tmp_path / 'one' / 'tools'}'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    monkeypatch.setattr(module, "_volume_id", lambda path: scratch_volume if "one" in Path(path).parts else 1)

    note = module._shared_parent_note(str(reg), "paths.build_root", str(tmp_path / "two" / "builds"))

    assert (note is not None) is warned


def test_an_error_in_the_note_never_fails_the_caller(monkeypatch, capsys):
    module = _module()

    def boom(*args):
        raise RuntimeError("x")

    monkeypatch.setattr(module, "_shared_parent_note", boom)

    assert module._print_shared_parent_note("r", "paths.build_root", "/v") is None
    assert capsys.readouterr().err == ""
