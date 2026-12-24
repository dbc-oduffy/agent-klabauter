"""A wiki page the source deleted inside the synced range is removed at the dest, so Step 2c passes.

Fixture: a throwaway source repo whose commit deletes seed-absent wiki pages, a dest worktree still
holding them, and a seed manifest that omits them. The wiki row's removals come from the real
`publish._staged_removed_dest_rels` and `publish._report_staged_diff`, run through
`publish._assemble_root_union` (warm or cold round); the union's deletions are applied to the dest,
and `percolate-round._wiki_seed_mismatch` reads the result.

Run: python -m pytest coordinator/bin/tests/test_percolate_round_wiki_row_carries_source_deletions.py -q
"""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
_WIKI_REL = "docs/wiki"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _BIN_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load("publish_wiki_row_source_deletions_under_test", "publish.py")
percolate_round = _load("percolate_round_wiki_row_source_deletions_under_test", "percolate-round.py")

_KEPT = ("index.md", "guide/overview.md")
_DELETED = ("upgrading-to-v3.md", "install-playbook-rationale/changelog-history.md")
_IGNORE = "upgrading-to-v3.md\ninstall-playbook-rationale/\n"


def _git(args, cwd: Path) -> None:
    git_setup.run(
        ["git", "-c", "user.email=a@b.c", "-c", "user.name=a", *args],
        cwd=str(cwd), capture_output=True, text=True, check=True, **_NO_WINDOW,
    )


def _write(root: Path, rel: str, text: "str | None" = None) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{rel}\n" if text is None else text, encoding="utf-8")


def _source_repo(tmp_path: Path, ignore: str) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-q"], src)
    for name in (*_KEPT, *_DELETED):
        _write(src, f"{_WIKI_REL}/{name}")
    _git(["add", "-A"], src)
    _git(["commit", "-q", "-m", "pre-range"], src)
    for name in _DELETED:
        (src / _WIKI_REL / name).unlink()
    if ignore:
        _write(src, f"{_WIKI_REL}/.percolate-ignore", ignore)
    _git(["add", "-A"], src)
    _git(["commit", "-q", "-m", "delete seed-absent wiki pages"], src)
    return src


def _dest_at_pre_range_sync(tmp_path: Path) -> Path:
    dest = tmp_path / "dest"
    for name in (*_KEPT, *_DELETED):
        _write(dest, f"docs/wiki/{name}")
    return dest


def _percolate_root_with_seed(tmp_path: Path) -> Path:
    root = tmp_path / "percolate-root"
    (root / "coordinator" / "schemas").mkdir(parents=True)
    (root / "coordinator" / "schemas" / "seed-wikis.json").write_text(
        json.dumps({"schema_version": 1, "seed_wikis": sorted(_KEPT)}), encoding="utf-8"
    )
    return root


def _drive_wiki_row(
    monkeypatch, tmp_path: Path, src: Path, dest: Path, *, warm: bool, mode: str = "mirror",
    allowlist_dropped: bool = False, own_repo: "Path | None" = None,
):
    publish._bootstrap_engine()
    import percolate.publish_sync as publish_sync

    union = tmp_path / "union"
    union.mkdir()
    staging = tmp_path / "staging"
    for name in _KEPT:
        _write(staging, name)
    monkeypatch.setattr(publish, "_source_repo", lambda: own_repo or src)
    monkeypatch.setattr(publish, "_row_publish_form", lambda _ctx: None)
    monkeypatch.setattr(publish, "_create_publish_staging_dir", lambda _root: union)
    monkeypatch.setattr(publish, "_head_tree_blob_shas", lambda _root: {})
    monkeypatch.setattr(publish, "_source_declared_modes", lambda *a, **k: {})
    monkeypatch.setattr(publish, "_ignore_reaped_dest_rels", lambda *a, **k: frozenset())
    monkeypatch.setattr(publish, "_reconcile_stale_shipped_dest", lambda *a, **k: None)
    monkeypatch.setattr(
        publish, "_surviving_writes", lambda _root, entries, deletions, *a, **k: (dict(entries), list(deletions))
    )
    source_dir = src / "coordinator" / _WIKI_REL if allowlist_dropped else src / _WIKI_REL
    target = SimpleNamespace(
        name="agent-coordinator-toplevel-wiki",
        mode=mode,
        dest_dir=dest / "docs" / "wiki",
        source_dir=source_dir,
        allowlist="index.md,guide" if allowlist_dropped else "",
        source_map=f"{src / _WIKI_REL}=index.md,guide" if allowlist_dropped else "",
    )
    out = io.StringIO()
    removed_dest_rels = publish._staged_removed_dest_rels(
        target, SimpleNamespace(store=None), publish_sync, target.source_dir, staging, target.source_dir,
        frozenset(_DELETED), set(), publish.RunTotals(), out=out,
    )
    _changed, removed = publish._report_staged_diff(
        staging, target.dest_dir, removed_dest_rels, publish.RunTotals(), out=out
    )
    staged = SimpleNamespace(staging_dir=staging, row_removed_files=set(removed), seed_manifest=None)
    plan = publish._RootPlan(
        cold=None if warm else object(), warm=object() if warm else None,
        toplevel=None, head="h", signature=None,
    )
    return publish._assemble_root_union(
        dest, plan, [(target, staged)], root_targets=[], succeeded_row_names=[],
        rows_feeding_root=None, round_pinned_shas={},
    )


