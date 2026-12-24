"""coordinator/bin/tests/test_publish_dest_declared_ref.py — C8
(docs/plans/2026-08-15-klabauter-release-channels.md): `publish.py` refuses
to dispatch a row when its dest's checked-out branch doesn't match the row's
declared `publish.mirrors.<key>.track_ref` (C9). DoE's highest-severity
finding: nothing on the copy path previously asserted the dest's checked-out
branch, so a publish intended for one branch could land silently on whatever
happened to be checked out, and under whole-box dogfooding a mis-targeted
publish poisons every session running the published engine at once.

Exercises `assert_dest_on_declared_ref` (the row-level gate) directly for the
comparison/default/normalization/out-of-scope properties, and drives
`process_target`'s real call site to pin the load-bearing PLACEMENT property:
the refusal fires before the one-shot `repo-cut` bootstrap, `_ensure_dest_ready`'s
mkdir, and `dispatch_mirror_like` — never after a copy has already run.

Uses a non-klabauter row key throughout (`some-other-mirror`) so the test
itself would fail if the check were ever special-cased to klabauter.

Run: python -m pytest coordinator/bin/tests/test_publish_dest_declared_ref.py -q -p no:cacheprovider --maxfail=1
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
]

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(*args: str, cwd: Path) -> None:
    git_setup.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        check=True,
        creationflags=_NO_WINDOW,
    )


def _init_git_repo(root: Path, *, branch: str = "main") -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git("init", "-b", branch, cwd=root)
    _git("config", "user.email", "publish-dest-declared-ref-test@agent-klabauter.test", cwd=root)
    _git("config", "user.name", "Publish Dest Declared Ref Test", cwd=root)
    _git("config", "commit.gpgsign", "false", cwd=root)
    keeper = root / ".gitkeep"
    keeper.write_text("", encoding="utf-8")
    _git("add", ".gitkeep", cwd=root)
    _git("commit", "-m", "chore: init", cwd=root)


def _load_publish_module():
    spec = importlib.util.spec_from_file_location(
        "publish_dest_declared_ref_under_test", _BIN_DIR / "publish.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()

_ROW_KEY = "some-other-mirror"


def _write_registry(registry_dir: Path, *, dest: Path, track_ref: str | None) -> None:
    registry_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "[publish.mirrors]",
        f'"{_ROW_KEY}.path" = "{dest.as_posix()}"',
    ]
    if track_ref is not None:
        lines.append(f'"{_ROW_KEY}.track_ref" = "{track_ref}"')
    (registry_dir / "registry.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _make_target(name: str, source_dir: Path, dest_dir: Path) -> "publish.ResolvedTarget":
    return publish.ResolvedTarget(
        name=name,
        mode="mirror",
        source_dir=source_dir,
        dest_dir=dest_dir,
    )


def test_dest_on_declared_ref_proceeds(tmp_path, monkeypatch):
    dest = tmp_path / "dest"
    _init_git_repo(dest, branch="candidate")
    registry_dir = tmp_path / "registry"
    _write_registry(registry_dir, dest=dest, track_ref="candidate")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir))

    target = _make_target("row-match", tmp_path / "src", dest)
    totals = publish.RunTotals()

    assert publish.assert_dest_on_declared_ref(target, totals) is True


def test_dest_mismatch_refuses_and_names_both_refs(tmp_path, monkeypatch, capsys):
    dest = tmp_path / "dest"
    _init_git_repo(dest, branch="main")
    registry_dir = tmp_path / "registry"
    _write_registry(registry_dir, dest=dest, track_ref="candidate")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir))

    target = _make_target("row-mismatch", tmp_path / "src", dest)
    totals = publish.RunTotals()

    result = publish.assert_dest_on_declared_ref(target, totals)
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    assert result is False
    assert "candidate" in combined
    assert "main" in combined


def test_dest_mismatch_names_track_ref_and_the_checkout_fix(tmp_path, monkeypatch, capsys):
    """BV-20260927-05 fix 5: the refusal must name the declared `track_ref`
    key explicitly and the literal `git checkout` command that resolves it —
    not just the two bare branch names, which left an operator to work out
    the fix by hand."""
    dest = tmp_path / "dest"
    _init_git_repo(dest, branch="main")
    registry_dir = tmp_path / "registry"
    _write_registry(registry_dir, dest=dest, track_ref="candidate")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir))

    target = _make_target("row-mismatch", tmp_path / "src", dest)
    totals = publish.RunTotals()

    result = publish.assert_dest_on_declared_ref(target, totals)
    combined = capsys.readouterr().err

    assert result is False
    assert "track_ref" in combined
    assert f"git -C {dest} checkout candidate" in combined


def test_absent_track_ref_follows_source_branch_head(tmp_path, monkeypatch):
    """An absent `track_ref` follows the HEAD of the source branch being
    percolated, never a fixed `main`."""
    src = tmp_path / "src"
    _init_git_repo(src, branch="feature/x")
    registry_dir = tmp_path / "registry"

    dest_ok = tmp_path / "dest-ok"
    _init_git_repo(dest_ok, branch="feature/x")
    _write_registry(registry_dir, dest=dest_ok, track_ref=None)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir))
    assert publish.assert_dest_on_declared_ref(
        _make_target("row-follow-ok", src, dest_ok), publish.RunTotals()
    ) is True

    dest_main = tmp_path / "dest-main"
    _init_git_repo(dest_main, branch="main")
    _git("branch", "feature/x", cwd=dest_main)
    _write_registry(registry_dir, dest=dest_main, track_ref=None)
    assert publish.assert_dest_on_declared_ref(
        _make_target("row-follow-main", src, dest_main), publish.RunTotals()
    ) is False


def test_declared_track_ref_wins_over_source_branch_head(tmp_path, monkeypatch):
    src = tmp_path / "src"
    _init_git_repo(src, branch="feature/x")
    dest = tmp_path / "dest"
    _init_git_repo(dest, branch="feature/x")
    registry_dir = tmp_path / "registry"
    _write_registry(registry_dir, dest=dest, track_ref="origin/staging")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir))

    assert publish.assert_dest_on_declared_ref(
        _make_target("row-declared-wins", src, dest), publish.RunTotals()
    ) is False


def test_absent_track_ref_without_source_head_falls_back_to_remote_default(tmp_path, monkeypatch):
    """A source with no readable branch HEAD (not a repo, or a detached CI
    checkout) falls back to the dest's remote default, then `origin/main`."""
    dest_ok = tmp_path / "dest-ok"
    _init_git_repo(dest_ok, branch="main")
    registry_dir = tmp_path / "registry"
    _write_registry(registry_dir, dest=dest_ok, track_ref=None)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir))

    target_ok = _make_target("row-default-ok", tmp_path / "src", dest_ok)
    totals = publish.RunTotals()
    assert publish.assert_dest_on_declared_ref(target_ok, totals) is True

    dest_bad = tmp_path / "dest-bad"
    _init_git_repo(dest_bad, branch="candidate")
    registry_dir_bad = tmp_path / "registry-bad"
    _write_registry(registry_dir_bad, dest=dest_bad, track_ref=None)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir_bad))

    target_bad = _make_target("row-default-bad", tmp_path / "src", dest_bad)
    assert publish.assert_dest_on_declared_ref(target_bad, totals) is False


