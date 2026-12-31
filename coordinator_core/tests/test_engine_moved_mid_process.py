"""Mid-process engine landing: a child holding module A must get EngineMoved, not a mixed-name ImportError."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "coordinator" / "lib"))

from percolate.diff_commit import DestWrite, land_diff  # noqa: E402
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process]

_REAL_UNIT = Path(__file__).resolve().parents[1]

_NO_CONSOLE = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}

_CHILD = textwrap.dedent(
    """
    import sys
    sys.path.insert(0, sys.argv[1])
    import coordinator_core.a
    print("ready", flush=True)
    sys.stdin.readline()
    try:
        import coordinator_core.b
    except BaseException as exc:
        print(type(exc).__name__ + ": " + str(exc), flush=True)
    else:
        print("imported", flush=True)
    """
)


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True, **_NO_CONSOLE
    )


def _engine(tmp_path: Path) -> Path:
    root = tmp_path / "engine"
    unit = root / "coordinator_core"
    unit.mkdir(parents=True)
    for name in ("__init__.py", "_engine_landing.py", "op_scopes.py"):
        (unit / name).write_bytes((_REAL_UNIT / name).read_bytes())
    (unit / "a.py").write_bytes(b"OLD_NAME = 1\n")
    (unit / "_engine_stamp").write_bytes(b"s0\n")
    _git(root, "init", "-q", "-b", "work/z")
    _git(root, "config", "user.email", "t@local")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


def test_import_after_a_round_lands_raises_engine_moved_not_a_mixed_name_error(tmp_path: Path) -> None:
    from coordinator_core import _engine_landing as landing

    root = _engine(tmp_path)
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", _CHILD, str(root)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        **_NO_CONSOLE,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        land_diff(
            root,
            [
                DestWrite("coordinator_core/a.py", b"OLD_NAME = 1\nNEW_NAME = 2\n", 0o100644),
                DestWrite("coordinator_core/b.py", b"from .a import NEW_NAME\n", 0o100644),
                DestWrite("coordinator_core/_engine_stamp", b"s1\n", 0o100644),
            ],
            [],
            "round",
            commit=True,
        )
        out, err = child.communicate("go\n", timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
    assert "cannot import name" not in out, out
    assert out.startswith(landing.EngineMoved.__name__), (out, err)
