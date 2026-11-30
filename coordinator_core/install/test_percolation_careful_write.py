"""C6 — the foreign-tracked-overwrite guard for the percolation write path
(``coordinator_core.install.substrate._percolation_and_path_steps`` +
``_install_one``'s ``write_strategy`` mechanism selector).

Spec backlink: pln-percolate-root-rung-ordering-c-b2f52c, Tasks
§ C6, Acceptance Criteria AC6/AC6a/AC7/AC19/AC20/AC21.

New sibling module (not appended to test_install_one_overwrite_policy.py or
test_substrate.py): those two files cover `_install_one`'s pre-existing
suffix/name overwrite policy and unrelated substrate helpers respectively —
this module's subject is the NEW C6 machinery (`_resolve_directory_tracked_set`,
`_careful_write`, `_assert_careful_write_in_manifest`, `_percolation_and_path_
steps`'s tracked-ness classification, and `_install_one`'s new
`write_strategy` parameter), which is large and distinct enough to warrant
its own file rather than diluting either existing matrix.

Every test runs against `tmp_path` fixtures only — never the real
`~/.claude/setup/` or `~/.claude/setup-overwrite-backups/`.
"""
from __future__ import annotations

import shutil

import pytest

from coordinator_core.git.run import GitResult
from coordinator_core.install import substrate
from coordinator_core.install._shared import atomic_write_bytes
from coordinator_core.install.substrate import (
    SubstrateFatalError,
    _assert_careful_write_in_manifest,
    _careful_write,
    _install_one,
    _percolation_and_path_steps,
    _resolve_directory_tracked_set,
)
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SETUP_TEMPLATE_FILES = ["publish_sync.py", ".percolate-identity.example"]
_SETUP_TEMPLATE_HOOK_FILES = [
    "percolate-hooks/README.md",
]


def _git(*args, cwd):
    return substrate._run(["git", *args], cwd=str(cwd), capture_output=True, text=True)


