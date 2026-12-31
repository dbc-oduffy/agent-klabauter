
from __future__ import annotations

import os
import stat
import subprocess
import sys

from pathlib import Path

import pytest

from coordinator_core.install import door_install_posix_build as posix_install
from coordinator_core.warm.door import build_posix
from coordinator_core.win_portability import is_executable, no_console_creationflags


_REPO_ROOT = Path(__file__).resolve().parents[3]

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="door_install_posix_build is POSIX-only"),
    pytest.mark.complete,
]


def _stamp_engine_root(root):
    stamp_dir = root / "coordinator_core"
    stamp_dir.mkdir(parents=True, exist_ok=True)
    (stamp_dir / "_engine_stamp").write_text("sha:deadbeef\n", encoding="utf-8")


def test_has_posix_compiler_matches_find_compiler(monkeypatch):
    try:
        build_posix._find_compiler(None)
        expect_hit = True
    except SystemExit:
        expect_hit = False
    assert posix_install.has_posix_compiler() is expect_hit


def test_has_posix_compiler_false_when_find_compiler_raises(monkeypatch):
    def _raise(requested):
        raise SystemExit("no compiler found")

    monkeypatch.setattr(build_posix, "_find_compiler", _raise)
    assert posix_install.has_posix_compiler() is False


def test_build_or_advise_returns_advisory_on_toolchain_miss(tmp_path, monkeypatch):
    def _raise(requested):
        raise SystemExit("no compiler found")

    monkeypatch.setattr(build_posix, "_find_compiler", _raise)

    engine_root = tmp_path / "engine"
    _stamp_engine_root(engine_root)

    result = posix_install.build_or_advise(engine_root)

    assert result.built is False
    assert result.output is None
    assert result.advisory is not None
    assert "python3 " in result.advisory
    assert "coordinator:" not in result.advisory


def test_build_or_advise_advisory_command_actually_runs(tmp_path, monkeypatch):
    def _raise(requested):
        raise SystemExit("no compiler found")

    monkeypatch.setattr(build_posix, "_find_compiler", _raise)

    engine_root = tmp_path / "engine"
    _stamp_engine_root(engine_root)

    result = posix_install.build_or_advise(engine_root)

    assert str(engine_root.resolve()) in result.advisory

    marker = "build it later with: "
    assert marker in result.advisory
    command = result.advisory.split(marker, 1)[1].strip()
    tokens = command.split()

    # Leading `KEY=VALUE` tokens are shell env assignments, not argv. The
    # advisory carries `PYTHONPATH=<engine root>` because the module route
    # alone is not enough: a bare `python3 -m coordinator_core.warm.door.
    # build_posix` dies on `ModuleNotFoundError: No module named
    # 'coordinator_core'` unless the engine root is importable, and an operator
    # reading this advisory is by definition not sitting inside the engine tree.
    #
    # Honouring the prefix here rather than asserting it away is the point. This
    # test's whole job is "the command AS WRITTEN runs", and the previous
    # version modelled a command as bare argv -- so it asserted `argv[0] ==
    # "python3"`, could not express an env prefix, and went red the moment the
    # advisory was fixed to actually work. A test that cannot represent the
    # correct answer will keep reporting the fix as the failure.
    env_prefix: "dict[str, str]" = {}
    while tokens and "=" in tokens[0] and not tokens[0].startswith("-"):
        key, _, value = tokens[0].partition("=")
        env_prefix[key] = value
        tokens = tokens[1:]

    argv = tokens
    assert argv[0] == "python3"
    assert env_prefix.get("PYTHONPATH") == str(engine_root.resolve()), (
        "the advisory must make the engine root importable, or the module route "
        f"it names cannot resolve: {command}"
    )

    assert ".py" not in command, f"advisory must not name a file path: {command}"
    assert argv[1:3] == ["-m", "coordinator_core.warm.door.build_posix"], argv
    argv[0] = sys.executable

    completed = subprocess.run(
        [*argv[:-1], "--help"],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(tmp_path),
        # Run the command's own SHAPE -- `PYTHONPATH=<root> python3 -m ...` --
        # rather than a bare argv, because running it without the prefix is what
        # the operator never does and what let this check pass on a command that
        # could not work.
        #
        # The PYTHONPATH value is swapped to the real engine root for the
        # execution leg only. `engine_root` above is a stamped tmp_path skeleton
        # with no `coordinator_core/warm/` in it, so the advisory's literal value
        # is right for the assertion (it must name the root it was given) and
        # useless for actually importing the module. The two legs check
        # different things: the assertion above proves the advisory names the
        # right root, this proves the command FORM resolves when the root is
        # genuine. `cwd=tmp_path` keeps the repo from being importable by
        # accident, so PYTHONPATH is the only thing that can resolve it.
        env={
            **os.environ,
            **env_prefix,
            "PYTHONPATH": str(_REPO_ROOT),
        },
        **no_console_creationflags(),
    )
    assert completed.returncode == 0, (
        "the advisory names a command that does not run:\n"
        f"  command: {command}\n"
        f"  stderr:  {completed.stderr}"
    )
    assert "engine_root" in completed.stdout


def test_build_or_advise_builds_when_toolchain_present(tmp_path):
    if not posix_install.has_posix_compiler():
        pytest.skip("no C compiler on PATH in this environment")

    engine_root = tmp_path / "engine"
    _stamp_engine_root(engine_root)
    output = tmp_path / "door-out"

    result = posix_install.build_or_advise(engine_root, output=output)

    assert result.built is True
    assert result.advisory is None
    assert result.output == output
    assert output.exists()


def test_build_or_advise_output_is_executable_under_restrictive_umask(tmp_path):
    if not posix_install.has_posix_compiler():
        pytest.skip("no C compiler on PATH in this environment")

    engine_root = tmp_path / "engine"
    _stamp_engine_root(engine_root)
    output = tmp_path / "door-out"

    old_umask = os.umask(0o177)
    try:
        result = posix_install.build_or_advise(engine_root, output=output)
    finally:
        os.umask(old_umask)

    assert result.built is True
    mode = stat.S_IMODE(output.stat().st_mode)
    assert mode & stat.S_IXUSR, f"expected owner-exec bit set, got {oct(mode)}"


def test_build_or_advise_refuses_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    engine_root = tmp_path / "engine"
    _stamp_engine_root(engine_root)

    with pytest.raises(SystemExit):
        posix_install.build_or_advise(engine_root)


def test_the_launcher_in_place_stays_whole_until_the_new_one_is_ready(tmp_path):
    root, output, compiler = tmp_path / "engine", tmp_path / "bin" / "door", tmp_path / "cc"
    _stamp_engine_root(root)
    output.parent.mkdir()
    output.write_text("old", encoding="utf-8")
    output.chmod(0o755)
    compiler.write_text(
        f'#!/bin/sh\n[ -x "{output}" ] || exit 9\nwhile [ "$1" != -o ]; do shift; done\n'
        'echo new > "$2"; chmod 755 "$2"\n', encoding="utf-8")
    compiler.chmod(0o755)
    build_posix.build(root, output=output, compiler=str(compiler))
    assert output.read_text(encoding="utf-8") == "new\n" and is_executable(output)
    compiler.write_text('#!/bin/sh\nexit 1\n', encoding="utf-8")
    with pytest.raises(SystemExit, match="compile failed"):
        build_posix.build(root, output=output, compiler=str(compiler))
    assert output.read_text(encoding="utf-8") == "new\n"
    assert not list(output.parent.glob(".door-build-*"))
