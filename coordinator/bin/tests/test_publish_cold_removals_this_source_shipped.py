"""A cold round removes only destination paths this repo once shipped and since deleted.

A klabauter dir a row mirrors can hold another publisher's files (b0d4a5e07 landed ~45 DoE
files in coordinator/{lib,bin,tests}); "in the destination, not in this row's payload" is not
proof they are ours to delete.

Run: python -m pytest coordinator/bin/tests/test_publish_cold_removals_this_source_shipped.py -q
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.complete

import ast
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_cold_removals_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


def _row(source_dir: Path) -> SimpleNamespace:
    return SimpleNamespace(name="row", source_dir=source_dir, allowlist="")


def test_keeps_only_paths_this_repo_deleted(capsys):
    target = _row(publish._REPO_ROOT / "coordinator" / "lib")
    shipped = frozenset({"coordinator/lib/throwaway_tree.py"})

    kept = publish._removals_this_source_shipped(target, {"throwaway_tree.py", "collab_detect.py"}, shipped)

    assert kept == {"throwaway_tree.py"}
    assert "keeping 1 destination path(s) this repo never shipped" in capsys.readouterr().out


def test_a_source_outside_the_repo_removes_nothing(tmp_path):
    kept = publish._removals_this_source_shipped(_row(tmp_path), {"a.py"}, frozenset({"a.py"}))

    assert kept == set()


def test_deleted_paths_query_is_one_spawn_over_the_row_dirs(monkeypatch):
    calls = []

    def _fake_capture(path, *args):
        calls.append(args)
        return "coordinator/lib/gone.py\n\ncoordinator/bin/gone-too.py"

    monkeypatch.setattr(publish, "_git_capture", _fake_capture)
    targets = [_row(publish._REPO_ROOT / "coordinator" / "lib"), _row(publish._REPO_ROOT / "coordinator" / "bin")]

    deleted = publish._source_deleted_paths(targets)

    assert deleted == frozenset({"coordinator/lib/gone.py", "coordinator/bin/gone-too.py"})
    assert len(calls) == 1
    assert "--no-renames" in calls[0] and "--diff-filter=D" in calls[0]
    assert calls[0][-2:] == ("coordinator/bin", "coordinator/lib")


def _routed_row(source_dir: Path, routed_root: Path) -> SimpleNamespace:
    return SimpleNamespace(name="row", source_dir=source_dir, allowlist="", source_map=f"{routed_root}=bin")


def test_a_source_map_entry_routes_the_removal_to_its_root(tmp_path):
    routed = publish._REPO_ROOT / "coordinator"
    target = _routed_row(tmp_path, routed)
    shipped = frozenset({"coordinator/bin/gone.py", "other/foreign.py"})

    kept = publish._removals_this_source_shipped(target, {"bin/gone.py", "bin/foreign.py", "other/foreign.py"}, shipped)

    assert kept == {"bin/gone.py"}


def test_deleted_paths_query_widens_its_pathspec_by_source_map_entries(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(publish, "_git_capture", lambda path, *args: calls.append(args) or "")
    target = _routed_row(tmp_path, publish._REPO_ROOT / "coordinator")

    publish._source_deleted_paths([target])

    assert len(calls) == 1
    assert calls[0][-1:] == ("coordinator/bin",)


def test_a_failed_query_removes_nothing(monkeypatch):
    monkeypatch.setattr(publish, "_git_capture", lambda path, *args: None)

    assert publish._source_deleted_paths([_row(publish._REPO_ROOT / "coordinator" / "lib")]) == frozenset()


def test_the_union_filters_cold_removals_before_the_live_source_refusal():
    tree = ast.parse((_BIN_DIR / "publish.py").read_text(encoding="utf-8"))
    union = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_assemble_root_union")
    source = ast.unparse(union)

    assert source.index("_removals_this_source_shipped(") < source.index("refuse_removals_with_live_source(")


def test_an_allowlist_denied_live_removal_passes_and_an_allowed_one_still_refuses(tmp_path):
    import pytest
    from percolate.diff_commit import RemovalSourceLiveError, refuse_removals_with_live_source

    for name in ("denied.py", "kept.py"):
        (tmp_path / name).write_text("x = 1\n", encoding="utf-8")
    target = SimpleNamespace(name="row", source_dir=tmp_path, allowlist="kept.py,other.py")

    denied = publish._paths_the_row_allowlist_denies(target, {"denied.py", "kept.py"})

    assert denied == {"denied.py"}
    survivors = [r for r in ("denied.py", "kept.py") if r not in denied]
    assert survivors == ["kept.py"]
    with pytest.raises(RemovalSourceLiveError) as excinfo:
        refuse_removals_with_live_source(tmp_path, survivors, "row")
    assert "denied.py" not in str(excinfo.value)
    no_list = SimpleNamespace(name="row", source_dir=tmp_path, allowlist="")
    assert publish._paths_the_row_allowlist_denies(no_list, {"kept.py"}) == set()


_STORE_DIFF = """\
diff --git a/setup/percolate-hooks/percolate-store.yaml b/setup/percolate-hooks/percolate-store.yaml
index 1111111..2222222 100644
--- a/setup/percolate-hooks/percolate-store.yaml
+++ b/setup/percolate-hooks/percolate-store.yaml
@@ -10,3 +10,3 @@ targets:
     - src: "tool-x.py"