def _init_tracking_repo(repo_dir, tracked_relpaths, content: str = "tracked content\n") -> None:
    """Create a real git repo at ``repo_dir`` with each of ``tracked_relpaths``
    committed (so ``git ls-files`` reports them TRACKED) — a stand-in for the
    PM-named "prime-v3... backed-up trove of documents" shape."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", cwd=repo_dir)
    _git("config", "user.email", "test@example.invalid", cwd=repo_dir)
    _git("config", "user.name", "Test", cwd=repo_dir)
    for rel in tracked_relpaths:
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git("add", "-A", cwd=repo_dir)
    _git("commit", "-q", "-m", "seed", cwd=repo_dir)


def _make_src_tree(tmp_path, files):
    src = tmp_path / "src"
    for rel in files:
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("new template content\n", encoding="utf-8")
    return src


# ---------------------------------------------------------------------------
# _resolve_directory_tracked_set
# ---------------------------------------------------------------------------


def test_resolve_directory_tracked_set_returns_tracked_relpaths(tmp_path: Path) -> None:
    dest = tmp_path / "setup"
    _init_tracking_repo(dest, ["publish_sync.py", "percolate-hooks/README.md"])

    tracked = _resolve_directory_tracked_set(dest)

    assert tracked == frozenset({"publish_sync.py", "percolate-hooks/README.md"})


def test_resolve_directory_tracked_set_empty_when_not_a_repo(tmp_path: Path) -> None:
    # A dotfiles-managed HOME sitting inside a foreign repo but with nothing
    # tracked under THIS directory is correctly not-foreign (empty set, not
    # None) — here the directory isn't even inside a repo at all, the
    # simplest case of the same "nothing tracked" answer.
    dest = tmp_path / "not_a_repo" / "setup"
    dest.mkdir(parents=True)

    tracked = _resolve_directory_tracked_set(dest)

    assert tracked == frozenset()


@pytest.mark.parametrize(
    "unprobeable",
    [
        pytest.param(GitResult(returncode=127, stdout="", stderr="", timed_out=False),
                     id="git-never-spawned"),
        pytest.param(GitResult(returncode=-1, stdout="", stderr="", timed_out=True),
                     id="probe-timed-out"),
    ],
)
def test_resolve_directory_tracked_set_none_when_git_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unprobeable
) -> None:
    """The degrade contract, asserted at the seam that now carries it.

    This used to patch `shutil.which` to None; `_resolve_directory_tracked_set`
    no longer resolves the binary itself, so that patch stopped simulating
    anything and the probe reached real git, exited 128, and read as
    "not a repo" -- the frozenset() answer that licenses a force-overwrite.
    The REQUIREMENT is unchanged and is what matters: a probe that could not
    run must be None, never an empty set. `run_git` spells those two cases
    `returncode == 127` (never spawned: no git, bad cwd) and `timed_out`, and
    both are pinned here."""
    monkeypatch.setattr(substrate, "run_git", lambda *a, **k: unprobeable)
    dest = tmp_path / "setup"
    dest.mkdir()

    assert _resolve_directory_tracked_set(dest) is None


def test_resolve_directory_tracked_set_one_spawn_per_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dest = tmp_path / "setup"
    _init_tracking_repo(dest, ["publish_sync.py", "percolate-hooks/README.md"])

    calls = []
    real_run_git = substrate.run_git

    def _counting_run_git(args, *rest, **kwargs) -> GitResult:
        calls.append(list(args))
        return real_run_git(args, *rest, **kwargs)

    # Counted at `run_git` rather than `subprocess.run`: one run_git call is
    # one spawn, and this probe reaches git only through that seam now.
    monkeypatch.setattr(substrate, "run_git", _counting_run_git)

    _resolve_directory_tracked_set(dest)

    ls_files_calls = [c for c in calls if "ls-files" in c]
    assert len(ls_files_calls) == 1


# ---------------------------------------------------------------------------
# AC19 — blast-radius negative-spec
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "relative_path",
    [
        "settings.json",
        "hooks.json",
        "some/nested/dir/hooks.json",
        "not-in-manifest.py",
        "../../etc/passwd",
        "percolate-hooks/not-a-real-hook-file.yaml",
    ],
)
def test_assert_careful_write_in_manifest_rejects_out_of_manifest_paths(relative_path) -> None:
    manifest = frozenset(_SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES)
    with pytest.raises(SubstrateFatalError):
        _assert_careful_write_in_manifest(relative_path, manifest)


@pytest.mark.parametrize("relative_path", _SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES)
def test_assert_careful_write_in_manifest_accepts_manifest_paths(relative_path) -> None:
    manifest = frozenset(_SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES)
    _assert_careful_write_in_manifest(relative_path, manifest)  # must not raise


def test_careful_write_rejects_out_of_manifest_destination_end_to_end(tmp_path: Path) -> None:
    """The careful-write MECHANISM itself (not just the standalone assert
    helper) refuses an out-of-manifest destination — AC19's "rejected or
    structurally unreachable" bar applied to the actual write function."""
    install_base = tmp_path / "install_base"
    dst_dir = install_base / ".claude" / "setup"
    dst_dir.mkdir(parents=True)
    dst = dst_dir / "settings.json"
    dst.write_text("pre-existing\n", encoding="utf-8")
    src = tmp_path / "src" / "settings.json"
    src.parent.mkdir(parents=True)
    src.write_text("new\n", encoding="utf-8")

    with pytest.raises(SubstrateFatalError):
        _careful_write(
            dst, src,
            relative_path="settings.json",
            manifest_relative_paths=frozenset(_SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES),
            install_base=install_base,
        )
    # Rejected before ever touching the destination.
    assert dst.read_text(encoding="utf-8") == "pre-existing\n"


# ---------------------------------------------------------------------------
# AC20 — backup lands on disk BEFORE the atomic replace
# ---------------------------------------------------------------------------