def _step_2c(root: Path, dest: Path):
    return percolate_round._wiki_seed_mismatch(str(root), "agent-coordinator", str(dest))


def _apply_and_check(result, dest: Path, root: Path, gate_output: str) -> None:
    expected = {f"docs/wiki/{name}" for name in _DELETED}
    assert expected <= set(result.deletions), (
        f"the wiki row dropped source-deleted pages {sorted(expected - set(result.deletions))}; "
        f"deletions carried: {sorted(result.deletions)}; gate output: {gate_output!r}"
    )
    for rel in result.deletions:
        (dest / rel).unlink(missing_ok=True)
    for name in _DELETED:
        assert not (dest / "docs" / "wiki" / name).exists()
    assert _step_2c(root, dest) == ([], [], len(_KEPT))


def test_the_removal_side_flag_is_on():
    assert percolate_round._REMOVAL_SIDE_ENABLED is True


@pytest.mark.parametrize("warm", [True, False], ids=["warm", "cold"])
def test_source_deleted_wiki_pages_the_ignore_file_covers_are_kept(monkeypatch, tmp_path, capsys, warm):
    src = _source_repo(tmp_path, _IGNORE)
    dest = _dest_at_pre_range_sync(tmp_path)
    root = _percolate_root_with_seed(tmp_path)

    result = _drive_wiki_row(monkeypatch, tmp_path, src, dest, warm=warm)

    assert not {f"docs/wiki/{name}" for name in _DELETED} & set(result.deletions)
    assert _step_2c(root, dest) == (sorted(_DELETED), [], len(_KEPT) + len(_DELETED))


@pytest.mark.parametrize("warm", [True, False], ids=["warm", "cold"])
def test_source_deleted_wiki_pages_without_an_ignore_entry_are_removed(monkeypatch, tmp_path, capsys, warm):
    src = _source_repo(tmp_path, "")
    dest = _dest_at_pre_range_sync(tmp_path)
    root = _percolate_root_with_seed(tmp_path)

    result = _drive_wiki_row(monkeypatch, tmp_path, src, dest, warm=warm)

    _apply_and_check(result, dest, root, capsys.readouterr().out)


def test_a_dest_page_this_source_never_shipped_is_still_kept_on_a_cold_round(monkeypatch, tmp_path, capsys):
    src = _source_repo(tmp_path, "")
    dest = _dest_at_pre_range_sync(tmp_path)
    _write(dest, "docs/wiki/another-publishers-page.md")
    staging_removals = publish._staged_removed_dest_rels

    def _with_foreign_removal(*args, **kwargs):
        return frozenset(staging_removals(*args, **kwargs)) | {"another-publishers-page.md"}

    monkeypatch.setattr(publish, "_staged_removed_dest_rels", _with_foreign_removal)

    result = _drive_wiki_row(monkeypatch, tmp_path, src, dest, warm=False)

    assert "docs/wiki/another-publishers-page.md" not in result.deletions
    assert "keeping 1 destination path(s) this repo never shipped" in capsys.readouterr().out


