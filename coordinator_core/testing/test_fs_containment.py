import subprocess
import os
from pathlib import Path

import pytest

from coordinator_core.testing import fs_containment as fc
from coordinator_core.testing import git_setup

pytestmark = pytest.mark.complete


@pytest.fixture(autouse=True)
def _isolate_redirect_state(monkeypatch):
    import tempfile

    monkeypatch.setattr(fc, "_REDIRECT", None)
    monkeypatch.setattr(fc, "_INDEX_GUARD", {})
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setattr(fc, "_short_run_temp_base", lambda: None)
    for key in fc._TEMP_ENV:
        monkeypatch.setenv(key, os.environ.get(key, ""))


def test_gain_in_watched_root_is_reported(tmp_path, monkeypatch):
    watched = tmp_path / "home"
    watched.mkdir()
    monkeypatch.setattr(fc, "_WATCHED", [watched])
    monkeypatch.setattr(fc, "_SANCTIONED", [tmp_path / "repo"])
    before = fc._snapshot()
    (watched / ".stray").mkdir()
    after = fc._snapshot()
    assert after[watched] - before[watched] == {".stray"}


def test_entry_leading_into_sanctioned_root_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(fc, "_SANCTIONED", [tmp_path / "X" / "repo"])
    assert fc._leads_into_sanctioned(tmp_path, "X")
    assert not fc._leads_into_sanctioned(tmp_path, "fake")


def test_configure_does_not_watch_a_root_inside_the_repo():
    repo = Path("/a/b/repo")
    assert fc._contains(repo, repo / "sub")
    assert not fc._contains(repo / "sub", repo)


def _watched_for(monkeypatch, tmp_path, repo):
    import tempfile

    temp = tmp_path / "Temp"
    temp.mkdir(exist_ok=True)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: repo))
    monkeypatch.setattr(fc, "_SANCTIONED", [])
    monkeypatch.setattr(fc, "_WATCHED", [])
    fc.pytest_configure(_Cfg(repo, basetemp=str(tmp_path / "bt")))
    return list(fc._WATCHED)


def test_clone_under_another_repos_scratch_does_not_watch_that_scratch(tmp_path, monkeypatch):
    live = tmp_path / "live"
    (live / ".git").mkdir(parents=True)
    clone = live / "scratch" / "gate" / "clone"
    clone.mkdir(parents=True)
    assert _watched_for(monkeypatch, tmp_path, clone) == []


def test_clone_directly_in_another_repos_scratch_is_not_watched(tmp_path, monkeypatch):
    live = tmp_path / "live"
    (live / ".git").mkdir(parents=True)
    clone = live / "scratch" / "clone"
    clone.mkdir(parents=True)
    assert _watched_for(monkeypatch, tmp_path, clone) == []


def test_clone_beside_a_repo_not_under_scratch_is_still_watched(tmp_path, monkeypatch):
    holder = tmp_path / "holder"
    (holder / ".git").mkdir(parents=True)
    clone = holder / "work" / "clone"
    clone.mkdir(parents=True)
    assert _watched_for(monkeypatch, tmp_path, clone) == [(holder / "work").resolve()]


def test_scratch_dir_outside_any_repo_is_still_watched(tmp_path, monkeypatch):
    clone = tmp_path / "scratch" / "clone"
    clone.mkdir(parents=True)
    assert _watched_for(monkeypatch, tmp_path, clone) == [(tmp_path / "scratch").resolve()]


def test_ambient_markers_match_only_their_own_shapes():
    import fnmatch

    def ambient(name):
        return any(fnmatch.fnmatchcase(name, p) for p in fc._AMBIENT)

    assert ambient(".claude.json.lock")
    assert ambient(".claude.json.tmp.72694.8fded9339c65")
    assert ambient(".coordinator-claude.publish-staging-bokbz9l0")
    assert ambient(".agent-klabauter-publish.stage-54060")
    assert ambient(".agent-klabauter-publish.old-54060")
    assert not ambient(".foo")
    assert not ambient(".foo.stage-")
    assert not ambient("fake")
    assert not ambient("guard-message-corpus-doctrine-surface-x")


def _attribution(monkeypatch, root, spawns=(), touched=()):
    monkeypatch.setitem(fc._TRACE, "spawns", [fc._spawn_record(e, a) for e, a in spawns])
    monkeypatch.setitem(fc._TRACE, "touched", {(os.path.normcase(str(root)), os.path.normcase(n)) for n in touched})


def test_a_spawn_that_names_nothing_does_not_charge_a_peers_entry(tmp_path, monkeypatch):
    spawn = ("subprocess.Popen", ("python", ["python", "-c", "pass"], str(tmp_path / "elsewhere"), {}))
    _attribution(monkeypatch, tmp_path, spawns=[spawn])
    assert not fc._own_process_gain(tmp_path, "status_before.txt")


