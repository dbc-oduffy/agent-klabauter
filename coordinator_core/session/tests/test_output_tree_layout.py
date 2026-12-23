"""Tests for session/output_tree_layout: rows, repo layout file, shard rule, locate, listing."""

from __future__ import annotations

import pytest

from coordinator_core.session import output_tree_layout as otl
from pathlib import Path


def test_shard_path_rules() -> None:
    assert otl.shard_path("docs/plans", "2026-11-03-foo.md") == "docs/plans/2026-11/2026-11-03-foo.md"
    assert otl.shard_path("docs/delivery", "ask-20261103T072346-abc.md") == "docs/delivery/2026-11/ask-20261103T072346-abc.md"
    assert otl.shard_path("docs/delivery", "warp-2026-11-03-d1-x.md") == "docs/delivery/2026-11/warp-2026-11-03-d1-x.md"
    assert otl.shard_path("docs/plans\\", "docs\\plans\\2026-02-01-q.md") == "docs/plans/2026-02/2026-02-01-q.md"
    assert otl.shard_path("state/run-evidence", "warp-2026-11-03-d1-x/outcome.json") == (
        "state/run-evidence/2026-11/warp-2026-11-03-d1-x/outcome.json"
    )
    assert otl.shard_path("docs/delivery", "x-20261103T072346.md") == "docs/delivery/2026-11/x-20261103T072346.md"
    assert otl.shard_path("docs/delivery", "note-2026-11-03.md") == "docs/delivery/2026-11/note-2026-11-03.md"
    for undatable in ("2026-11-031-bad.md", "2026-13-01-x.md", "undated.md"):
        with pytest.raises(ValueError):
            otl.shard_path("docs/plans", undatable)
    with pytest.raises(KeyError):
        otl.shard_path("state/other", "2026-11-03-x.md")


def test_write_rel_dated_shards_undated_stays_flat() -> None:
    assert otl.write_rel("state/sizings", "2026-10-20-a.yaml") == "state/sizings/2026-10/2026-10-20-a.yaml"
    assert otl.write_rel("state/sizings", "notes.yaml") == "state/sizings/notes.yaml"
    assert otl.write_rel("docs/delivery", "2026-11-03-x.md") == "docs/delivery/2026-11/2026-11-03-x.md"
    assert otl.write_rel("state/sizings", "notes.yaml", today="2026-12-05") == "state/sizings/2026-12/notes.yaml"


def _touch(root, rel, text: str = "x") -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_locate_flat_wins_when_it_exists(tmp_path: Path) -> None:
    _touch(tmp_path, "docs/plans/2026-11-03-foo.md")
    assert otl.locate(str(tmp_path), "docs/plans/2026-11-03-foo.md") == "docs/plans/2026-11-03-foo.md"
    assert otl.locate(str(tmp_path), "docs\\plans\\2026-11-03-foo.md") == "docs/plans/2026-11-03-foo.md"


def test_locate_missing_flat_goes_to_shard(tmp_path: Path) -> None:
    assert otl.locate(str(tmp_path), "docs/plans/2026-11-03-foo.md") == "docs/plans/2026-11/2026-11-03-foo.md"
    assert otl.locate(str(tmp_path), "docs/plans/undated.md") == "docs/plans/undated.md"


def test_locate_sharded_cite_resolves_to_existing_flat_file(tmp_path: Path) -> None:
    _touch(tmp_path, "docs/plans/2026-11-03-foo.md")
    assert otl.locate(str(tmp_path), "docs/plans/2026-11/2026-11-03-foo.md") == "docs/plans/2026-11-03-foo.md"
    absent = "docs/plans/2026-11/2026-11-04-bar.md"
    assert otl.locate(str(tmp_path), absent) == absent


