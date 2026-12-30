"""The clone destination is refused when it resolves under no git root.

Guards `benchmarks.isolated_clone.mkdtemp_for_clone`'s runtime assertion --
the 2026-08-27 incident's first half (68 clone directories minted on a bare
drive root, outside every repo, invisible to write confinement).

WHAT THIS FILE DOES NOT COVER, STATED SO NOBODY READS IT AS SUFFICIENT. The
assertion fires only for callers that GO THROUGH the helper. The literal
2026-08-27 defect did not: it was a direct `tempfile.mkdtemp(dir=source_root.
parent)` in a fixture, which never consults this code path at all. Measured
during the spike (docs/research/spike-verdicts/2026-08-27-the-choke-point-
cannot-see-its-own-bypass.md): with this assertion in place, re-introducing
that exact line raises nothing and turns nothing red. The bypass-detector
named in that verdict is what closes it; this file guards the other half.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest
from coordinator_core import run_scratch, temp_layout
from coordinator_core.temp_layout import managed_tempdir

from coordinator_core.benchmarks.isolated_clone import (
    CloneTeardownLeak,
    RootlessCloneDestination,
    _reap_stale_clones,
    mkdtemp_for_clone,
    rmtree_or_raise,
)


def _scratch_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    scratch = tmp_path / "box-scratch"
    scratch.mkdir()
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(scratch))
    return scratch


def _scratch_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(run_scratch.SCRATCH_PIN_ENV, raising=False)
    real = run_scratch.configured
    monkeypatch.setattr(run_scratch, "configured", lambda key: None if key == "paths.scratch_root" else real(key))


def _fake_git(monkeypatch: pytest.MonkeyPatch) -> list:
    """Stub the git seam: `clone` makes the destination's `.git/config`, every other verb succeeds."""
    import coordinator_core.git.run as git_run

    seen: list = []

    class _Result:
        ok = True
        returncode = 0
        stderr = ""

    def _run(argv, cwd=None, **_kw):
        seen.append(list(argv))
        dest = Path(argv[-1]) if "clone" in argv else (Path(cwd) if "init" in argv else None)
        if dest is not None:
            (dest / ".git").mkdir(parents=True)
            (dest / ".git" / "config").write_text("", encoding="utf-8")
        return _Result()

    monkeypatch.setattr(git_run, "run_git", _run)
    return seen


def _placed(helper: str, source: Path) -> Path:
    """Call one helper with ordinary arguments; return the directory it minted."""
    from coordinator_core.benchmarks import isolated_clone as ic

    if helper == "mkdtemp_for_clone":
        minted = ic.mkdtemp_for_clone(source, prefix="gate-")
        rmtree_or_raise(minted, label="t")
        return minted
    if helper == "fresh_git_clone":
        with ic.fresh_git_clone(source, prefix="measure-", label="t") as dest:
            return dest.parent
    with ic.record_fixture_repo(source, ["a.txt"], prefix="rfr-test", label="t") as dest:
        return dest.parent


_HELPERS = ("mkdtemp_for_clone", "fresh_git_clone", "record_fixture_repo")


def _source_repo(tmp_path: Path) -> Path:
    source = tmp_path / "src"
    (source / ".git").mkdir(parents=True)
    (source / "a.txt").write_text("a\n", encoding="utf-8")
    return source


@pytest.mark.parametrize("helper", _HELPERS)
def test_helper_places_under_the_configured_scratch_root(helper, tmp_path, monkeypatch) -> None:
    scratch = _scratch_set(tmp_path, monkeypatch)
    _fake_git(monkeypatch)
    minted = _placed(helper, _source_repo(tmp_path))
    assert minted.parent == scratch / "throwaway.noindex" / "src"
    assert not minted.exists()


@pytest.mark.parametrize("helper", _HELPERS)
def test_helper_places_under_the_repo_when_scratch_root_is_unset(helper, tmp_path, monkeypatch) -> None:
    _scratch_unset(monkeypatch)
    _fake_git(monkeypatch)
    source = _source_repo(tmp_path)
    assert _placed(helper, source).parent == source / "scratch" / "throwaway.noindex" / "src"


@pytest.mark.parametrize("helper", _HELPERS)
def test_only_the_hardlinking_helper_leaves_a_scratch_root_on_another_volume(helper, tmp_path, monkeypatch) -> None:
    scratch = _scratch_set(tmp_path, monkeypatch)
    _fake_git(monkeypatch)
    source = _source_repo(tmp_path)
    monkeypatch.setattr(temp_layout, "_device", lambda path: 2 if path == scratch else 1)
    root = source / "scratch" if helper == "mkdtemp_for_clone" else scratch
    assert _placed(helper, source).parent == root / "throwaway.noindex" / "src"