def test_a_child_named_by_argv_or_run_in_the_root_is_charged(tmp_path, monkeypatch):
    by_argv = ("subprocess.Popen", ("python", ["python", "-c", "x", str(tmp_path / "out.txt")], None, {}))
    _attribution(monkeypatch, tmp_path, spawns=[by_argv])
    assert fc._own_process_gain(tmp_path, "out.txt")
    assert not fc._own_process_gain(tmp_path, "other.txt")
    by_cwd = ("subprocess.Popen", ("sh", ["sh", "-c", "x"], str(tmp_path), {}))
    _attribution(monkeypatch, tmp_path, spawns=[by_cwd])
    assert fc._own_process_gain(tmp_path, "anything.txt")


def test_this_process_touch_is_charged_without_any_spawn(tmp_path, monkeypatch):
    _attribution(monkeypatch, tmp_path, touched=["mine.txt"])
    assert fc._own_process_gain(tmp_path, "mine.txt")
    assert not fc._own_process_gain(tmp_path, "theirs.txt")


class _Opt:
    def __init__(self, basetemp=None):
        self.basetemp = basetemp


class _Cfg:
    def __init__(self, rootpath, basetemp=None, worker=False):
        self.rootpath = rootpath
        self.option = _Opt(basetemp)
        if worker:
            self.workerinput = {}


def _configure(monkeypatch, tmp_path, **kw):
    import tempfile

    temp = tmp_path / "Temp"
    temp.mkdir(exist_ok=True)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    monkeypatch.setattr(fc, "_SANCTIONED", [])
    monkeypatch.setattr(fc, "_WATCHED", [])
    repo = tmp_path / "myrepo"
    repo.mkdir(exist_ok=True)
    cfg = _Cfg(repo, **kw)
    fc.pytest_configure(cfg)
    return cfg, temp


def test_unset_basetemp_resolves_under_pytest_basetemp_root(tmp_path, monkeypatch):
    from coordinator_core import temp_layout

    cfg, temp = _configure(monkeypatch, tmp_path)
    base = Path(cfg.option.basetemp)
    assert base.parent == temp_layout.pytest_basetemp_root(tmp_path / "myrepo")
    assert base.parent.is_dir() and not base.exists()


def test_explicit_basetemp_is_respected(tmp_path, monkeypatch):
    cfg, _ = _configure(monkeypatch, tmp_path, basetemp="/explicit/x")
    assert cfg.option.basetemp == "/explicit/x"


@pytest.mark.parametrize("marker", ["dir", "file"])
def test_explicit_basetemp_inside_a_git_tree_is_a_usage_error(tmp_path, monkeypatch, marker):
    from coordinator_core import temp_layout

    work = tmp_path / "work"
    (work / "scratch").mkdir(parents=True)
    if marker == "dir":
        (work / ".git").mkdir()
    else:
        (work / ".git").write_text("gitdir: elsewhere\n")
    with pytest.raises(pytest.UsageError) as err:
        _configure(monkeypatch, tmp_path, basetemp=str(work / "scratch" / "x"))
    assert str(temp_layout.pytest_basetemp_root(tmp_path / "myrepo")) in str(err.value)