def test_layout_edge_follows_the_layout_the_repo_uses(tmp_path: Path) -> None:
    sharded = "docs/plans/2026-11/2026-11-03-foo.md"
    assert otl.layout_edge(str(tmp_path), sharded) == sharded
    _touch(tmp_path, "docs/plans/2026-10-01-old.md")
    assert otl.layout_edge(str(tmp_path), sharded) == "docs/plans/2026-11-03-foo.md"
    _touch(tmp_path, "docs/plans/2026-10/2026-10-02-x.md")
    assert otl.layout_edge(str(tmp_path), sharded) == sharded
    assert otl.layout_edge(str(tmp_path), "src/a.py") == "src/a.py"


def test_locate_redirects_row_beats_shard_rule(tmp_path: Path) -> None:
    _touch(tmp_path, "docs/plans/REDIRECTS.md",
           "| old | new |\n|---|---|\n| `docs/plans/2026-11-03-foo.md` | `docs/plans/archive/foo.md` |\n")
    assert otl.locate(str(tmp_path), "docs/plans/2026-11-03-foo.md") == "docs/plans/archive/foo.md"
    assert otl.locate(str(tmp_path), "docs/plans/2026-11-04-bar.md") == "docs/plans/2026-11/2026-11-04-bar.md"


def test_locate_foreign_and_nested_paths_pass_through(tmp_path: Path) -> None:
    assert otl.locate(str(tmp_path), "src/a.py") == "src/a.py"
    assert otl.locate(str(tmp_path), "docs/plans/2026-11/2026-11-03-foo.md") == "docs/plans/2026-11/2026-11-03-foo.md"


def test_locate_is_cwd_independent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = tmp_path / "other"
    other.mkdir()
    root = tmp_path / "repo"
    _touch(root, "state/handoffs/2026-09-01-h.md")
    monkeypatch.chdir(other)
    assert otl.locate(str(root), "state/handoffs/2026-09-01-h.md") == "state/handoffs/2026-09-01-h.md"


def test_iter_entries_flat_and_sharded(tmp_path: Path) -> None:
    _touch(tmp_path, "docs/plans/2026-10-01-a.md")
    _touch(tmp_path, "docs/plans/README.md")
    _touch(tmp_path, "docs/plans/REDIRECTS.md")
    _touch(tmp_path, "docs/plans/2026-11/2026-11-03-b.md")
    _touch(tmp_path, "docs/plans/2026-11/c.txt")
    _touch(tmp_path, "docs/plans/archive/2026-11-03-z.md")
    got = sorted(otl.iter_entries(str(tmp_path), "docs/plans", ".md"))
    assert got == ["docs/plans/2026-10-01-a.md", "docs/plans/2026-11/2026-11-03-b.md"]
    assert list(otl.iter_entries(str(tmp_path), "state/sizings", ".yaml")) == []


def _repo_file(root: Path, body: str) -> None:
    _touch(root, "state/output-tree-layout.json", body)


def test_every_state_tree_of_this_checkout_is_declared() -> None:
    assert otl.undeclared_trees(Path(__file__).resolve().parents[3]) == []


def test_dispositions_and_reasons() -> None:
    assert all(reason for _, shard, _, reason in otl.LAYOUT if shard == otl.SHARD_NONE)
    for name in ("em-context", "pm-rulings", "pm-flags", "warp"):
        assert otl.tree_disposition(f"state/{name}")[0] == otl.SHARD_NONE
    assert otl.tree_disposition("state/spend")[0] == otl.SHARD_MONTH
    with pytest.raises(KeyError):
        otl.tree_disposition("state/other")


def test_repo_row_adds_a_folder_and_the_file_is_opened_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "state" / "mine").mkdir(parents=True)
    _repo_file(tmp_path, '{"version": 1, "rows": [{"tree": "state/mine", "shard": "month"}]}')
    opened: list[str] = []

    def spy(path, *args, **kwargs):
        opened.append(str(path))
        return open(path, *args, **kwargs)

    monkeypatch.setattr(otl, "open", spy, raising=False)
    assert otl.tree_disposition("state/mine", tmp_path)[0] == otl.SHARD_MONTH
    assert otl.undeclared_trees(tmp_path) == []
    assert "state/mine" in otl.trees(tmp_path) and "state/mine" not in otl.trees()
    assert otl.write_rel("state/mine", "2026-11-03-a.md", repo_root=tmp_path) == "state/mine/2026-11/2026-11-03-a.md"
    assert len(opened) == 1


