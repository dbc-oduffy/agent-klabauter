"""Tests for publish.py's per-check file-open counter and the `--no-delta` cold plan."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401
from coordinator_core.testing import git_setup

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_check_io_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


def _counter(root: Path):
    counter = publish._CheckIOCounter()
    counter.add_roots([root])
    return counter


def _line(counter, name: str) -> str:
    return next(line for line in counter.lines() if f"check={name} " in line)


def test_read_under_root_counts_once_with_its_size(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"x" * 7)
    counter = _counter(tmp_path)
    with counter.measure("chk"):
        (tmp_path / "a.txt").read_bytes()
    assert _line(counter, "chk") == "check_io: check=chk opens=1 bytes=7 spawns=0"
    assert counter.lines()[-1] == "check_io: check=total opens=1 bytes=7 spawns=0"


def test_write_read_elsewhere_and_read_while_inactive_do_not_count(tmp_path: Path) -> None:
    root = tmp_path / "root"
    other = tmp_path / "other"
    root.mkdir()
    other.mkdir()
    (root / "a.txt").write_bytes(b"abc")
    (other / "b.txt").write_bytes(b"abcd")
    counter = _counter(root)
    (root / "a.txt").read_bytes()
    with counter.measure("chk"):
        (root / "new.txt").write_bytes(b"zz")
        (other / "b.txt").read_bytes()
    (root / "a.txt").read_bytes()
    assert _line(counter, "chk") == "check_io: check=chk opens=0 bytes=0 spawns=0"


def test_spawn_counts_and_repeated_check_name_adds_up(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"12")
    counter = _counter(tmp_path)
    with counter.measure("chk"):
        subprocess.run([sys.executable, "-c", "pass"], check=True)
    with counter.measure("chk"):
        (tmp_path / "a.txt").read_bytes()
    assert _line(counter, "chk") == "check_io: check=chk opens=1 bytes=2 spawns=1"


def test_hook_tolerates_descriptor_missing_file_and_bytes_path_without_raising(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"12345")
    counter = _counter(tmp_path)
    with counter.measure("chk"):
        counter._hook("open", (3, None, os.O_RDONLY))
        counter._hook("open", (str(tmp_path / "gone.txt"), "rb", 0))
        counter._hook("open", (str(tmp_path), "rb", 0))
        counter._hook("open", (object(), "rb", 0))
        counter._hook("open", (os.fsencode(tmp_path / "a.txt"), "rb", 0))
        counter._hook("open", ())
    assert _line(counter, "chk") == "check_io: check=chk opens=1 bytes=5 spawns=0"


def test_hook_does_nothing_but_test_a_flag_while_inactive(tmp_path: Path) -> None:
    counter = _counter(tmp_path)
    counter._hook("open", (object(), "rb", 0))
    counter._hook("subprocess.Popen", ())
    assert counter.lines() == ["check_io: check=total opens=0 bytes=0 spawns=0"]


def test_gate_stderr_capture_counts_under_the_gate_name(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"xyz")
    publish._check_io_begin([tmp_path])
    with publish._gate_stderr_capture({}, "private name gate"):
        (tmp_path / "a.txt").read_bytes()
    assert "check_io: check=private_name_gate opens=1 bytes=3 spawns=0" in publish._CHECK_IO.lines()


def _git(*args, cwd):
    return git_setup.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True).stdout.strip()


def _plan(tmp_path: Path, *, no_delta: bool):
    source = tmp_path / "source"
    init_repo_from_template(source, config={"user.email": "t@example.com", "user.name": "T"})
    (source / "f.txt").write_text("v1", encoding="utf-8")
    _git("add", "-A", cwd=source)
    _git("commit", "-q", "-m", "v1", cwd=source)
    target = publish.ResolvedTarget(name="sample", mode="mirror", source_dir=source, dest_dir=tmp_path / "dest")
    return publish._plan_round_for_root(
        tmp_path / "dest",
        [target],
        full_sweep=False,
        signature="sig",
        round_pinned_shas={},
        publish_sync_module=object(),
        no_delta=no_delta,
    )


def test_no_delta_gives_a_cold_plan_that_is_not_a_full_sweep(tmp_path: Path) -> None:
    plan = _plan(tmp_path, no_delta=True)
    assert plan.warm is None
    assert (plan.cold.code, plan.cold.detail) == ("requested", "--no-delta")
    assert plan.head


def test_without_no_delta_the_plan_is_not_the_requested_cold_reason(tmp_path: Path) -> None:
    plan = _plan(tmp_path, no_delta=False)
    assert plan.cold is None or plan.cold.detail != "--no-delta"


def test_no_delta_flag_parses_to_delta_false() -> None:
    parser = publish.build_arg_parser()
    assert parser.parse_args(["--no-delta"]).delta is False
    assert parser.parse_args([]).delta is True