def test_both_in_repo_refusals_name_the_placed_pytest_root(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    placed = tmp_path / "placed-root" / "pytest"
    monkeypatch.setattr(fc, "_pytest_root", lambda rootpath: placed)
    (tmp_path / "work" / ".git").mkdir(parents=True)
    inside = str(tmp_path / "work" / "x")
    with pytest.raises(pytest.UsageError) as plugin_err:
        _configure(monkeypatch, tmp_path, basetemp=inside)
    assert f"use a dir under {placed}" in str(plugin_err.value)

    class _Factory:
        _basetemp = None
        _given_basetemp = inside

    with pytest.raises(pytest.UsageError) as factory_err:
        fc._refusing_getbasetemp(lambda self: "unreached")(_Factory())
    assert f"use a dir under {placed}" in str(factory_err.value)


def test_basetemp_under_the_placed_pytest_root_is_not_refused(tmp_path, monkeypatch):
    placed = tmp_path / "placed-root" / "pytest"
    monkeypatch.setattr(fc, "_pytest_root", lambda rootpath: placed)
    inside_placed = str(placed / "run-1")
    cfg, _ = _configure(monkeypatch, tmp_path, basetemp=inside_placed)
    assert cfg.option.basetemp == inside_placed

    class _Factory:
        _basetemp = None
        _given_basetemp = inside_placed

    assert fc._refusing_getbasetemp(lambda self: "ok")(_Factory()) == "ok"


def test_worker_basetemp_inside_a_git_tree_is_not_refused(tmp_path, monkeypatch):
    (tmp_path / "work" / ".git").mkdir(parents=True)
    cfg, _ = _configure(monkeypatch, tmp_path, basetemp=str(tmp_path / "work" / "w0"), worker=True)
    assert cfg.option.basetemp == str(tmp_path / "work" / "w0")


def test_xdist_worker_is_left_alone(tmp_path, monkeypatch):
    cfg, temp = _configure(monkeypatch, tmp_path, worker=True)
    assert cfg.option.basetemp is None
    assert not (temp / "coordinator").exists()


def test_bare_temp_top_level_is_no_longer_sanctioned(tmp_path, monkeypatch):
    _, temp = _configure(monkeypatch, tmp_path)
    assert fc._leads_into_sanctioned(temp, "coordinator")
    assert not fc._leads_into_sanctioned(temp, "stray-file")


class _Sess:
    def __init__(self, config):
        self.config = config


def _minted(monkeypatch, tmp_path, **kw):
    cfg, _ = _configure(monkeypatch, tmp_path, **kw)
    base = Path(cfg.option.basetemp)
    base.mkdir()
    (base / "f.txt").write_text("x")
    return cfg, base


@pytest.mark.parametrize("status", [0, 5])
def test_pass_and_no_tests_delete_the_minted_dir(tmp_path, monkeypatch, status):
    cfg, base = _minted(monkeypatch, tmp_path)
    fc.pytest_sessionfinish(_Sess(cfg), status)
    assert not base.exists()


def test_failing_run_is_kept_marked_and_capped_at_two(tmp_path, monkeypatch):
    import os

    cfg, base = _minted(monkeypatch, tmp_path)
    parent = base.parent
    for i in range(4):
        old = parent / f"{100 + i}-aaaaa{i}"
        old.mkdir()
        marker = old / fc._KEPT_MARKER
        marker.touch()
        os.utime(marker, (1000 + i, 1000 + i))
    unmarked = parent / "999-bbbbbb"
    unmarked.mkdir()
    fc.pytest_sessionfinish(_Sess(cfg), 1)
    assert (base / fc._KEPT_MARKER).is_file()
    assert unmarked.is_dir()
    marked = sorted(p.name for p in parent.iterdir() if (p / fc._KEPT_MARKER).exists())
    assert marked == sorted([base.name, "103-aaaaa3"])


def test_three_failing_sessions_leave_only_the_latest_and_previous(tmp_path, monkeypatch):
    kept_dirs = []
    for i in range(3):
        cfg, base = _minted(monkeypatch, tmp_path)
        fc.pytest_sessionfinish(_Sess(cfg), 1)
        marker = base / fc._KEPT_MARKER
        assert marker.is_file()
        os.utime(marker, (1000 + i * 1000, 1000 + i * 1000))
        kept_dirs.append(base)
    survivors = sorted(p.name for p in kept_dirs[0].parent.iterdir() if (p / fc._KEPT_MARKER).exists())
    assert survivors == sorted(b.name for b in kept_dirs[1:])
    assert not kept_dirs[0].exists()


def _temp_layout_places_roots() -> bool:
    from coordinator_core import temp_layout

    return hasattr(temp_layout, "_placed_temp_root")


# trap: placement lives in temp_layout, which a base without it cannot honour; these tests exercise that seam, not fs_containment.
_needs_placement = pytest.mark.skipif(not _temp_layout_places_roots(), reason="temp_layout has no paths.temp_root placement")


def _place_temp_root(monkeypatch, tmp_path, allowlist=None):
    from coordinator_core import run_scratch

    placed = tmp_path / "placed"
    placed.mkdir(exist_ok=True)
    values = {"paths.temp_root": str(placed), "paths.c_drive_allowlist": allowlist}
    monkeypatch.setattr(run_scratch, "configured", lambda key: values.get(key))
    return placed


@_needs_placement
def test_placed_temp_root_hosts_the_basetemp_and_is_sanctioned_with_the_legacy_base(tmp_path, monkeypatch):
    placed = _place_temp_root(monkeypatch, tmp_path)
    cfg, temp = _configure(monkeypatch, tmp_path)
    base = Path(cfg.option.basetemp)
    assert base.parent == placed / "coordinator" / "myrepo" / "pytest"
    assert temp not in base.parents
    assert fc._resolve(placed / "coordinator") == fc._SANCTIONED[2]
    assert fc._contains(fc._SANCTIONED[2], fc._resolve(base.parent))
    assert fc._SANCTIONED[1].name == "coordinator" and fc._SANCTIONED[1] != fc._SANCTIONED[2]


def test_allowlisted_repo_stays_under_the_system_temp_even_when_a_root_is_placed(tmp_path, monkeypatch):
    placed = _place_temp_root(monkeypatch, tmp_path, allowlist="myrepo")
    cfg, temp = _configure(monkeypatch, tmp_path)
    base = Path(cfg.option.basetemp)
    assert placed not in base.parents
    assert base.parent == temp / "coordinator" / "myrepo" / "pytest"


@_needs_placement
def test_placed_passing_session_removes_its_basetemp(tmp_path, monkeypatch):
    placed = _place_temp_root(monkeypatch, tmp_path)
    cfg, base = _minted(monkeypatch, tmp_path)
    assert placed in base.parents
    fc.pytest_sessionfinish(_Sess(cfg), 0)
    assert not base.exists()


def test_pass_tombstones_a_basetemp_rmtree_could_not_remove(tmp_path, monkeypatch):
    cfg, base = _minted(monkeypatch, tmp_path)
    monkeypatch.setattr(fc, "_rmtree", lambda path: None)
    parked = base.parent / ".reap" / base.name
    seen = []
    real = fc.empty_parked
    monkeypatch.setattr(fc, "empty_parked", lambda: (seen.append(parked.is_dir()), real()))
    fc.pytest_sessionfinish(_Sess(cfg), 0)
    assert not base.exists()
    assert seen == [True]
    assert not parked.exists()


def _plugin_pytest(tmp_path, body):
    import subprocess
    import sys

    repo = Path(fc.__file__).resolve().parents[2]
    work = tmp_path / "work"
    work.mkdir()
    (work / "test_case.py").write_text(body)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo)
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", "test_case.py", "-q",
            "-p", "coordinator_core.testing.fs_containment",
            "-p", "no:cacheprovider",
            "--noconftest", "--rootdir", str(work), "--confcutdir", str(work),
            "--override-ini", "addopts=",
        ],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return proc, work


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_finished_subprocess_leaves_no_basetemp(tmp_path):
    proc, work = _plugin_pytest(
        tmp_path,
        "def test_ok(tmp_path):\n    open('where.txt', 'w').write(str(tmp_path))\n",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    run = Path((work / "where.txt").read_text()).parent
    assert not run.exists()


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_failing_subprocess_keeps_at_most_two(tmp_path):
    proc, work = _plugin_pytest(
        tmp_path,
        "def test_bad(tmp_path):\n"
        "    open('where.txt', 'w').write(str(tmp_path))\n"
        "    assert False\n",
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    parent = Path((work / "where.txt").read_text()).parent.parent
    kept = [p for p in parent.iterdir() if p.is_dir() and (p / fc._KEPT_MARKER).is_file()]
    assert 1 <= len(kept) <= fc._KEEP_FAILING


def _killed_run(temp, pid="999999999-abcdef"):
    dead = temp / "coordinator" / "myrepo" / "pytest" / pid
    (dead / "popen-gw0" / "t0").mkdir(parents=True)
    (dead / "popen-gw0" / "t0" / "f").write_text("x")
    return dead


@pytest.mark.parametrize("status", [0, 1])
def test_two_runs_after_killed_ones_leave_no_parked_dir(tmp_path, monkeypatch, status):
    pytest_root = tmp_path / "Temp" / "coordinator" / "myrepo" / "pytest"
    monkeypatch.setattr(fc, "_pytest_root", lambda rootpath: pytest_root)
    (pytest_root / ".reap" / "888888888-abcdef" / "deep").mkdir(parents=True)  # what a run without a drain left
    for _ in range(2):
        dead = _killed_run(tmp_path / "Temp")
        cfg, base = _minted(monkeypatch, tmp_path)
        assert not dead.exists() and list((pytest_root / ".reap").iterdir())
        fc.pytest_sessionfinish(_Sess(cfg), status)
        assert list((pytest_root / ".reap").iterdir()) == []
        assert base.exists() == bool(status), "a failing run keeps its own folder"


def test_a_run_that_parked_nothing_drains_nothing(tmp_path, monkeypatch):
    parked = tmp_path / "Temp" / "coordinator" / "myrepo" / "pytest" / ".reap" / "888888888-abcdef"
    parked.mkdir(parents=True)
    cfg, _ = _configure(monkeypatch, tmp_path, basetemp=str(tmp_path / "explicit"))
    fc.pytest_sessionfinish(_Sess(cfg), 0)
    assert parked.is_dir()


def test_explicit_basetemp_is_never_deleted(tmp_path, monkeypatch):
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    (explicit / "f").write_text("x")
    cfg, _ = _configure(monkeypatch, tmp_path, basetemp=str(explicit))
    fc.pytest_sessionfinish(_Sess(cfg), 0)
    assert (explicit / "f").is_file()


def test_worker_never_deletes_even_a_minted_dir(tmp_path, monkeypatch):
    cfg, base = _minted(monkeypatch, tmp_path)
    cfg.workerinput = {}
    fc.pytest_sessionfinish(_Sess(cfg), 0)
    assert base.is_dir()


def test_marker_literal_mirrors_temp_layout():
    from coordinator_core import temp_layout

    assert fc._KEPT_MARKER == temp_layout.PYTEST_KEPT_MARKER


def _redirected(monkeypatch, tmp_path, **kw):
    cfg, temp = _configure(monkeypatch, tmp_path, **kw)
    return cfg, temp, fc._REDIRECT


def test_run_temp_literal_mirrors_temp_layout():
    from coordinator_core import temp_layout

    assert fc._RUN_TEMP_DIRNAME == temp_layout.RUN_TEMP_DIRNAME


def test_controller_configure_redirects_every_temp_variable(tmp_path, monkeypatch):
    import tempfile

    _, temp, redirect = _redirected(monkeypatch, tmp_path)
    root = redirect.root
    assert root.is_dir()
    assert root.parent == temp / "coordinator" / "myrepo" / "run-temp"
    for key in ("TEMP", "TMP", "TMPDIR"):
        assert os.environ[key] == str(root)
    assert tempfile.tempdir == str(root)


_SUN_PATH_LIMIT = 104
_LONGEST_MAC_REPO_NAME = "x" * 64
_MAC_BASE_TMPDIR = "/var/folders/fy/3lwy3jlx3yxf2d5fz8xd0hqr0000gn/T"


@pytest.mark.skipif(os.name != "posix", reason="short run-temp root is POSIX-only")
def test_posix_redirect_keeps_sun_path_room_for_the_longest_repo_name(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(fc, "_short_run_temp_base", lambda: Path("/tmp"))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: _MAC_BASE_TMPDIR)
    redirect = fc._redirect_temp(tmp_path / _LONGEST_MAC_REPO_NAME)
    try:
        assert redirect.root.parent.parent == Path("/tmp")
        assert _LONGEST_MAC_REPO_NAME not in str(redirect.root)
        assert fc._SHORT_RUN_TEMP_RE.fullmatch(redirect.root.parent.name)
        assert _SUN_PATH_LIMIT - 1 - len(str(redirect.root)) >= 40, redirect.root
        assert fc._is_run_temp_dir(redirect.root)
    finally:
        import shutil

        shutil.rmtree(redirect.root.parent, ignore_errors=True)


@pytest.mark.skipif(os.name != "posix", reason="short run-temp root is POSIX-only")
def test_short_redirect_root_is_swept_when_dead_and_audited(tmp_path, monkeypatch):
    monkeypatch.setattr(fc, "_short_run_temp_base", lambda: tmp_path / "short")
    (tmp_path / "short").mkdir()
    _, _, redirect = _redirected(monkeypatch, tmp_path)
    parent = redirect.root.parent
    assert parent.parent == tmp_path / "short"
    dead = parent / "999999999-abcdef"
    dead.mkdir()
    fc._sweep_dead_runs(parent)
    assert not dead.exists() and redirect.root.is_dir()
    (redirect.root / "leaked.txt").write_text("x")
    sess = _Sess(_Cfg(tmp_path / "myrepo"))
    sess.exitstatus = 0
    fc.pytest_sessionfinish(sess, 0)
    assert sess.exitstatus == 1
    assert not redirect.root.exists()


def test_short_redirect_refuses_a_parent_owned_by_someone_else(tmp_path, monkeypatch):
    base = tmp_path / "short"
    base.mkdir()
    monkeypatch.setattr(fc, "_short_run_temp_base", lambda: base)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(base).st_uid + 1, raising=False)
    parent = fc._run_temp_parent(tmp_path / "myrepo")
    assert parent.name == "run-temp"


def test_short_base_yields_when_the_layout_moves_tmp_to_disk(monkeypatch):
    from coordinator_core import temp_layout

    monkeypatch.undo()
    monkeypatch.setattr(temp_layout, "_disk_backed_parent", lambda base: Path("/var/tmp"))
    if os.name == "posix":
        assert fc._short_run_temp_base() is None


def test_worker_configure_creates_no_redirect(tmp_path, monkeypatch):
    _, temp, redirect = _redirected(monkeypatch, tmp_path, worker=True)
    assert redirect is None
    assert not (temp / "coordinator").exists()


def test_nested_configure_does_not_nest_a_second_redirect(tmp_path, monkeypatch):
    import tempfile

    _, _, outer = _redirected(monkeypatch, tmp_path)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(outer.root))
    monkeypatch.setattr(fc, "_REDIRECT", None)
    fc.pytest_configure(_Cfg(tmp_path / "myrepo"))
    assert fc._REDIRECT is None
    assert not list(outer.root.rglob(fc._RUN_TEMP_DIRNAME))
    assert outer.root.resolve() not in fc._WATCHED