-      dst: old-tool-x.py
+      dst: new-tool-x.py
@@ -20,1 +20,1 @@ targets:
-    - {src: 'tool-y.py', dst: "old-tool-y.py"}  # inline spelling
+    - {src: 'tool-y.py', dst: "new-tool-y.py"}
@@ -30,3 +30,3 @@ targets:
-    - src: a.py
+    - src: b.py
       dst: old-ab.py
@@ -40,2 +40,2 @@ targets:
-    # - src: commented.py
-    #   dst: old-commented.py
+    - src: "libdir/"
+      dst: "newlib/"
@@ -50,2 +50,2 @@ path_rewrite:
-    - src: "plugins/x/y/"
-      dst: "plugins/y/"
"""


def _past_names(monkeypatch, tmp_path, out):
    calls = []
    monkeypatch.setattr(publish, "_git_capture", lambda path, *args: calls.append(args) or out)
    return publish._PastPublishedNames(tmp_path), calls


def test_both_pair_spellings_and_a_changed_src_above_a_context_dst_yield_the_old_pairs(monkeypatch, tmp_path):
    names, calls = _past_names(monkeypatch, tmp_path, _STORE_DIFF)

    files, dirs, current = names.get()
    names.get()

    assert files["old-tool-x.py"] == {"tool-x.py"}
    assert files["new-tool-x.py"] == {"tool-x.py"}
    assert files["old-tool-y.py"] == {"tool-y.py"}
    assert files["old-ab.py"] == {"a.py", "b.py"}
    assert "old-commented.py" not in files
    assert dirs == {"newlib": {"libdir"}}
    assert "y" not in dirs and not any("/" in k for k in files)
    assert len(calls) == 1
    assert "--no-color" in calls[0] and "-p" in calls[0] and calls[0][-1].endswith("percolate-store.yaml")


def test_a_failed_history_query_keeps_every_foreign_removal(monkeypatch, tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "tool-x.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(publish, "_source_repo", lambda: tmp_path)
    names, calls = _past_names(monkeypatch, tmp_path, None)

    kept = publish._removals_this_source_shipped(
        _row(tmp_path / "bin"), {"old-tool-x.py"}, frozenset(), names
    )

    assert kept == set()
    assert len(calls) == 1


def test_a_renamed_removal_is_kept_for_a_live_or_deleted_source_and_the_query_runs_once(monkeypatch, tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "tool-x.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(publish, "_source_repo", lambda: tmp_path)
    names, calls = _past_names(monkeypatch, tmp_path, _STORE_DIFF)
    deleted = frozenset({"bin/tool-y.py"})

    kept = publish._removals_this_source_shipped(
        _row(tmp_path / "bin"), {"old-tool-x.py", "old-tool-y.py", "old-ab.py", "foreign.txt"}, deleted, names
    )

    assert kept == {"old-tool-x.py", "old-tool-y.py"}
    assert len(calls) == 1


def test_the_history_is_not_queried_when_every_removal_is_already_this_repos(monkeypatch, tmp_path):
    monkeypatch.setattr(publish, "_source_repo", lambda: tmp_path)
    names, calls = _past_names(monkeypatch, tmp_path, _STORE_DIFF)

    kept = publish._removals_this_source_shipped(
        _row(tmp_path / "bin"), {"gone.py"}, frozenset({"bin/gone.py"}), names
    )

    assert kept == {"gone.py"}
    assert calls == []
