"""A round whose commit cannot be pinned refuses at each publisher door with a named error; no
working-tree publisher code runs. Drives the real door files in subprocesses against tmp_path trees."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup

from ._git_template import copy_repo, template_repo

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

_BIN = Path(__file__).resolve().parents[1]
_SHA = "a" * 40


def _git(cwd: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=str(cwd), check=True, capture_output=True, **no_console_creationflags(),
    )


_SENTINEL_PUBLISH = (
    "from pathlib import Path\n"
    "Path(__file__).resolve().parents[2].joinpath({name!r}).write_text('ran')\n"
)


def _build_door_tree(root: Path, *, commit: bool, loader: bool) -> None:
    bin_dir = root / "coordinator" / "bin"
    (bin_dir / "lib").mkdir(parents=True)
    (bin_dir / "coordinator-publish.py").write_bytes((_BIN / "coordinator-publish.py").read_bytes())
    if loader:
        (bin_dir / "lib" / "pinned_source.py").write_bytes((_BIN / "lib" / "pinned_source.py").read_bytes())
    (bin_dir / "publish.py").write_text(_SENTINEL_PUBLISH.format(name="PINNED_PUBLISH_RAN"), encoding="utf-8")
    _git(root, "init", "-q")
    if commit:
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "seed")
    (bin_dir / "publish.py").write_text(_SENTINEL_PUBLISH.format(name="LIVE_PUBLISH_RAN"), encoding="utf-8")


def _door_tree(tmp_path_factory, root: Path, *, commit: bool, loader: bool = False) -> Path:
    """A copy of the session door tree: real coordinator-publish.py, a sentinel publish.py whose
    working-tree bytes differ from the committed ones."""
    key = f"door-refusal:commit={commit}:loader={loader}"
    template = template_repo(tmp_path_factory, key, lambda p: _build_door_tree(p, commit=commit, loader=loader))
    copy_repo(template, root)
    return root / "coordinator" / "bin" / "coordinator-publish.py"


def _ran(root: Path) -> list[str]:
    return sorted(p.name for p in root.glob("*_PUBLISH_RAN"))


def _run_door(door: Path, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(door), *args], cwd=str(cwd), capture_output=True, text=True, timeout=60,
        **no_console_creationflags(),
    )


def test_coordinator_publish_refuses_when_no_commit_holds_the_loader(tmp_path: Path, tmp_path_factory) -> None:
    door = _door_tree(tmp_path_factory, tmp_path / "tree", commit=True)
    proc = _run_door(door, door.parents[2])
    assert proc.returncode != 0, proc.stdout
    assert "coordinator-publish: refused -- pinned source failed:" in proc.stderr
    assert "cannot load pinned_source" in proc.stderr and "nothing ran from the working tree" in proc.stderr
    assert _ran(door.parents[2]) == []


def test_coordinator_publish_refuses_when_the_round_commit_does_not_resolve(
    tmp_path: Path, tmp_path_factory
) -> None:
    door = _door_tree(tmp_path_factory, tmp_path / "tree", commit=False, loader=True)
    proc = _run_door(door, door.parents[2])
    assert proc.returncode != 0, proc.stdout
    assert "coordinator-publish: refused -- pinned source failed:" in proc.stderr
    assert "does not resolve to a commit" in proc.stderr
    assert _ran(door.parents[2]) == []


def test_coordinator_publish_refuses_an_unresolvable_explicit_commit(tmp_path: Path, tmp_path_factory) -> None:
    door = _door_tree(tmp_path_factory, tmp_path / "tree", commit=True, loader=True)
    proc = _run_door(door, door.parents[2], "klabauter", "--commit", _SHA)
    assert proc.returncode != 0, proc.stdout
    assert "coordinator-publish: refused -- pinned source failed:" in proc.stderr
    assert _ran(door.parents[2]) == []


def _build_bare(path: Path) -> None:
    _git(path, "init", "-q", "--bare", "origin.git")


def test_the_door_hands_off_pinned_without_pushing_the_source_commit(tmp_path: Path, tmp_path_factory) -> None:
    """The source-commit push lives in publish.py (test_publish_pushes_source_commit_ref); the door only hands off."""
    door = _door_tree(tmp_path_factory, tmp_path / "tree", commit=True, loader=True)
    root = door.parents[2]
    bare = copy_repo(template_repo(tmp_path_factory, "door-refusal:bare-origin", _build_bare), tmp_path) / "origin.git"
    with (root / ".git" / "config").open("a", encoding="utf-8") as cfg:
        cfg.write(f'[remote "origin"]\n\turl = {bare.as_posix()}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n')
    proc = _run_door(door, root, "klabauter", "--allow-source-rollback")
    assert proc.returncode == 0, proc.stderr
    refs = subprocess.run(
        ["git", "-C", str(bare), "for-each-ref", "--format=%(refname)"], capture_output=True, text=True,
        check=True, **no_console_creationflags(),
    ).stdout
    assert "refs/heads/publish/" not in refs
    assert _ran(root) == ["PINNED_PUBLISH_RAN"]


_LOAD = textwrap.dedent(
    """
    import importlib.util, sys
    from pathlib import Path
    bin_dir = Path(sys.argv[1])
    sys.path[:0] = [str(bin_dir), str(bin_dir.parents[1])]
    spec = importlib.util.spec_from_file_location("door_under_test", bin_dir / sys.argv[2])
    mod = importlib.util.module_from_spec(spec)
    sys.modules["door_under_test"] = mod
    spec.loader.exec_module(mod)

    def _fail(*a, **k):
        raise RuntimeError("injected pin failure")

    def _ran(*a, **k):
        raise AssertionError("working-tree publisher code ran after a pin failure")

    mod._pinned_source_for = _fail
    mod._bootstrap_engine = _ran
    """
)

_PUBLISH_DOOR = _LOAD + textwrap.dedent(
    """
    mod._resolve_round_commit = lambda root, ref: "a" * 40
    mod._BOOTSTRAP_DONE = False
    sys.exit(mod._main(["--dry-run"]))
    """
)

_PERCOLATE_DOOR = _LOAD + textwrap.dedent(
    """
    mod._resolve_clone_sha = lambda root, ref: "a" * 40
    sys.exit(mod.main(["--no-publish", "somewhere"]))
    """
)


@pytest.mark.parametrize(
    ("entry", "driver", "refusal"),
    [
        ("publish.py", _PUBLISH_DOOR, "publish: refused -- pinned source failed:"),
        ("percolate-round.py", _PERCOLATE_DOOR, "percolate-round: refused, nothing staged: pinned source failed:"),
    ],
)
def test_real_doors_refuse_and_run_no_working_tree_code(
    tmp_path: Path, entry: str, driver: str, refusal: str
) -> None:
    script = tmp_path / "drive_door.py"
    script.write_text(driver, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(script), str(_BIN), entry], capture_output=True, text=True, timeout=120,
        **no_console_creationflags(),
    )
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert refusal in proc.stderr, proc.stderr
    assert "injected pin failure" in proc.stderr
    assert "ran after a pin failure" not in proc.stderr