def test_redirect_root_is_not_watched_and_its_coordinator_dir_sanctioned(tmp_path, monkeypatch):
    _, _, redirect = _redirected(monkeypatch, tmp_path)
    assert redirect.root.resolve() not in fc._WATCHED
    assert fc._leads_into_sanctioned(redirect.root, "coordinator")
    assert not fc._leads_into_sanctioned(redirect.root, "stray")


def test_worker_inheriting_the_redirect_does_not_watch_it(tmp_path, monkeypatch):
    import tempfile

    _, _, redirect = _redirected(monkeypatch, tmp_path)
    root = redirect.root
    monkeypatch.setattr(fc, "_WATCHED", [])
    monkeypatch.setattr(fc, "_SANCTIONED", [])
    monkeypatch.setattr(fc, "_REDIRECT", None)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(root))
    fc.pytest_configure(_Cfg(tmp_path / "myrepo", worker=True))
    assert root.resolve() not in fc._WATCHED
    before = fc._snapshot()
    assert before
    (root / "stray").mkdir()
    after = fc._snapshot()
    assert all(after[r] - before[r] == set() for r in before)
    assert fc._leads_into_sanctioned(root, "coordinator")


def _finish(monkeypatch, tmp_path, status):
    cfg, _, redirect = _redirected(monkeypatch, tmp_path)
    sess = _Sess(cfg)
    sess.exitstatus = status
    return sess, redirect, cfg