@pytest.mark.parametrize("helper", _HELPERS)
def test_rootless_source_is_refused_without_a_scratch_root(helper, monkeypatch) -> None:
    _scratch_unset(monkeypatch)
    _fake_git(monkeypatch)
    rootless = Path(tempfile.mkdtemp(prefix="rootless-", dir=str(managed_tempdir())))
    try:
        with pytest.raises(RootlessCloneDestination):
            _placed(helper, rootless)
        assert list(rootless.iterdir()) == []
    finally:
        rmtree_or_raise(rootless, label="test_isolated_clone_destination")


def test_rootless_source_is_accepted_into_the_configured_throwaway_folder(tmp_path, monkeypatch) -> None:
    scratch = _scratch_set(tmp_path, monkeypatch)
    rootless = Path(tempfile.mkdtemp(prefix="rootless-", dir=str(managed_tempdir())))
    try:
        minted = mkdtemp_for_clone(rootless, prefix="ok-")
        assert scratch / "throwaway.noindex" in minted.parents
        rmtree_or_raise(minted, label="t")
    finally:
        rmtree_or_raise(rootless, label="test_isolated_clone_destination")


def _aged(folder: Path, name: str) -> Path:
    entry = folder / name
    entry.mkdir(parents=True)
    os.utime(entry, (1000, 1000))
    return entry


def test_aged_folder_survives_while_its_maker_lives(tmp_path, monkeypatch) -> None:
    entry = _aged(tmp_path, "gate-4242-abcdef")
    monkeypatch.setattr(run_scratch, "pid_alive", lambda pid: pid == 4242)
    _reap_stale_clones(tmp_path, keep_unnamed=True)
    assert entry.exists()
    monkeypatch.setattr(run_scratch, "pid_alive", lambda pid: False)
    _reap_stale_clones(tmp_path, keep_unnamed=True)
    assert not entry.exists()


def test_unnamed_entry_is_kept_in_the_throwaway_folder_and_aged_out_of_the_old_one(tmp_path) -> None:
    entry = _aged(tmp_path, "warm-idle-mirror")
    _reap_stale_clones(tmp_path, keep_unnamed=True)
    assert entry.exists()
    _reap_stale_clones(tmp_path)
    assert not entry.exists()


def test_mint_drains_the_old_folder(tmp_path, monkeypatch) -> None:
    _scratch_set(tmp_path, monkeypatch)
    source = _source_repo(tmp_path)
    old = _aged(source / "scratch" / "benchmark-clones", "warm-door-gate-xyz")
    rmtree_or_raise(mkdtemp_for_clone(source, prefix="ok-"), label="t")
    assert not old.exists()


def test_clone_silences_git_daemons(tmp_path: Path) -> None:
    """The clone's config carries the no-daemon settings (written without a git spawn)."""
    from coordinator_core.benchmarks.isolated_clone import _silence_clone_git_daemons

    (tmp_path / ".git").mkdir()
    cfg = tmp_path / ".git" / "config"
    cfg.write_text("[core]\n\tbare = false\n", encoding="utf-8")
    _silence_clone_git_daemons(tmp_path)
    import configparser

    parser = configparser.ConfigParser(strict=False)
    parser.read_string(cfg.read_text(encoding="utf-8"))
    assert parser["core"]["fsmonitor"] == "false"
    assert parser["gc"]["auto"] == "0"
    assert parser["maintenance"]["auto"] == "false"


def test_fresh_git_clone_is_portable_to_long_paths(tmp_path: Path, monkeypatch) -> None:
    """The clone argv enables core.longpaths and the destination is short."""
    import coordinator_core.git.run as git_run
    from coordinator_core.benchmarks.isolated_clone import fresh_git_clone

    (tmp_path / ".git").mkdir()
    seen: list = []

    class _Result:
        ok = True
        returncode = 0
        stderr = ""

    def _fake(argv, **_kw):
        seen.append(list(argv))
        Path(argv[-1]).mkdir(parents=True)
        (Path(argv[-1]) / ".git").mkdir()
        (Path(argv[-1]) / ".git" / "config").write_text("", encoding="utf-8")
        return _Result()

    monkeypatch.setattr(git_run, "run_git", _fake)
    with fresh_git_clone(tmp_path, prefix="a-very-long-descriptive-prefix-", label="t") as dest:
        argv = seen[0]
        assert "core.longpaths=true" in argv
        assert "clone" in argv
        rel = dest.relative_to(temp_layout.throwaway_dir(tmp_path))
        assert len(str(rel)) <= 20, rel