def test_origin_prefixed_track_ref_normalizes_and_matches(tmp_path, monkeypatch):
    dest = tmp_path / "dest"
    _init_git_repo(dest, branch="candidate")
    registry_dir = tmp_path / "registry"
    _write_registry(registry_dir, dest=dest, track_ref="origin/candidate")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir))

    target = _make_target("row-origin-form", tmp_path / "src", dest)
    totals = publish.RunTotals()

    assert publish.assert_dest_on_declared_ref(target, totals) is True


def test_unregistered_dest_proceeds(tmp_path, monkeypatch):
    dest = tmp_path / "dest"
    _init_git_repo(dest, branch="whatever")
    registry_dir = tmp_path / "registry"
    registry_dir.mkdir(parents=True, exist_ok=True)
    (registry_dir / "registry.toml").write_text(
        '[publish.mirrors]\n"unrelated-key.path" = "/nowhere"\n', encoding="utf-8"
    )
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir))

    target = _make_target("row-unregistered", tmp_path / "src", dest)
    totals = publish.RunTotals()

    assert publish.assert_dest_on_declared_ref(target, totals) is True


def test_gate_placement_precedes_every_write(tmp_path, monkeypatch):
    dest = tmp_path / "dest"
    _init_git_repo(dest, branch="main")
    src = tmp_path / "src"
    src.mkdir(parents=True, exist_ok=True)

    registry_dir = tmp_path / "registry"
    _write_registry(registry_dir, dest=dest, track_ref="candidate")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir))

    def _fake_run_pre_sync_gates(target, *_args, **_kwargs):
        raise AssertionError("the pre-sync gates must not run after C8 refuses the row")

    monkeypatch.setattr(publish, "run_pre_sync_gates", _fake_run_pre_sync_gates)

    def _fail_ensure_dest_ready(*_args, **_kwargs):
        raise AssertionError("_ensure_dest_ready must not run after C8 refuses the row")

    monkeypatch.setattr(publish, "_ensure_dest_ready", _fail_ensure_dest_ready)

    def _fail_dispatch_mirror_like(*_args, **_kwargs):
        raise AssertionError("dispatch_mirror_like must not run after C8 refuses the row")

    monkeypatch.setattr(publish, "dispatch_mirror_like", _fail_dispatch_mirror_like)

    dest_files_before = sorted(p.relative_to(dest) for p in dest.rglob("*"))

    target = _make_target("row-placement", src, dest)
    totals = publish.RunTotals()
    engine_ctx = object()

    publish.process_target(
        target,
        tmp_path,
        totals,
        identity_file_exists=False,
        identity=None,
        dry_run=False,
        engine_ctx=engine_ctx,
    )

    dest_files_after = sorted(p.relative_to(dest) for p in dest.rglob("*"))
    assert dest_files_after == dest_files_before, (
        "dest must not have been written to after the row was refused"
    )
    assert totals.processed == 0