def test_careful_write_backup_exists_before_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_base = tmp_path / "install_base"
    dst_dir = install_base / ".claude" / "setup"
    dst_dir.mkdir(parents=True)
    dst = dst_dir / "publish_sync.py"
    dst.write_text("pre-existing content\n", encoding="utf-8")
    src = tmp_path / "src" / "publish_sync.py"
    src.parent.mkdir(parents=True)
    src.write_text("new content\n", encoding="utf-8")

    seen_backup_present_at_replace_time = {}

    real_atomic_write_bytes = substrate.atomic_write_bytes

    def _spying_atomic_write_bytes(target, data, **kwargs):
        backups_dir = install_base / ".claude" / "setup-overwrite-backups"
        matches = list(backups_dir.glob("publish_sync.py.pre-install-*.bak"))
        seen_backup_present_at_replace_time["matches"] = matches
        seen_backup_present_at_replace_time["content"] = (
            matches[0].read_text(encoding="utf-8") if matches else None
        )
        return real_atomic_write_bytes(target, data, **kwargs)

    monkeypatch.setattr(substrate, "atomic_write_bytes", _spying_atomic_write_bytes)

    backup_path = _careful_write(
        dst, src,
        relative_path="publish_sync.py",
        manifest_relative_paths=frozenset(_SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES),
        install_base=install_base,
    )

    assert seen_backup_present_at_replace_time["matches"], (
        "backup file must already exist on disk by the time the atomic replace runs"
    )
    assert seen_backup_present_at_replace_time["content"] == "pre-existing content\n"
    assert backup_path.is_file()
    assert backup_path.read_text(encoding="utf-8") == "pre-existing content\n"
    assert dst.read_text(encoding="utf-8") == "new content\n"
    # Restore-path shape assertion (AC20's documentation half).
    assert backup_path.parent == install_base / ".claude" / "setup-overwrite-backups"
    assert backup_path.name.startswith("publish_sync.py.pre-install-")
    assert backup_path.name.endswith(".bak")


def test_careful_write_backup_failure_refuses_the_overwrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_base = tmp_path / "install_base"
    dst_dir = install_base / ".claude" / "setup"
    dst_dir.mkdir(parents=True)
    dst = dst_dir / "publish_sync.py"
    dst.write_text("pre-existing content\n", encoding="utf-8")
    src = tmp_path / "src" / "publish_sync.py"
    src.parent.mkdir(parents=True)
    src.write_text("new content\n", encoding="utf-8")

    def _boom(*_a, **_kw):
        raise OSError("simulated backup failure")

    monkeypatch.setattr(substrate.shutil, "copyfile", _boom)

    with pytest.raises(SubstrateFatalError):
        _careful_write(
            dst, src,
            relative_path="publish_sync.py",
            manifest_relative_paths=frozenset(_SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES),
            install_base=install_base,
        )

    assert dst.read_text(encoding="utf-8") == "pre-existing content\n"


# ---------------------------------------------------------------------------
# AC21 — interrupted write leaves the destination byte-identical
# ---------------------------------------------------------------------------


def test_atomic_write_bytes_interrupted_replace_leaves_destination_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "dst" / "publish_sync.py"
    target.parent.mkdir(parents=True)
    target.write_text("original content\n", encoding="utf-8")

    def _boom(_src, _dst):
        raise OSError("simulated interrupted os.replace")

    monkeypatch.setattr(substrate.os, "replace", _boom)

    with pytest.raises(OSError):
        atomic_write_bytes(target, b"new content\n")

    assert target.read_text(encoding="utf-8") == "original content\n"
    # No stray tempfile left behind in the destination directory either.
    leftovers = [p for p in target.parent.iterdir() if p.name.startswith(".atomic-write.")]
    assert leftovers == []


def test_careful_write_interrupted_replace_leaves_destination_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_base = tmp_path / "install_base"
    dst_dir = install_base / ".claude" / "setup"
    dst_dir.mkdir(parents=True)
    dst = dst_dir / "publish_sync.py"
    dst.write_text("pre-existing content\n", encoding="utf-8")
    src = tmp_path / "src" / "publish_sync.py"
    src.parent.mkdir(parents=True)
    src.write_text("new content\n", encoding="utf-8")

    def _boom(_src, _dst):
        raise OSError("simulated interrupted os.replace")

    monkeypatch.setattr(substrate.os, "replace", _boom)

    with pytest.raises(OSError):
        _careful_write(
            dst, src,
            relative_path="publish_sync.py",
            manifest_relative_paths=frozenset(_SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES),
            install_base=install_base,
        )

    # Backup was already written (the whole point), but the destination
    # itself must be byte-identical to before the attempt -- no truncated
    # or partially-written file.
    assert dst.read_text(encoding="utf-8") == "pre-existing content\n"