def test_allowlist_dropped_wiki_pages_are_removed_so_step_2c_passes(monkeypatch, tmp_path, capsys):
    """The live defect shape: the allowlist drops the deleted pages, `source_map` routes the row, and
    `source_dir` is not where they shipped from, so `_removal_source_roots` takes its fallback branch.
    Step 2c's seed check fails on the unremoved dest and passes once the union's deletions are applied."""
    src = _source_repo(tmp_path, "")
    dest = _dest_at_pre_range_sync(tmp_path)
    root = _percolate_root_with_seed(tmp_path)
    assert _step_2c(root, dest) == (sorted(_DELETED), [], len(_KEPT) + len(_DELETED))

    result = _drive_wiki_row(monkeypatch, tmp_path, src, dest, warm=False, allowlist_dropped=True)

    _apply_and_check(result, dest, root, capsys.readouterr().out)


def test_allowlist_dropped_wiki_pages_stay_when_only_the_row_source_dir_is_consulted(
    monkeypatch, tmp_path, capsys
):
    src = _source_repo(tmp_path, "")
    dest = _dest_at_pre_range_sync(tmp_path)
    root = _percolate_root_with_seed(tmp_path)
    monkeypatch.setattr(
        publish, "_removal_source_roots", lambda target, rel: [publish._removal_source_root(target, rel)]
    )

    result = _drive_wiki_row(monkeypatch, tmp_path, src, dest, warm=False, allowlist_dropped=True)

    assert not {f"docs/wiki/{name}" for name in _DELETED} & set(result.deletions)
    assert _step_2c(root, dest) == (sorted(_DELETED), [], len(_KEPT) + len(_DELETED))


def _own_repo(tmp_path: Path) -> Path:
    """A git repo that is the round's `_source_repo()` but holds none of the wiki row's history."""
    own = tmp_path / "own"
    own.mkdir()
    _git(["init", "-q"], own)
    _write(own, "README.md")
    _git(["add", "-A"], own)
    _git(["commit", "-q", "-m", "own"], own)
    return own


def test_cold_round_reads_deletions_from_the_row_sources_own_repo(monkeypatch, tmp_path, capsys):
    """The live defect: the wiki row's source is a toplevel other than `_source_repo()`, and the
    deletion commit lives there. The cold filter must read that repo's history."""
    src = _source_repo(tmp_path, "")
    own = _own_repo(tmp_path)
    dest = _dest_at_pre_range_sync(tmp_path)
    root = _percolate_root_with_seed(tmp_path)

    result = _drive_wiki_row(monkeypatch, tmp_path, src, dest, warm=False, allowlist_dropped=True, own_repo=own)

    _apply_and_check(result, dest, root, capsys.readouterr().out)


def test_a_dest_page_no_source_repo_shipped_is_kept_when_the_row_source_is_foreign(monkeypatch, tmp_path, capsys):
    src = _source_repo(tmp_path, "")
    own = _own_repo(tmp_path)
    dest = _dest_at_pre_range_sync(tmp_path)
    _write(dest, "docs/wiki/another-publishers-page.md")
    staging_removals = publish._staged_removed_dest_rels
    monkeypatch.setattr(
        publish, "_staged_removed_dest_rels",
        lambda *a, **k: frozenset(staging_removals(*a, **k)) | {"another-publishers-page.md"},
    )

    result = _drive_wiki_row(monkeypatch, tmp_path, src, dest, warm=False, allowlist_dropped=True, own_repo=own)

    assert "docs/wiki/another-publishers-page.md" not in result.deletions
    assert {f"docs/wiki/{name}" for name in _DELETED} <= set(result.deletions)


def test_deletion_history_is_one_log_spawn_per_distinct_source_repo(monkeypatch, tmp_path):
    src = _source_repo(tmp_path, "")
    own = _own_repo(tmp_path)
    monkeypatch.setattr(publish, "_source_repo", lambda: own)
    logs = []
    real = publish._git_capture

    def _recording(path, *args):
        if args and args[0] == "log":
            logs.append(Path(path).resolve())
        return real(path, *args)

    monkeypatch.setattr(publish, "_git_capture", _recording)
    rows = [
        SimpleNamespace(name=f"row{i}", source_dir=src / _WIKI_REL / sub, allowlist="", source_map="")
        for i, sub in enumerate(("", "guide", "install-playbook-rationale"))
    ]

    publish._source_deleted_paths(rows)

    assert logs == [src.resolve()]