def test_leftover_in_redirect_root_fails_a_passing_run(tmp_path, monkeypatch, capsys):
    sess, redirect, cfg = _finish(monkeypatch, tmp_path, 0)
    (redirect.root / "leaked.txt").write_text("x")
    (redirect.root / "coordinator").mkdir()
    fc.pytest_sessionfinish(sess, 0)
    assert sess.exitstatus == 1
    assert "leaked.txt" in capsys.readouterr().err


def test_torchinductor_residue_is_neither_reported_nor_fails_a_passing_run(tmp_path, monkeypatch, capsys):
    sess, redirect, _ = _finish(monkeypatch, tmp_path, 0)
    (redirect.root / "torchinductor_someone").mkdir()
    fc.pytest_sessionfinish(sess, 0)
    assert sess.exitstatus == 0
    assert "torchinductor_" not in capsys.readouterr().err
    assert not redirect.root.exists()


def test_torchinductor_prefix_does_not_hide_a_sibling_leftover(tmp_path, monkeypatch, capsys):
    sess, redirect, _ = _finish(monkeypatch, tmp_path, 0)
    (redirect.root / "torchinductor_someone").mkdir()
    (redirect.root / "not_torchinductor_x").write_text("x")
    fc.pytest_sessionfinish(sess, 0)
    err = capsys.readouterr().err
    assert sess.exitstatus == 1
    assert "not_torchinductor_x" in err
    assert "left in run Temp: torchinductor_" not in err