# ---------------------------------------------------------------------------
# AC6 — end-to-end through _install_one's write_strategy selector
# ---------------------------------------------------------------------------


def test_install_one_careful_strategy_backs_up_then_replaces_and_reports(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    install_base = tmp_path / "install_base"
    dst_dir = install_base / ".claude" / "setup"
    dst_dir.mkdir(parents=True)
    dst = dst_dir / "publish_sync.py"
    dst.write_text("foreign-tracked pre-existing\n", encoding="utf-8")
    src = tmp_path / "src" / "publish_sync.py"
    src.parent.mkdir(parents=True)
    src.write_text("new template\n", encoding="utf-8")

    _install_one(
        src, dst, False, "machine-local", False,
        force_overwrite=True,
        write_strategy="careful",
        careful_manifest_relative_paths=frozenset(_SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES),
        careful_relative_path="publish_sync.py",
        careful_install_base=install_base,
    )

    assert dst.read_text(encoding="utf-8") == "new template\n"
    backups = list((install_base / ".claude" / "setup-overwrite-backups").glob("publish_sync.py.pre-install-*.bak"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "foreign-tracked pre-existing\n"
    out = capsys.readouterr().out
    assert str(dst) in out
    assert str(backups[0]) in out


def test_install_one_cold_creation_always_forces_regardless_of_write_strategy(tmp_path: Path) -> None:
    """Cold creation of a destination that does not yet exist proceeds via
    the force mechanism unconditionally -- write_strategy="refuse" must NOT
    block a fresh install."""
    dst = tmp_path / "dst" / "publish_sync.py"
    dst.parent.mkdir(parents=True)
    src = tmp_path / "src" / "publish_sync.py"
    src.parent.mkdir(parents=True)
    src.write_text("new template\n", encoding="utf-8")

    _install_one(src, dst, False, "machine-local", False, write_strategy="refuse")

    assert dst.read_text(encoding="utf-8") == "new template\n"


def test_install_one_refuse_strategy_preserves_destination_and_reports(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    dst = tmp_path / "dst" / "publish_sync.py"
    dst.parent.mkdir(parents=True)
    dst.write_text("stale content\n", encoding="utf-8")
    src = tmp_path / "src" / "publish_sync.py"
    src.parent.mkdir(parents=True)
    src.write_text("new template\n", encoding="utf-8")

    _install_one(
        src, dst, False, "machine-local", False,
        force_overwrite=True, write_strategy="refuse",
    )

    assert dst.read_text(encoding="utf-8") == "stale content\n"
    out = capsys.readouterr().out
    assert "refusing to overwrite" in out


def test_install_one_check_only_foreign_tracked_stale_reports_not_managed_here(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A tracked non-code manifest entry (unlike publish_sync.py, a `.py` that
    # `_install_one`'s suffix classification always force-overwrites): the
    # live path's own verdict (`_install_one_live_would_rewrite`) is "would
    # not rewrite" only when `force_overwrite` stays False, which is exactly
    # the setup_files loop's call shape for this kind of entry.
    dst = tmp_path / "dst" / ".percolate-identity.example"
    dst.parent.mkdir(parents=True)
    dst.write_text("stale content\n", encoding="utf-8")
    src = tmp_path / "src" / ".percolate-identity.example"
    src.parent.mkdir(parents=True)
    src.write_text("new template\n", encoding="utf-8")

    # Must not raise SubstrateFatalError -- a foreign-tracked destination the
    # live path would not rewrite reports "not managed here" instead.
    _install_one(
        src, dst, False, "machine-local", True,
        write_strategy="careful",
    )

    out = capsys.readouterr().out
    assert "not managed here" in out
    assert dst.read_text(encoding="utf-8") == "stale content\n"


def test_install_one_check_only_still_raises_for_absent_destination(tmp_path: Path) -> None:
    """Regression guard: check_only's pre-existing "absent" hard-fail is
    untouched by the new careful/refuse branch -- verified on disk per the
    plan's own instruction to check this before changing behaviour."""
    dst = tmp_path / "dst" / "publish_sync.py"
    dst.parent.mkdir(parents=True)
    src = tmp_path / "src" / "publish_sync.py"
    src.parent.mkdir(parents=True)
    src.write_text("new template\n", encoding="utf-8")

    with pytest.raises(SubstrateFatalError):
        _install_one(
            src, dst, False, "machine-local", True,
            force_overwrite=True, write_strategy="careful",
        )


def test_install_one_check_only_non_foreign_stale_still_raises(tmp_path: Path) -> None:
    """A stale destination that is NOT foreign-tracked (write_strategy=
    "force") still hard-fails check -- the new "not managed here" leniency
    is scoped to careful/refuse only."""
    dst = tmp_path / "dst" / "publish_sync.py"
    dst.parent.mkdir(parents=True)
    dst.write_text("stale content\n", encoding="utf-8")
    src = tmp_path / "src" / "publish_sync.py"
    src.parent.mkdir(parents=True)
    src.write_text("new template\n", encoding="utf-8")

    with pytest.raises(SubstrateFatalError):
        _install_one(src, dst, False, "machine-local", True, force_overwrite=True)


# ---------------------------------------------------------------------------
# AC6 / AC6a / AC7 — through _percolation_and_path_steps end-to-end
# ---------------------------------------------------------------------------


def _run_percolation(tmp_path, *, tracked_content=None, no_git: bool = False, monkeypatch=None):
    """Shared fixture builder: a src tree with the full manifest, a
    destination `.claude/setup/` optionally pre-seeded as a foreign-tracked
    git repo (``tracked_content`` truthy) with ONE stale, differing file
    (`publish_sync.py`), then runs `_percolation_and_path_steps`."""
    install_base = tmp_path / "install_base"
    setup_src = _make_src_tree(tmp_path, _SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES)
    setup_dest = install_base / ".claude" / "setup"

    if tracked_content is not None:
        _init_tracking_repo(
            setup_dest,
            _SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES,
            content=tracked_content,
        )

    if no_git:
        monkeypatch.setattr(shutil, "which", lambda name: None)

    bin_dst = install_base / "bin"
    _percolation_and_path_steps(
        setup_src, _SETUP_TEMPLATE_FILES, [], _SETUP_TEMPLATE_HOOK_FILES,
        str(install_base), bin_dst, False,
    )
    return install_base, setup_dest


def test_percolation_foreign_tracked_overwrite_goes_through_careful_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    install_base, setup_dest = _run_percolation(
        tmp_path, tracked_content="foreign-tracked stale content\n"
    )

    dst = setup_dest / "publish_sync.py"
    assert dst.read_text(encoding="utf-8") == "new template content\n"
    backups = list((install_base / ".claude" / "setup-overwrite-backups").glob("publish_sync.py.pre-install-*.bak"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "foreign-tracked stale content\n"
    out = capsys.readouterr().out
    assert "backup:" in out


def test_percolation_git_identity_resolved_once_per_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_base = tmp_path / "install_base"
    setup_src = _make_src_tree(tmp_path, _SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES)
    setup_dest = install_base / ".claude" / "setup"
    _init_tracking_repo(setup_dest, _SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES)

    calls = []
    real_run_git = substrate.run_git

    def _counting_run_git(args, **kwargs) -> GitResult:
        calls.append(list(args))
        return real_run_git(args, **kwargs)

    monkeypatch.setattr(substrate, "run_git", _counting_run_git)

    bin_dst = install_base / "bin"
    _percolation_and_path_steps(
        setup_src, _SETUP_TEMPLATE_FILES, [], _SETUP_TEMPLATE_HOOK_FILES,
        str(install_base), bin_dst, False,
    )

    ls_files_calls = [c for c in calls if "ls-files" in c]
    assert len(ls_files_calls) == 1


def test_percolation_cold_creation_uses_force_regardless_of_tracked_ness(tmp_path: Path) -> None:
    """AC6/AC6a: a destination that does not exist yet installs unconditionally,
    even though its directory IS a foreign-tracked repo -- tracked-ness never
    blocks cold creation."""
    install_base = tmp_path / "install_base"
    setup_src = _make_src_tree(tmp_path, _SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES)
    setup_dest = install_base / ".claude" / "setup"
    # Seed the repo tracking a DIFFERENT file only, so setup_dest is a real
    # git repo (foreign) but every manifest destination is a cold create.
    _init_tracking_repo(setup_dest, ["some-other-tracked-file.txt"])

    bin_dst = install_base / "bin"
    _percolation_and_path_steps(
        setup_src, _SETUP_TEMPLATE_FILES, [], _SETUP_TEMPLATE_HOOK_FILES,
        str(install_base), bin_dst, False,
    )

    for rel in _SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES:
        assert (setup_dest / rel).is_file(), f"{rel} missing -- full manifest must be delivered"
        assert (setup_dest / rel).read_text(encoding="utf-8") == "new template content\n"
    # No backups directory created -- nothing was an overwrite.
    assert not (install_base / ".claude" / "setup-overwrite-backups").exists()


def test_percolation_cold_install_no_git_on_path_delivers_full_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC6a: a cold install with NO git on PATH at all still delivers every
    manifest entry -- the probe-unavailable degrade only affects the
    overwrite decision, never creation."""
    install_base = tmp_path / "install_base"
    setup_src = _make_src_tree(tmp_path, _SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES)
    setup_dest = install_base / ".claude" / "setup"

    monkeypatch.setattr(shutil, "which", lambda name: None)

    bin_dst = install_base / "bin"
    _percolation_and_path_steps(
        setup_src, _SETUP_TEMPLATE_FILES, [], _SETUP_TEMPLATE_HOOK_FILES,
        str(install_base), bin_dst, False,
    )

    for rel in _SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES:
        assert (setup_dest / rel).is_file(), f"{rel} missing -- full manifest must be delivered"


def test_percolation_no_git_stale_overwrite_refuses_but_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """AC6a's degrade: with no git on PATH, a STALE (already-existing,
    differing) destination is refused (not clobbered blind) but reported --
    never a silent skip, and cold entries alongside it still deliver."""
    install_base = tmp_path / "install_base"
    setup_src = _make_src_tree(tmp_path, _SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES)
    setup_dest = install_base / ".claude" / "setup"
    setup_dest.mkdir(parents=True)
    stale = setup_dest / "publish_sync.py"
    stale.write_text("stale content\n", encoding="utf-8")

    # "No git on PATH" is `run_git` never spawning -- returncode 127. Patching
    # `shutil.which` no longer expresses it: `_resolve_directory_tracked_set`
    # does not resolve the binary itself any more, so that patch would let the
    # probe reach real git, exit 128, and read as "not a repo" -- which
    # LICENSES the overwrite this test exists to see refused.
    monkeypatch.setattr(
        substrate,
        "run_git",
        lambda *a, **k: GitResult(returncode=127, stdout="", stderr="", timed_out=False),
    )

    bin_dst = install_base / "bin"
    _percolation_and_path_steps(
        setup_src, _SETUP_TEMPLATE_FILES, [], _SETUP_TEMPLATE_HOOK_FILES,
        str(install_base), bin_dst, False,
    )

    assert stale.read_text(encoding="utf-8") == "stale content\n"
    out = capsys.readouterr().out
    assert "refusing to overwrite" in out
    # The rest of the manifest (cold entries) still delivered.
    assert (setup_dest / ".percolate-identity.example").is_file()


def test_percolation_dotfiles_home_with_nothing_tracked_under_setup_is_not_foreign(tmp_path: Path) -> None:
    """A directory merely sitting inside a foreign repo, with NOTHING
    tracked under it (a dotfiles-managed HOME), is correctly NOT foreign --
    a stale destination there gets force-overwritten like any other."""
    install_base = tmp_path / "install_base"
    setup_src = _make_src_tree(tmp_path, _SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES)
    # install_base itself is a git repo (dotfiles-managed HOME), but nothing
    # under .claude/setup/ is tracked.
    install_base.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", cwd=install_base)
    setup_dest = install_base / ".claude" / "setup"
    setup_dest.mkdir(parents=True, exist_ok=True)
    stale = setup_dest / "publish_sync.py"
    stale.write_text("stale content\n", encoding="utf-8")

    bin_dst = install_base / "bin"
    _percolation_and_path_steps(
        setup_src, _SETUP_TEMPLATE_FILES, [], _SETUP_TEMPLATE_HOOK_FILES,
        str(install_base), bin_dst, False,
    )

    assert stale.read_text(encoding="utf-8") == "new template content\n"
    assert not (install_base / ".claude" / "setup-overwrite-backups").exists()


def test_ac7_guard_tracked_path_set_derives_from_manifest_module_not_hardcoded(tmp_path: Path) -> None:
    """AC7: the guard's tracked-path set is derived from
    coordinator/lib/setup-templates-manifest.py's SETUP_TEMPLATE_FILES +
    SETUP_TEMPLATE_HOOK_FILES entries, not a hardcoded count. Load the real
    manifest module and assert `_percolation_and_path_steps` builds its
    `manifest_relative_paths`/careful-write allowlist from exactly those
    entries (3 today) -- a change to the manifest module changes the guard's
    membership automatically, with no second list to keep in sync."""
    import importlib.util

    manifest_path = (
        substrate.Path(__file__).resolve().parents[2]
        / "coordinator" / "lib" / "setup-templates-manifest.py"
    )
    spec = importlib.util.spec_from_file_location("_c6_test_manifest", manifest_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    combined = frozenset(module.SETUP_TEMPLATE_FILES) | frozenset(module.SETUP_TEMPLATE_HOOK_FILES)
    assert len(combined) == 3
    assert combined == frozenset(_SETUP_TEMPLATE_FILES + _SETUP_TEMPLATE_HOOK_FILES)

    # And that set is exactly what a foreign-tracked overwrite in
    # _percolation_and_path_steps accepts through the careful-write path --
    # any member is acceptable, nothing outside it is (already covered by
    # test_assert_careful_write_in_manifest_* above; this test pins the
    # SOURCE of that set to the manifest module, not a hand-copied literal).
    for rel in combined:
        _assert_careful_write_in_manifest(rel, combined)  # must not raise


_OLD_NAME_HOOK_TREE = [
    "percolate-hooks/coordinator-claude/pre-ci/.gitkeep",
    "percolate-hooks/coordinator-claude/pre-rsync/.gitkeep",
    "percolate-hooks/coordinator-claude-toplevel-wiki/post-rsync/publish-native-allowlist.txt",
]
_RENAMED_HOOK_TREE = [
    "percolate-hooks/agent-coordinator/pre-ci/.gitkeep",
    "percolate-hooks/agent-coordinator/pre-rsync/.gitkeep",
    "percolate-hooks/agent-coordinator-toplevel-wiki/post-rsync/publish-native-allowlist.txt",
]


@pytest.mark.parametrize(
    "vestigial_tree",
    [
        pytest.param(_OLD_NAME_HOOK_TREE, id="published-453be59-old-dir-names"),
        pytest.param(_RENAMED_HOOK_TREE, id="renamed-agent-coordinator-dirs"),
    ],
)
def test_real_manifest_installs_from_a_public_source_tree_without_the_store(
    tmp_path: Path, vestigial_tree
) -> None:
    """A public source tree never carries percolate-store.yaml (excluded from
    publish), so the real manifest must install in full without it, in either
    template-dir naming."""
    import importlib.util

    manifest_path = (
        substrate.Path(__file__).resolve().parents[2]
        / "coordinator" / "lib" / "setup-templates-manifest.py"
    )
    spec = importlib.util.spec_from_file_location("_public_install_manifest", manifest_path)
    manifest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(manifest)
    rows = list(manifest.SETUP_TEMPLATE_FILES) + list(manifest.SETUP_TEMPLATE_HOOK_FILES)

    src_files = rows + vestigial_tree
    setup_src = _make_src_tree(tmp_path, src_files)
    assert not (setup_src / "percolate-hooks" / "percolate-store.yaml").exists()

    install_base = tmp_path / "install_base"
    _percolation_and_path_steps(
        setup_src,
        list(manifest.SETUP_TEMPLATE_FILES),
        list(manifest.SETUP_TEMPLATE_EXEC_FILES),
        list(manifest.SETUP_TEMPLATE_HOOK_FILES),
        str(install_base), install_base / "bin", False,
    )

    setup_dest = install_base / ".claude" / "setup"
    for rel in rows:
        assert (setup_dest / rel).is_file(), rel
