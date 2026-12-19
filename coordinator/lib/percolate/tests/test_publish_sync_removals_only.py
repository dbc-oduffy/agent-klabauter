"""`removals_only` on `sync_mirror` / `sync_flat_mirror`: a dry run that decides removals and compares no content."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_COORDINATOR_LIB = Path(__file__).resolve().parents[2]
if str(_COORDINATOR_LIB) not in sys.path:
    sys.path.insert(0, str(_COORDINATOR_LIB))

from percolate import publish_sync  # noqa: E402


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _ignore(tmp_path: Path, *patterns: str):
    ignore_file = tmp_path / ".percolate-ignore"
    ignore_file.write_text("\n".join(patterns) + "\n", encoding="utf-8")
    return publish_sync.load_ignore(ignore_file)


def _mirror_tree(tmp_path: Path) -> "tuple[Path, Path]":
    """Changed (same size, other bytes), added, ignored, renamed and orphaned files, top level and nested."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    _write(src, "top-changed.txt", "aaaa")
    _write(dst, "top-changed.txt", "bbbb")
    _write(src, "top-added.txt", "new")
    _write(dst, "top-orphan.txt", "gone")
    _write(src, "p1/changed.txt", "1111")
    _write(dst, "p1/changed.txt", "2222")
    _write(src, "p1/added.txt", "new")
    _write(src, "p1/ignored.txt", "src side")
    _write(dst, "p1/ignored.txt", "dst side, kept")
    _write(dst, "p1/renamed-out.txt", "engine renamed")
    _write(dst, "p1/orphan.txt", "gone")
    _write(dst, "p1/deep/orphan2.txt", "gone")
    _write(src, "p1/same.txt", "same")
    _write(dst, "p1/same.txt", "same")
    _write(src, "p2/keep.txt", "keep")
    _write(dst, "p2/keep.txt", "keep")
    _write(dst, "p3/lost.txt", "orphan dir")
    return src, dst


def _run_mirror(src: Path, dst: Path, ignore, **kw):
    removed: "set[str]" = set()
    changed: "set[str]" = set()
    publish_sync.reset_full_compares()
    result = publish_sync.sync_mirror(
        src, dst, ignore, True,
        removed_sink=removed, changed_paths=changed,
        sweep_top_level_orphans=True, renamed_file_names=frozenset({"renamed-out.txt"}),
        **kw,
    )
    return result, removed, changed, publish_sync.FULL_COMPARES


def _snapshot(root: Path) -> "dict[str, str]":
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8") for p in sorted(root.rglob("*")) if p.is_file()}


def test_mirror_removed_set_equals_the_full_dry_run_and_compares_nothing(tmp_path, capsys):
    src, dst = _mirror_tree(tmp_path)
    ignore = _ignore(tmp_path, "p1/ignored.txt")
    before = _snapshot(dst)

    (full_synced, full_removed_n), full_removed, full_changed, full_compares = _run_mirror(src, dst, ignore)
    capsys.readouterr()
    (_synced, removed_n), removed, changed, compares = _run_mirror(src, dst, ignore, removals_only=True)
    out = capsys.readouterr().out

    assert full_compares > 0 and full_changed and full_synced > 0
    assert compares == 0
    assert removed == full_removed == {"top-orphan.txt", "p1/orphan.txt", "p1/deep/orphan2.txt", "p3/lost.txt"}
    assert removed_n == full_removed_n
    assert changed == set()
    assert "NEW:" not in out and "UPDATE:" not in out and "REMOVE" in out
    assert _snapshot(dst) == before


def test_mirror_only_paths_removals_only_equals_the_full_dry_run(tmp_path):
    src, dst = _mirror_tree(tmp_path)
    ignore = _ignore(tmp_path, "p1/ignored.txt")
    only = ["p1/changed.txt", "p1/added.txt", "p1/ignored.txt", "p1/orphan.txt", "p1/renamed-out.txt", "p1/deep/orphan2.txt"]

    _, full_removed, _, full_compares = _run_mirror(src, dst, ignore, only_paths=only)
    _, removed, changed, compares = _run_mirror(src, dst, ignore, only_paths=only, removals_only=True)

    assert full_compares > 0
    assert compares == 0 and changed == set()
    assert removed == full_removed == {"p1/orphan.txt", "p1/deep/orphan2.txt"}


