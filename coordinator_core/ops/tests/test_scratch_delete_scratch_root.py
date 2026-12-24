"""scratch.delete's scratch_root_paths mode: a clone root strictly inside paths.scratch_root is deleted."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import machine_resolver
from coordinator_core.testing import git_setup
from coordinator_core.ops import scratch_delete
from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    root = tmp_path / "scratch-root"
    root.mkdir()
    live = tmp_path / "live-repo"
    (live / ".git").mkdir(parents=True)
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: str(root) if key == "paths.scratch_root" else None
    )
    monkeypatch.setattr(machine_resolver, "merged_flat_registry", lambda: {"repos.live": str(live)})
    return root, live, tmp_path


def _clone(path: Path) -> Path:
    (path / ".git" / "objects" / "pack").mkdir(parents=True)
    pack = path / ".git" / "objects" / "pack" / "p.pack"
    pack.write_bytes(b"x")
    os.chmod(pack, stat.S_IREAD)
    (path / "f.txt").write_text("x")
    return path


def _call(paths):
    return scratch_delete._handler({"scratch_root_paths": [str(p) for p in paths]})


def _link(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            raise
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def test_clone_root_under_scratch_root_deleted_with_readonly_pack(env) -> None:
    root, _, _ = env
    clone = _clone(root / "lin" / "redchk")
    res = _call([clone])
    assert res["deleted"] == [str(clone)] and not res["refused"]
    assert not clone.exists()
    assert (root / "lin").is_dir()
    assert [p.name for p in (root / "lin").iterdir()] == []


def test_absent_path_reported_not_refused(env) -> None:
    root, _, _ = env
    res = _call([root / "nope"])
    assert res["absent"] == [str(root / "nope")] and not res["refused"]


def test_scratch_root_itself_refused(env) -> None:
    root, _, _ = env
    res = _call([root])
    assert res["deleted"] == [] and "scratch_root itself" in res["refused"][0]["reason"]
    assert root.is_dir()


def test_outside_scratch_root_refused(env) -> None:
    _, _, tmp = env
    other = _clone(tmp / "elsewhere" / "clone")
    res = _call([other])
    assert res["deleted"] == [] and res["refused"] and other.exists()


def test_link_escaping_scratch_root_refused(env) -> None:
    root, _, tmp = env
    outside = _clone(tmp / "outside" / "clone")
    _link(root / "lnk", tmp / "outside")
    via_parent = _call([root / "lnk" / "clone"])
    assert via_parent["deleted"] == [] and via_parent["refused"]
    final = _call([root / "lnk"])
    assert final["deleted"] == [] and final["refused"]
    assert (outside / "f.txt").exists()


def test_live_registered_repo_refused(env) -> None:
    root, live, _ = env
    assert _call([live])["deleted"] == []
    assert (live / ".git").is_dir()


def test_registered_repo_inside_scratch_root_refused(env, monkeypatch) -> None:
    root, _, _ = env
    inner = _clone(root / "proj" / "registered")
    monkeypatch.setattr(machine_resolver, "merged_flat_registry", lambda: {"repos.inner": str(inner)})
    for p in (inner, inner / "sub", root / "proj"):
        res = _call([p])
        assert res["deleted"] == [] and res["refused"], p
    assert inner.exists()


def test_unset_scratch_root_refuses_all(env, monkeypatch) -> None:
    root, _, _ = env
    clone = _clone(root / "c")
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: None)
    assert _call([clone])["deleted"] == [] and clone.exists()


def test_guard_denial_names_scratch_delete_route(env, monkeypatch) -> None:
    from coordinator_core.bash_guards import _dc_rm

    root, _, tmp = env
    clone = root / "lin" / "redchk"
    outside = tmp / "outside2" / "clone"
    for repo in (clone, outside):
        repo.mkdir(parents=True)
        init_repo_from_template(repo)
        git_setup.run(
            ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "c"],
            check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    monkeypatch.setattr(_dc_rm, "_resolves_under_repo_scratch", lambda resolved: False)

    def run(target):
        return _dc_rm.check_destructive_rm(f"rm -rf {Path(target).as_posix()}", "s-route")

    under = str(run(clone))
    assert "ROOT of a git repository" in under and "scratch.delete" in under and "scratch_root_paths" in under
    away = str(run(outside))
    assert "ROOT of a git repository" in away and "scratch.delete" not in away
    assert "move it under <repo>/scratch" in away