def test_a_shared_row_wins_over_a_repo_row_for_the_same_folder(tmp_path: Path) -> None:
    _repo_file(tmp_path, '{"version": 1, "rows": [{"tree": "state/sizings", "shard": "none", "reason": "r"}]}')
    assert otl.trees(tmp_path) == otl.trees()
    assert otl.tree_disposition("state/sizings", tmp_path)[0] == otl.SHARD_MONTH


@pytest.mark.parametrize(
    "body,match",
    [
        ('{"version": 1, "rows": [{"tree": "../x", "shard": "month"}]}', "repo-relative"),
        ('{"version": 1, "rows": [{"tree": ".git/refs", "shard": "month"}]}', "inside .git"),
        ('{"version": 1, "rows": [{"tree": "state", "shard": "month"}]}', "hold a shared tree"),
        ("{", "output-tree-layout.json"),
    ],
)
def test_bad_repo_file_raises_but_locate_falls_back(tmp_path: Path, body: str, match: str) -> None:
    _repo_file(tmp_path, body)
    with pytest.raises(otl.LayoutCheckError, match=match):
        otl.undeclared_trees(tmp_path)
    assert otl.locate(str(tmp_path), "docs/plans/2026-11-03-a.md") == "docs/plans/2026-11/2026-11-03-a.md"


def test_run_folder_resolves_flat_sharded_and_moved(tmp_path: Path) -> None:
    folder = "state/run-evidence/warp-2026-11-03-d1-x"
    sharded = "state/run-evidence/2026-11/warp-2026-11-03-d1-x"
    _touch(tmp_path, f"{folder}/outcome.json")
    for cite in (folder, f"{folder}/outcome.json"):
        assert otl.resolve(cite, tmp_path) == cite
    assert otl.resolve(f"{sharded}/outcome.json", tmp_path) == f"{folder}/outcome.json"
    (tmp_path / "state/run-evidence/2026-11").mkdir()
    (tmp_path / folder).rename(tmp_path / sharded)
    assert otl.resolve(folder, tmp_path) == sharded
    assert otl.resolve(f"{folder}/outcome.json", tmp_path) == f"{sharded}/outcome.json"
    _touch(
        tmp_path, "state/run-evidence/REDIRECTS.md",
        f"| old path | new path |\n|---|---|\n| `{folder}` | `state/run-evidence/kept/x` |\n",
    )
    (tmp_path / "state/run-evidence/kept").mkdir()
    (tmp_path / sharded).rename(tmp_path / "state/run-evidence/kept/x")
    assert otl.resolve(folder, tmp_path) == "state/run-evidence/kept/x"
    assert otl.resolve(f"{folder}/outcome.json", tmp_path) == "state/run-evidence/kept/x/outcome.json"


def test_undated_entry_is_found_in_an_earlier_month(tmp_path: Path) -> None:
    _touch(tmp_path, "state/run-evidence/2026-09/run-a/outcome.json")
    (tmp_path / "state/run-evidence/2026-11").mkdir()
    assert otl.locate(str(tmp_path), "state/run-evidence/run-a/outcome.json") == (
        "state/run-evidence/2026-09/run-a/outcome.json"
    )


def test_iter_tree_entries_sees_flat_and_sharded_run_folders(tmp_path: Path) -> None:
    _touch(tmp_path, "state/run-evidence/a/outcome.json")
    _touch(tmp_path, "state/run-evidence/2026-11/b/outcome.json")
    got = otl.iter_tree_entries(tmp_path, "state/run-evidence", "*/outcome.json")
    assert [p.parent.name for p in got] == ["b", "a"]
    with pytest.raises(ValueError):
        otl.iter_tree_entries(tmp_path, "state/warp", "*")