def test_dotnet_cache_in_redirect_root_is_an_advisory_naming_its_test(tmp_path, monkeypatch, capsys):
    sess, redirect, _ = _finish(monkeypatch, tmp_path, 0)
    (redirect.root / ".dotnet").mkdir()
    fc._CREATORS[".dotnet"] = "pkg/test_x.py::test_spawns_pwsh"
    fc.pytest_sessionfinish(sess, 0)
    err = capsys.readouterr().err
    assert sess.exitstatus == 0
    assert "advisory" in err and ".dotnet" in err and "pkg/test_x.py::test_spawns_pwsh" in err
    assert not redirect.root.exists()


def test_dotnet_cache_does_not_hide_a_genuine_leak_and_leak_names_its_test(tmp_path, monkeypatch, capsys):
    sess, redirect, _ = _finish(monkeypatch, tmp_path, 0)
    (redirect.root / ".dotnet").mkdir()
    (redirect.root / "leaked.txt").write_text("x")
    fc._CREATORS["leaked.txt"] = "pkg/test_y.py::test_leaks"
    fc.pytest_sessionfinish(sess, 0)
    err = capsys.readouterr().err
    assert sess.exitstatus == 1
    assert "left in run Temp: leaked.txt (created during pkg/test_y.py::test_leaks)" in err
    assert "fs_containment: left in run Temp: .dotnet" not in err


def test_pytest_of_user_dir_is_an_advisory_and_is_reaped(tmp_path, monkeypatch, capsys):
    sess, redirect, _ = _finish(monkeypatch, tmp_path, 0)
    (redirect.root / "pytest-of-someone").mkdir()
    fc.pytest_sessionfinish(sess, 0)
    err = capsys.readouterr().err
    assert sess.exitstatus == 0
    assert "advisory" in err and "pytest-of-someone" in err
    assert "[forced-exit]" not in err
    assert not redirect.root.exists()


def test_pytest_of_user_dir_does_not_hide_a_genuine_leak(tmp_path, monkeypatch, capsys):
    sess, redirect, _ = _finish(monkeypatch, tmp_path, 0)
    (redirect.root / "pytest-of-someone").mkdir()
    (redirect.root / "leaked.txt").write_text("x")
    fc.pytest_sessionfinish(sess, 0)
    err = capsys.readouterr().err
    assert sess.exitstatus == 1
    assert "left in run Temp: leaked.txt" in err
    assert "fs_containment: left in run Temp: pytest-of-someone" not in err