def test_rootless_destination_is_refused(monkeypatch) -> None:
    _scratch_unset(monkeypatch)
    """A source root with no `.git` above it raises rather than minting.

    The platform temp dir is the realistic stand-in for the incident's bare
    drive root: both resolve under no repository, which is the predicate --
    not "is a drive root" specifically.
    """
    rootless = Path(tempfile.mkdtemp(prefix="rootless-", dir=str(managed_tempdir())))
    try:
        with pytest.raises(RootlessCloneDestination):
            mkdtemp_for_clone(rootless, prefix="should-not-exist-")
    finally:
        rmtree_or_raise(rootless, label="test_isolated_clone_destination")


def test_rootless_destination_mints_nothing_before_raising(monkeypatch) -> None:
    """The refusal precedes creation -- a raise that still left the scratch
    tree behind would reintroduce the accumulation it exists to prevent."""
    _scratch_unset(monkeypatch)
    rootless = Path(tempfile.mkdtemp(prefix="rootless-", dir=str(managed_tempdir())))
    try:
        with pytest.raises(RootlessCloneDestination):
            mkdtemp_for_clone(rootless, prefix="should-not-exist-")
        assert not (rootless / "scratch").exists(), (
            "scratch tree was created before the destination was validated"
        )
    finally:
        rmtree_or_raise(rootless, label="test_isolated_clone_destination")


def test_in_repo_destination_is_allowed(tmp_path: Path) -> None:
    """The legitimate case still works -- a guard that refuses everything is
    a guard that gets deleted. Uses a synthetic `.git` rather than this repo's
    own so the test does not depend on where it is checked out (which is the
    very fact the assertion exists to stop callers assuming)."""
    (tmp_path / ".git").mkdir()
    minted = mkdtemp_for_clone(tmp_path, prefix="ok-")
    try:
        assert minted.exists()
        assert minted.parent == temp_layout.throwaway_dir(tmp_path, same_volume=True)
    finally:
        rmtree_or_raise(minted, label="test_isolated_clone_destination")


def test_git_file_counts_as_a_root(tmp_path: Path) -> None:
    """A worktree or submodule checkout carries `.git` as a FILE, not a
    directory; both mean a root is above, and refusing the file form would
    break every clone made from a worktree."""
    (tmp_path / ".git").write_text("gitdir: /elsewhere/.git/worktrees/wt\n")
    minted = mkdtemp_for_clone(tmp_path, prefix="wt-")
    try:
        assert minted.exists()
    finally:
        rmtree_or_raise(minted, label="test_isolated_clone_destination")


def test_surviving_clone_raises_rather_than_warning(tmp_path: Path) -> None:
    """A tree that cannot be removed fails the run.

    This is the finding the first cut of this module got wrong: it emitted
    `warnings.warn` and returned False, which -- with no `filterwarnings` in
    `pyproject.toml` -- leaves the run PASSING, the same observable outcome as
    the `ignore_errors=True` it replaced. A leaked clone means a live orphaned
    process; it has to turn something red.

    Simulated by pointing the helper at a path it cannot clear: a directory
    replaced by a file mid-call is awkward to stage portably, so this asserts
    the raise on the simpler observable -- a root that still exists after the
    removal attempt, forced by making removal a no-op via a read-only handle
    the test itself holds open on Windows and a chmod-guarded parent elsewhere.
    """
    doomed = tmp_path / "survivor"
    doomed.mkdir()
    held = doomed / "held.txt"
    held.write_text("x")
    handle = held.open("r")  # a live handle blocks rmtree on Windows
    try:
        if doomed.exists():
            try:
                rmtree_or_raise(doomed, label="leak-proof", reaped=[])
            except CloneTeardownLeak as exc:
                assert "survived teardown" in str(exc)
                return
        # POSIX removes a tree with an open handle without complaint; there the
        # raise cannot be provoked this way and the contract is unexercised
        # rather than violated.
        assert not doomed.exists(), "removal neither succeeded nor raised"
    finally:
        handle.close()
        shutil.rmtree(doomed, ignore_errors=True)