def test_plan_sidecar_rel_follows_the_located_plan(tmp_path: Path) -> None:
    flat = tmp_path / "docs" / "plans" / "2026-11-03-foo.md"
    flat.parent.mkdir(parents=True)
    flat.write_text("x\n", encoding="utf-8")
    root = str(tmp_path)
    # flat plan on disk: sidecar stays beside it, whichever shape the cite names
    assert otl.plan_sidecar_rel(root, "docs/plans/2026-11-03-foo.md", ".evidence.yaml") == "docs/plans/2026-11-03-foo.evidence.yaml"
    assert otl.plan_sidecar_rel(root, "docs/plans/2026-11/2026-11-03-foo.md", ".evidence.yaml") == "docs/plans/2026-11-03-foo.evidence.yaml"
    # nothing on disk: the shard rule places it
    assert otl.plan_sidecar_rel(root, "docs/plans/2026-11-09-new.md", ".review.md") == "docs/plans/2026-11/2026-11-09-new.review.md"
    # non-.md cite and non-tree cite
    assert otl.plan_sidecar_rel(root, "docs/plans/2026-11-09-new", ".x") == "docs/plans/2026-11/2026-11-09-new.x"
    assert otl.plan_sidecar_rel(root, "scratch/p.md", ".evidence.yaml") == "scratch/p.evidence.yaml"


def test_iter_dir_entries_puts_the_flat_file_before_its_month_twin(tmp_path):
    from coordinator_core.session.output_tree_layout import iter_dir_entries

    tree = tmp_path / "state" / "handoffs"
    (tree / "2026-12").mkdir(parents=True)
    for d in (tree, tree / "2026-12"):
        (d / "x.md").write_text("", encoding="utf-8")
    assert iter_dir_entries(tree, ".md") == [tree / "x.md", tree / "2026-12" / "x.md"]


def test_flat_rel_drops_only_the_month_folder_of_a_month_tree():
    from coordinator_core.session.output_tree_layout import flat_rel

    assert flat_rel("state\\handoffs\\2026-12\\x.md") == "state/handoffs/x.md"
    assert flat_rel("state/handoffs/x.md") == "state/handoffs/x.md"
    assert flat_rel("other/2026-12/x.md") == "other/2026-12/x.md"


def test_redirect_rows_are_read_once_until_the_file_changes(tmp_path, monkeypatch) -> None:
    index = "docs/plans/REDIRECTS.md"
    _touch(tmp_path, index, "| old path | new path |\n| --- | --- |\n| `docs/plans/a.md` | `docs/plans/2026-11/a.md` |\n")
    reads = []
    real = open
    monkeypatch.setattr(otl, "open", lambda *a, **k: reads.append(a[0]) or real(*a, **k), raising=False)
    for _ in range(5):
        assert otl.locate(str(tmp_path), "docs/plans/a.md") == "docs/plans/2026-11/a.md"
    assert len([r for r in reads if str(r).endswith("REDIRECTS.md")]) == 1
    _touch(tmp_path, index, "| `docs/plans/a.md` | `docs/plans/2026-12/moved-again.md` |\n")
    assert otl.locate(str(tmp_path), "docs/plans/a.md") == "docs/plans/2026-12/moved-again.md"


def test_a_dated_flat_cite_is_found_in_another_month(tmp_path: Path) -> None:
    other = tmp_path / "state/completion-receipts/2026-10/rcp-2026-09-30-x.md"
    other.parent.mkdir(parents=True)
    other.write_text("x", encoding="utf-8")
    cite, by_date = "state/completion-receipts/rcp-2026-09-30-x.md", "state/completion-receipts/2026-09/rcp-2026-09-30-x.md"
    assert otl.resolve(cite, tmp_path) == "state/completion-receipts/2026-10/rcp-2026-09-30-x.md"
    # A cite that names its month stays: a writer of a new month's file is never sent to an old one.
    assert otl.resolve(by_date, tmp_path) == by_date
    (tmp_path / by_date).parent.mkdir()
    (tmp_path / by_date).write_text("x", encoding="utf-8")
    assert otl.resolve(cite, tmp_path) == by_date