def test_flat_removed_set_equals_the_full_dry_run_and_compares_nothing(tmp_path, capsys):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _write(src, "changed.txt", "aaaa")
    _write(dst, "changed.txt", "bbbb")
    _write(src, "added.txt", "new")
    _write(src, "ignored.txt", "src")
    _write(dst, "ignored.txt", "dst")
    _write(dst, "renamed-out.txt", "x")
    _write(dst, "orphan.txt", "gone")
    ignore = _ignore(tmp_path, "ignored.txt")

    def run(**kw):
        removed: "set[str]" = set()
        changed: "set[str]" = set()
        publish_sync.reset_full_compares()
        result = publish_sync.sync_flat_mirror(
            src, dst, ignore, True, removed_sink=removed, changed_paths=changed,
            renamed_file_names=frozenset({"renamed-out.txt"}), **kw,
        )
        return result, removed, changed, publish_sync.FULL_COMPARES

    (_s, full_n), full_removed, full_changed, full_compares = run()
    capsys.readouterr()
    (_s2, n), removed, changed, compares = run(removals_only=True)
    out = capsys.readouterr().out

    assert full_compares > 0 and full_changed
    assert compares == 0 and changed == set()
    assert removed == full_removed == {"orphan.txt"} and n == full_n
    assert "NEW:" not in out and "UPDATE:" not in out


@pytest.mark.parametrize("fn", ["sync_mirror", "sync_flat_mirror"])
def test_removals_only_without_dry_run_raises_and_touches_nothing(tmp_path, fn):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _write(src, "a.txt", "a")
    _write(dst, "orphan.txt", "gone")
    before = _snapshot(dst)

    with pytest.raises(ValueError, match="removals_only"):
        getattr(publish_sync, fn)(src, dst, publish_sync.load_ignore(None), False, removals_only=True)

    assert _snapshot(dst) == before


def _abort_kind(call):
    try:
        call()
    except BaseException as exc:  # noqa: BLE001 -- the comparison is which refusal fired
        return type(exc), getattr(exc, "code", None)
    return None


def test_an_empty_source_aborts_the_same_way_in_both_modes(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src / "p1").mkdir(parents=True)
    _write(dst, "p1/lost.txt", "x")
    ignore = publish_sync.load_ignore(None)

    def run(**kw):
        return publish_sync.sync_mirror(src, dst, ignore, True, enforce_guards=True, **kw)

    full = _abort_kind(run)
    assert full is not None and full[0] is publish_sync.EmptySourceMassDeleteError
    assert _abort_kind(lambda: run(removals_only=True)) == full


def test_a_top_level_orphan_dir_abort_is_the_same_in_both_modes(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _write(src, "p1/a.txt", "a")
    _write(dst, "p1/a.txt", "a")
    _write(dst, "dropped/b.txt", "b")
    ignore = publish_sync.load_ignore(None)

    def run(**kw):
        return publish_sync.sync_mirror(src, dst, ignore, True, enforce_guards=True, **kw)

    full = _abort_kind(run)
    assert full == (SystemExit, 3)
    assert _abort_kind(lambda: run(removals_only=True)) == full


def test_a_flat_empty_source_aborts_the_same_way_in_both_modes(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    _write(dst, "lost.txt", "x")
    ignore = publish_sync.load_ignore(None)

    def run(**kw):
        return publish_sync.sync_flat_mirror(src, dst, ignore, True, enforce_guards=True, **kw)

    full = _abort_kind(run)
    assert full is not None and full[0] is publish_sync.EmptySourceMassDeleteError
    assert _abort_kind(lambda: run(removals_only=True)) == full
