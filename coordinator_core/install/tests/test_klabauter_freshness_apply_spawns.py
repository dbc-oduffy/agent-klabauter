"""Apply-path tests for klabauter freshness over tmp_path bare-origin + clone git fixtures."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.install import klabauter_freshness as kf
from coordinator_core.testing import git_setup
from coordinator_core.install import klabauter_freshness_apply as apply

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def _g(cwd, *args):
    out = git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, env={**os.environ, **_ENV},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return out.stdout.strip()


def _commit(repo: Path, rel: str, text: str) -> str:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _g(repo, "add", rel)
    _g(repo, "commit", "-q", "-m", f"edit {rel}")
    return _g(repo, "rev-parse", "HEAD")


@pytest.fixture
def world(tmp_path):
    origin = tmp_path / "origin.git"
    _g(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    _g(tmp_path, "clone", "-q", str(origin), str(seed))
    _g(seed, "checkout", "-q", "-b", "main")
    _commit(seed, "README.md", "one\n")
    _commit(seed, "coordinator/bin/unimatrix-relay.py", "v1\n")
    _g(seed, "push", "-q", "-u", "origin", "main")
    box = tmp_path / "box"
    _g(tmp_path, "clone", "-q", str(origin), str(box))
    home = tmp_path / "home"
    home.mkdir()
    return {"seed": seed, "box": box, "home": home}


class _Spy:
    def __init__(self):
        self.calls = []

    def runner(self, name):
        def run(checkout, home, engine_root):
            self.calls.append(name)

        return run

    @property
    def table(self):
        return {n: self.runner(n) for n in (kf.INSTALLER_UNIMATRIX, kf.INSTALLER_BIN_SHIMS, kf.INSTALLER_CURRENCY_CACHE)}


def _run(world, spy, live=0, **kw):
    return apply.apply_freshness(
        world["box"],
        world["home"],
        hostname="boxy",
        live_runs=lambda: live,
        installers=spy.table,
        **kw,
    )


def _push_unimatrix_change(world):
    sha = _commit(world["seed"], "coordinator/bin/unimatrix-relay.py", "v2\n")
    _g(world["seed"], "push", "-q", "origin", "main")
    return sha


def test_ac1_behind_clean_fast_forwards_and_runs_mapped_installers(world):
    tip = _push_unimatrix_change(world)
    spy = _Spy()
    res = _run(world, spy)
    assert res.action == kf.ACTION_FAST_FORWARD
    assert res.moved and res.local_sha == tip
    assert _g(world["box"], "rev-parse", "HEAD") == tip
    assert res.changed_paths == ["coordinator/bin/unimatrix-relay.py"]
    assert spy.calls == [kf.INSTALLER_UNIMATRIX, kf.INSTALLER_CURRENCY_CACHE]


def test_ac1_unrelated_change_still_runs_the_forced_unimatrix_refresh(world):
    _commit(world["seed"], "docs/note.md", "x\n")
    _g(world["seed"], "push", "-q", "origin", "main")
    spy = _Spy()
    res = _run(world, spy)
    assert res.moved
    assert spy.calls == [kf.INSTALLER_UNIMATRIX]


def test_ac2_live_run_defers_without_moving_ref(world):
    _push_unimatrix_change(world)
    before = _g(world["box"], "rev-parse", "HEAD")
    spy = _Spy()
    res = _run(world, spy, live=1)
    assert res.action == kf.ACTION_DEFERRED_LIVE_RUN
    assert not res.moved
    assert _g(world["box"], "rev-parse", "HEAD") == before
    assert spy.calls == []


def test_ac3_dirty_tree_surfaces_once_without_moving(world):
    tip = _push_unimatrix_change(world)
    before = _g(world["box"], "rev-parse", "HEAD")
    (world["box"] / "README.md").write_text("local edit\n", encoding="utf-8")
    spy = _Spy()
    first = _run(world, spy)
    assert first.action == kf.ACTION_SURFACE_DIRTY
    assert first.surfaced and not first.moved
    assert _g(world["box"], "rev-parse", "HEAD") == before
    assert read_key(world) == kf.SurfacedKey("boxy", before, tip, kf.STATE_DIRTY)
    second = _run(world, spy)
    assert second.action == kf.ACTION_SURFACE_DIRTY
    assert not second.surfaced


def test_ac3_diverged_tree_surfaces_once_without_moving(world):
    tip = _push_unimatrix_change(world)
    local = _commit(world["box"], "local.txt", "mine\n")
    spy = _Spy()
    first = _run(world, spy)
    assert first.action == kf.ACTION_SURFACE_DIVERGED
    assert first.surfaced and not first.moved
    assert _g(world["box"], "rev-parse", "HEAD") == local
    assert read_key(world) == kf.SurfacedKey("boxy", local, tip, kf.STATE_DIVERGED)
    assert not _run(world, spy).surfaced


def test_surface_record_cleared_when_tree_recovers(world):
    _push_unimatrix_change(world)
    readme = world["box"] / "README.md"
    readme.write_text("local edit\n", encoding="utf-8")
    spy = _Spy()
    assert _run(world, spy).surfaced
    _g(world["box"], "checkout", "--", "README.md")
    assert _run(world, spy).action == kf.ACTION_FAST_FORWARD
    assert apply.read_record(world["home"]) is None


def _stale_copy_box(world):
    """A current checkout whose installed unimatrix-relay.py differs from its source."""
    box, home = world["box"], world["home"]
    for name in ("unimatrix-bridge.py", "unimatrix-relay.py"):
        _commit(box, f"coordinator/bin/{name}", f"src {name}\n")
    _g(box, "push", "-q", "origin", "main")
    installer = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "unimatrix-install.py"
    (box / "coordinator" / "bin" / "unimatrix-install.py").write_text(
        installer.read_text(encoding="utf-8"), encoding="utf-8"
    )
    # unimatrix-install.py imports its `_unimatrix` package at module exec
    # (line ~1700: `from _unimatrix.install_toml import …`), so the fake
    # checkout must carry it too — without it `_load_unimatrix_installer`
    # raises ModuleNotFoundError and `unimatrix_stale` fails open to (),
    # so the stale copy is never detected and no installer ever runs.
    for src in (installer.parent / "_unimatrix").iterdir():
        if src.is_file() and src.suffix == ".py":
            (box / "coordinator" / "bin" / "_unimatrix").mkdir(exist_ok=True)
            shutil.copyfile(src, box / "coordinator" / "bin" / "_unimatrix" / src.name)
    dest = home / apply.UNIMATRIX_DEST_DIRNAME
    dest.mkdir()
    (dest / "unimatrix-relay.py").write_text("stale\n", encoding="utf-8")
    return box, home


def test_ac6_current_checkout_with_stale_installed_copy_reinstalls_without_ref_move(world):
    box, home = _stale_copy_box(world)
    before = _g(box, "rev-parse", "HEAD")
    calls = []
    res = apply.apply_freshness(
        box,
        home,
        hostname="boxy",
        live_runs=lambda: 0,
        installers={kf.INSTALLER_UNIMATRIX: lambda *a: calls.append("u")},
    )
    assert res.action == kf.ACTION_CURRENT and not res.moved
    assert _g(box, "rev-parse", "HEAD") == before
    assert "unimatrix-relay.py" in res.stale_installs
    assert calls == ["u"]


def test_stale_installs_reports_what_remains_after_the_installer(world):
    """A copy the installer refreshed is not reported stale; the trigger shows in installers_run."""
    box, home = _stale_copy_box(world)

    def copy_in(checkout, settings_home, _engine_root):
        src = Path(checkout) / "coordinator" / "bin" / "unimatrix-relay.py"
        (Path(settings_home) / apply.UNIMATRIX_DEST_DIRNAME / "unimatrix-relay.py").write_bytes(src.read_bytes())

    res = apply.apply_freshness(
        box, home, hostname="boxy", live_runs=lambda: 0, installers={kf.INSTALLER_UNIMATRIX: copy_in}
    )
    assert res.installers_run == [kf.INSTALLER_UNIMATRIX]
    assert "unimatrix-relay.py" not in res.stale_installs


def test_stale_copy_not_reinstalled_during_live_run_deferral(world):
    _push_unimatrix_change(world)
    spy = _Spy()
    res = _run(world, spy, live=2)
    assert res.stale_installs == [] and spy.calls == []


def _default_predicate_run(world, monkeypatch, in_flight):
    seen = []

    def fake(root):
        seen.append(root)
        return in_flight

    monkeypatch.setattr(apply, "engine_leg_in_flight", fake)
    _push_unimatrix_change(world)
    res = apply.apply_freshness(
        world["box"], world["home"], hostname="boxy", installers=_Spy().table
    )
    assert seen == [world["box"]]
    return res


def test_default_gate_fast_forwards_when_no_engine_leg_in_flight(world, monkeypatch):
    res = _default_predicate_run(world, monkeypatch, 0)
    assert res.action == kf.ACTION_FAST_FORWARD and res.moved


def test_default_gate_defers_when_engine_leg_in_flight(world, monkeypatch):
    res = _default_predicate_run(world, monkeypatch, 1)
    assert res.action == kf.ACTION_DEFERRED_LIVE_RUN and not res.moved


def test_fetch_failure_is_reported_and_probe_still_runs(world):
    _g(world["box"], "remote", "set-url", "origin", str(world["box"].parent / "missing.git"))
    res = _run(world, _Spy())
    assert res.fetch_error
    assert res.action == kf.ACTION_CURRENT


def read_key(world):
    return kf.key_from_record(apply.read_record(world["home"]))