def test_autouse_fixture_records_the_test_that_created_a_run_temp_entry(tmp_path, monkeypatch):
    _, redirect, _ = _finish(monkeypatch, tmp_path, 0)
    gen = fc._fs_containment.__wrapped__(type("R", (), {"node": type("N", (), {"nodeid": "t::n"})()})())
    next(gen)
    (redirect.root / ".dotnet").mkdir()
    with pytest.raises(StopIteration):
        next(gen)
    assert fc._CREATORS == {".dotnet": "t::n"}
    fc._CREATORS.clear()


def test_clean_redirect_root_keeps_exit_status(tmp_path, monkeypatch):
    sess, redirect, _ = _finish(monkeypatch, tmp_path, 0)
    (redirect.root / "coordinator").mkdir()
    fc.pytest_sessionfinish(sess, 0)
    assert sess.exitstatus == 0


def test_failing_run_with_leftovers_keeps_its_status(tmp_path, monkeypatch):
    sess, redirect, _ = _finish(monkeypatch, tmp_path, 1)
    (redirect.root / "leaked").write_text("x")
    fc.pytest_sessionfinish(sess, 1)
    assert sess.exitstatus == 1


@pytest.mark.parametrize("leak", [False, True])
def test_redirect_root_is_deleted_after_sessionfinish(tmp_path, monkeypatch, leak):
    sess, redirect, _ = _finish(monkeypatch, tmp_path, 0)
    if leak:
        (redirect.root / "leaked").mkdir()
        (redirect.root / "leaked" / "f").write_text("x")
    fc.pytest_sessionfinish(sess, 0)
    assert not redirect.root.exists()
    assert fc._REDIRECT is None


def test_leftover_report_is_capped(tmp_path, monkeypatch, capsys):
    sess, redirect, _ = _finish(monkeypatch, tmp_path, 0)
    for i in range(25):
        (redirect.root / f"x{i:02d}").write_text("x")
    fc.pytest_sessionfinish(sess, 0)
    assert capsys.readouterr().err.count("left in run Temp") == 20


def test_sessionfinish_restores_the_temp_environment(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setenv("TMP", "before-tmp")
    monkeypatch.setattr(tempfile, "tempdir", "before-dir")
    sess, redirect, _ = _finish(monkeypatch, tmp_path, 0)
    fc.pytest_sessionfinish(sess, 0)
    assert os.environ["TMP"] == "before-tmp"
    assert tempfile.tempdir == "before-dir"


def test_counted_numbered_dir_never_scans_the_root(tmp_path, monkeypatch):
    (tmp_path / "work1").mkdir()
    fc._NEXT_NUMBER.clear()

    real_scandir = os.scandir

    def _no_scan(path=".", *a, **k):
        if isinstance(path, (str, os.PathLike)) and Path(path) == tmp_path:
            raise AssertionError("root was scanned")
        return real_scandir(path, *a, **k)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "scandir", _no_scan)
        made = [fc._counted_numbered_dir(tmp_path, "work").name for _ in range(3)]
    assert made == ["work0", "work2", "work3"]
    assert not (tmp_path / "workcurrent").exists()


def test_the_session_mktemp_uses_the_counted_maker():
    import _pytest.tmpdir as tmpdir_mod

    if hasattr(tmpdir_mod.TempPathFactory, "_make_counted_dir"):
        assert tmpdir_mod.TempPathFactory._make_counted_dir is fc._counted_make_counted_dir
    else:
        assert getattr(tmpdir_mod, "make_numbered_dir") is fc._counted_numbered_dir


def test_the_hooked_factory_maker_makes_unscanned_dirs_without_current_link(tmp_path):
    import _pytest.tmpdir as tmpdir_mod

    if not hasattr(tmpdir_mod.TempPathFactory, "_make_counted_dir"):
        pytest.skip("pytest without TempPathFactory._make_counted_dir")
    fc._NEXT_NUMBER.clear()
    factory = tmpdir_mod.TempPathFactory(None, 3, "all", None, _ispytest=True)
    factory._basetemp = tmp_path
    factory._trace = lambda *a, **k: None
    made = [factory.mktemp("w").name for _ in range(2)]
    assert made == ["w0", "w1"]
    assert not (tmp_path / "wcurrent").exists()


pytest_plugins = ["pytester"]

_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]


def _git(repo, *args):
    import subprocess

    git_setup.run([*_GIT, *args], cwd=repo, check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _tracked_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    (path / "tracked.txt").write_text("x")
    (path / "other.txt").write_text("y")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "seed")
    return path


def test_index_guard_names_a_new_untrack_and_ignores_an_unchanged_index(tmp_path):
    repo = _tracked_repo(tmp_path / "r")
    fc._arm_index_guard(repo)
    assert fc._INDEX_GUARD
    assert fc._index_changes() == []
    _git(repo, "rm", "-q", "--cached", "tracked.txt")
    assert fc._index_changes() == ["D tracked.txt"]
    assert fc._index_changes() == []


