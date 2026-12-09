"""halted_withheld_index.owners_for: by-path markers agree with withheld_by_path and survive add, drop, remove, rebuild."""

import os
from pathlib import Path

from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx


def _markers(root: Path, path: str) -> list:
    try:
        return sorted(os.listdir(idx._marker_dir(root, path)))
    except OSError:
        return []


def test_owners_for_matches_withheld_by_path_lexically_last_wins(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["a.py", "shared.py"])
    idx.add_run(tmp_path, "run-b", [".\\sub\\b.py", "shared.py"])
    full = idx.withheld_by_path(tmp_path)
    assert idx.owners_for(tmp_path, ["a.py", "sub/b.py", "shared.py", "other.py"]) == {
        "a.py": "run-a", "sub/b.py": "run-b", "shared.py": "run-b",
    }
    assert idx.owners_for(tmp_path, list(full)) == full
    assert idx.owners_for(tmp_path, []) == {}


def test_replace_drops_markers_for_paths_the_new_entry_dropped(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["a.py", "b.py"])
    idx.add_run(tmp_path, "run-a", ["a.py"])
    assert _markers(tmp_path, "a.py") == ["run-a"]
    assert _markers(tmp_path, "b.py") == []
    assert idx.owners_for(tmp_path, ["a.py", "b.py"]) == {"a.py": "run-a"}


def test_remove_run_unlinks_its_markers_and_leaves_a_peers(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["x.py"])
    idx.add_run(tmp_path, "run-b", ["x.py"])
    idx.remove_run(tmp_path, "run-b")
    assert _markers(tmp_path, "x.py") == ["run-a"]
    assert idx.owners_for(tmp_path, ["x.py"]) == {"x.py": "run-a"}
    idx.remove_run(tmp_path, "run-a")
    assert idx.owners_for(tmp_path, ["x.py"]) == {}


def test_stale_marker_never_names_an_owner(tmp_path: Path) -> None:
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["a.py"])
    idx._post_markers(tmp_path, "run-ghost", ["a.py"])
    idx._post_markers(tmp_path, "run-a", ["not-held.py"])
    assert idx.owners_for(tmp_path, ["a.py", "not-held.py"]) == {"a.py": "run-a"}


def test_old_sentinel_index_rebuilds_markers_once(tmp_path: Path) -> None:
    (tmp_path / "state" / "warp").mkdir(parents=True)
    idx.rebuild(tmp_path)
    idx.add_run(tmp_path, "run-a", ["a.py"])
    (tmp_path / idx.INDEX_DIR / idx.SENTINEL).unlink()
    import shutil

    shutil.rmtree(tmp_path / idx.INDEX_DIR / idx.BY_PATH_DIR)
    assert idx.owners_for(tmp_path, ["a.py"]) == {"a.py": "run-a"}
    assert (tmp_path / idx.INDEX_DIR / idx.SENTINEL).exists()


def test_owners_for_lists_no_run_file_it_was_not_asked_about(tmp_path: Path, monkeypatch) -> None:
    idx.rebuild(tmp_path)
    for i in range(30):
        idx.add_run(tmp_path, f"run-{i:02d}", [f"f{i}.py"])
    idx._STAT_CACHE.clear()
    parsed = []
    real = idx._parse_file
    monkeypatch.setattr(idx, "_parse_file", lambda file: parsed.append(os.path.basename(str(file))) or real(file))
    assert idx.owners_for(tmp_path, ["f3.py", "f7.py"]) == {"f3.py": "run-03", "f7.py": "run-07"}
    assert sorted(parsed) == ["run-03.json", "run-07.json"]