def test_check_is_generic_across_row_keys(tmp_path, monkeypatch, capsys):
    key = "yet-another-mirror"
    dest = tmp_path / "dest"
    _init_git_repo(dest, branch="release")
    registry_dir = tmp_path / "registry"
    registry_dir.mkdir(parents=True, exist_ok=True)
    (registry_dir / "registry.toml").write_text(
        "[publish.mirrors]\n"
        f'"{key}.path" = "{dest.as_posix()}"\n'
        f'"{key}.track_ref" = "staging"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir))

    target = _make_target("row-generic", tmp_path / "src", dest)
    totals = publish.RunTotals()

    result = publish.assert_dest_on_declared_ref(target, totals)
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    assert result is False
    assert "staging" in combined
    assert "release" in combined
    assert key in combined


def _engine_setup_dir(tmp_path: Path) -> Path:
    setup_dir = tmp_path / "setup"
    setup_dir.mkdir(parents=True, exist_ok=True)
    (setup_dir / "publish-targets.portable").write_text(
        f"engine-row|mirror|publish-mirror:{_ROW_KEY}|coordinator_core|coordinator_core||\n",
        encoding="utf-8",
    )
    return setup_dir


@pytest.mark.parametrize(
    ("source_branch", "branch", "track_ref", "accepted"),
    [
        (None, "main", None, False),
        (None, "candidate", None, True),
        ("main", "candidate", None, True),
        ("main", "main", None, False),
        ("feature/x", "feature/x", None, True),
        ("feature/x", "candidate", None, True),
        (None, "main", "origin/main", False),
        ("main", "main", "origin/main", False),
        (None, "candidate", "origin/candidate", True),
    ],
)
def test_engine_mirror_never_publishes_to_main(
    tmp_path, monkeypatch, capsys, source_branch, branch, track_ref, accepted
):
    """An engine mirror follows the source branch HEAD like any mirror, but
    never lands on main (only promotion moves it): a source on main, or one
    with no readable HEAD, resolves to candidate."""
    monkeypatch.delenv("PORTABLE_TARGETS_FILE", raising=False)
    src = tmp_path / "src"
    if source_branch is not None:
        _init_git_repo(src, branch=source_branch)
    dest = tmp_path / "dest"
    _init_git_repo(dest, branch=branch)
    registry_dir = tmp_path / "registry"
    _write_registry(registry_dir, dest=dest, track_ref=track_ref)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir))

    target = _make_target("row-engine", src, dest)
    result = publish.assert_dest_on_declared_ref(
        target, publish.RunTotals(), setup_dir=_engine_setup_dir(tmp_path)
    )
    combined = "".join(capsys.readouterr())

    assert result is accepted
    if not accepted:
        assert branch in combined


def test_absent_track_ref_ignores_a_source_branch_the_dest_never_carried(tmp_path, monkeypatch):
    """A source work branch the mirror has no ref for is not a branch it can
    check out: the dest keeps its standing channel instead of being refused."""
    src = tmp_path / "src"
    _init_git_repo(src, branch="work/box/2026-10-02")
    dest = tmp_path / "dest"
    _init_git_repo(dest, branch="main")
    registry_dir = tmp_path / "registry"
    _write_registry(registry_dir, dest=dest, track_ref=None)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir))
    assert publish.assert_dest_on_declared_ref(
        _make_target("row-unknown-branch", src, dest), publish.RunTotals()
    ) is True