def test_index_guard_skips_the_git_spawn_while_the_index_stat_is_unchanged(tmp_path, monkeypatch):
    repo = _tracked_repo(tmp_path / "r")
    fc._arm_index_guard(repo)
    monkeypatch.setattr(fc, "_index_vs_head", lambda _r: pytest.fail("spawned"))
    assert fc._index_changes() == []


def test_index_guard_is_off_outside_a_git_repo(tmp_path):
    fc._arm_index_guard(tmp_path)
    assert not fc._INDEX_GUARD
    assert fc._index_changes() == []


def test_index_guard_ignores_a_preexisting_staged_difference(tmp_path):
    repo = _tracked_repo(tmp_path / "r")
    _git(repo, "rm", "-q", "--cached", "other.txt")
    fc._arm_index_guard(repo)
    assert fc._index_changes() == []


def _run_inner(pytester, tmp_path, body):
    repo = _tracked_repo(pytester.path)
    pytester.makepyfile(test_inner=body.format(repo=repr(str(repo))))
    pytester.makeini("[pytest]\n")
    env_path = str(Path(fc.__file__).resolve().parents[2])
    pytester._monkeypatch.setenv("PYTHONPATH", env_path)
    return pytester.runpytest_subprocess(
        "-p", "coordinator_core.testing.fs_containment", "-p", "no:cacheprovider",
        "--basetemp", str(tmp_path / "bt"),
    )


def test_session_names_the_test_that_untracks_a_repo_file(pytester, tmp_path):
    result = _run_inner(
        pytester,
        tmp_path,
        """
import subprocess

def test_untracker():
    subprocess.run(["git", "rm", "-q", "--cached", "tracked.txt"], cwd={repo}, check=True)

def test_innocent():
    pass
""",
    )
    out = result.stdout.str()
    assert "test_inner.py::test_untracker" in out
    assert "D tracked.txt" in out
    result.assert_outcomes(passed=2, errors=1)


def test_session_passes_a_test_that_only_touches_a_tmp_path_repo(pytester, tmp_path):
    result = _run_inner(
        pytester,
        tmp_path,
        """
import subprocess

def test_elsewhere(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "f").write_text("x")
    subprocess.run(["git", "add", "f"], cwd=tmp_path, check=True)
""",
    )
    result.assert_outcomes(passed=1)


def _conftest_only_run(pytester, basetemp):
    pytester.makeconftest(
        """
from coordinator_core.testing.fs_containment import _install_counted_numbered_dir
_install_counted_numbered_dir()
"""
    )
    pytester.makepyfile(
        test_inner="""
def test_uses_tmp(tmp_path):
    assert tmp_path.is_dir()
"""
    )
    pytester.makeini("[pytest]")
    pytester._monkeypatch.setenv("PYTHONPATH", str(Path(fc.__file__).resolve().parents[2]))
    return pytester.runpytest_subprocess("-p", "no:cacheprovider", "--basetemp", str(basetemp))


def test_conftest_install_refuses_in_repo_basetemp_without_the_plugin(pytester, tmp_path, monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    (tmp_path / "work" / ".git").mkdir(parents=True)
    victim = tmp_path / "work" / "state"
    victim.mkdir()
    (victim / "keep.txt").write_text("x")
    result = _conftest_only_run(pytester, tmp_path / "work" / "state")
    assert result.ret != 0
    assert "is inside the git working tree" in result.stdout.str() + result.stderr.str()
    assert (victim / "keep.txt").exists()


def test_conftest_install_accepts_basetemp_outside_a_git_tree(pytester, tmp_path):
    result = _conftest_only_run(pytester, tmp_path / "bt")
    result.assert_outcomes(passed=1)


def test_redirect_lands_on_the_disk_parent_when_gettempdir_is_tmpfs(tmp_path, monkeypatch):
    import tempfile

    from coordinator_core import temp_layout

    disk = tmp_path / "disk"
    disk.mkdir()
    monkeypatch.setattr(temp_layout, "_pytest_temp_parent", lambda: disk)
    cfg, temp = _configure(monkeypatch, tmp_path)
    root = fc._REDIRECT.root
    assert root.parent == disk / "coordinator" / "myrepo" / "run-temp"
    assert tempfile.tempdir == str(root)
    assert Path(cfg.option.basetemp).is_relative_to(disk)
    assert not (temp / "coordinator").exists()
    fc._end_redirect(_Sess(cfg), 0)
    assert not root.exists()


def test_redirect_reaps_a_dead_pid_sibling_under_the_disk_parent(tmp_path, monkeypatch):
    from coordinator_core import temp_layout
    from coordinator_core.group_em import session_registry

    disk = tmp_path / "disk"
    run_temp = disk / "coordinator" / "myrepo" / "run-temp"
    dead = run_temp / "4000000-abcdef"
    dead.mkdir(parents=True)
    monkeypatch.setattr(temp_layout, "_pytest_temp_parent", lambda: disk)
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: False)
    _configure(monkeypatch, tmp_path)
    assert not dead.exists()
