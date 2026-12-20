"""reverify_sample: a content-hash sample of a run's own paths and the paths that changed since, through the registered ops."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import reverify_sample as rs
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "warp-2026-12-10-fixture-20261210T000000-aaaaaa"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    return tmp_path


def test_unchanged_file_is_not_changed(repo: Path) -> None:
    taken = rs.sample(repo, ["pkg/mod.py"])
    assert taken["pkg/mod.py"] is not None
    assert rs.changed_since(repo, taken) == []


def test_rewritten_bytes_are_changed(repo: Path) -> None:
    taken = rs.sample(repo, ["pkg/mod.py"])
    (repo / "pkg" / "mod.py").write_text("x = 2\n", encoding="utf-8")
    assert rs.changed_since(repo, taken) == ["pkg/mod.py"]


def test_deleted_file_is_changed(repo: Path) -> None:
    taken = rs.sample(repo, ["pkg/mod.py"])
    (repo / "pkg" / "mod.py").unlink()
    assert rs.changed_since(repo, taken) == ["pkg/mod.py"]


def test_file_created_after_absent_is_changed(repo: Path) -> None:
    taken = rs.sample(repo, ["pkg/new.py"])
    assert taken == {"pkg/new.py": None}
    assert rs.changed_since(repo, taken) == []
    (repo / "pkg" / "new.py").write_text("y = 1\n", encoding="utf-8")
    assert rs.changed_since(repo, taken) == ["pkg/new.py"]


def test_same_bytes_rewritten_are_not_changed(repo: Path) -> None:
    taken = rs.sample(repo, ["pkg/mod.py"])
    (repo / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    assert rs.changed_since(repo, taken) == []


def test_unsafe_paths_are_never_read(repo: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    outside = tmp_path_factory.mktemp("outside") / "secret.txt"
    outside.write_text("s", encoding="utf-8")
    taken = rs.sample(repo, [str(outside), "../secret.txt"])
    assert taken == {str(outside): None, "../secret.txt": None}


def test_changed_paths_are_sorted(repo: Path) -> None:
    (repo / "pkg" / "b.py").write_text("b", encoding="utf-8")
    (repo / "pkg" / "a.py").write_text("a", encoding="utf-8")
    taken = rs.sample(repo, ["pkg/b.py", "pkg/a.py"])
    (repo / "pkg" / "b.py").write_text("B", encoding="utf-8")
    (repo / "pkg" / "a.py").write_text("A", encoding="utf-8")
    assert rs.changed_since(repo, taken) == ["pkg/a.py", "pkg/b.py"]


def _write_run(repo: Path, manifest: dict, widened: list[str]) -> None:
    run_dir = record_dir(repo, RUN)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    from coordinator_core.ops.dispatch_emit import in_run_widen

    (run_dir / in_run_widen.WIDEN_RECORD_NAME).write_text(
        "".join(json.dumps({"row": "C1", "path": p}) + "\n" for p in widened), encoding="utf-8"
    )


def test_own_paths_joins_manifest_and_widened(repo: Path) -> None:
    _write_run(repo, {"review_declared_paths": ["pkg/mod.py", "pkg/mod.py"]}, ["pkg/extra.py", "pkg/mod.py"])
    assert rs.own_paths(repo, RUN) == ["pkg/mod.py", "pkg/extra.py"]


def test_own_paths_without_a_run_record_is_empty(repo: Path) -> None:
    assert rs.own_paths(repo, RUN) == []


def test_ops_round_trip_defaults_to_own_paths(repo: Path) -> None:
    _write_run(repo, {"own_diff_paths": ["pkg/mod.py"]}, [])
    reply = rs._sample_handler({"run_id": RUN}, repo)
    assert list(reply["sample"]) == ["pkg/mod.py"]
    assert rs._changed_since_handler({"sample": reply["sample"]}, repo) == {"changed": []}
    (repo / "pkg" / "mod.py").write_text("x = 3\n", encoding="utf-8")
    assert rs._changed_since_handler({"sample": reply["sample"]}, repo) == {"changed": ["pkg/mod.py"]}


def test_explicit_paths_override_own_paths(repo: Path) -> None:
    _write_run(repo, {"own_diff_paths": ["pkg/mod.py"]}, [])
    reply = rs._sample_handler({"run_id": RUN, "paths": ["pkg/other.py"]}, repo)
    assert reply == {"sample": {"pkg/other.py": None}}


@pytest.mark.parametrize("params", [{}, {"run_id": ""}, {"run_id": RUN, "paths": "pkg/mod.py"}, {"run_id": RUN, "paths": [1]}])
def test_sample_refuses_bad_params(repo: Path, params: dict) -> None:
    assert rs._sample_handler(params, repo)["refused"] == "reverify-sample"


@pytest.mark.parametrize("params", [{}, {"sample": []}, {"sample": {"a": 1}}])
def test_changed_since_refuses_bad_params(repo: Path, params: dict) -> None:
    assert rs._changed_since_handler(params, repo)["refused"] == "reverify-sample"


def test_ops_are_mapped_to_this_module() -> None:
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert OP_MODULE_MAP[rs.SAMPLE_OP] == OP_MODULE_MAP[rs.CHANGED_SINCE_OP] == rs.__name__


def _record_print(repo: Path, rel: str) -> None:
    from coordinator_core.ops.dispatch_emit import run_write_prints

    path = record_dir(repo, RUN) / run_write_prints.PRINTS_FILE
    prints = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    prints[rel] = "a" * 40
    path.write_text(json.dumps(prints), encoding="utf-8")


def test_written_holds_an_undeclared_path_and_leaves_out_declared_and_widened(repo: Path) -> None:
    _write_run(repo, {"review_declared_paths": ["pkg/mod.py", "docs/"]}, ["pkg/widened.py"])
    for rel in ("pkg/mod.py", "docs/a/b.md", "pkg/widened.py", "pkg/stray.py"):
        _record_print(repo, rel)
    reply = rs._sample_handler({"run_id": RUN}, repo)
    assert reply["written"] == {"pkg/stray.py": "a" * 40}
    assert "sample" in reply


def test_written_is_an_empty_map_without_a_print_file(repo: Path) -> None:
    _write_run(repo, {"own_diff_paths": ["pkg/mod.py"]}, [])
    assert rs._sample_handler({"run_id": RUN}, repo)["written"] == {}


def test_written_is_an_error_when_the_print_file_is_unreadable(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import run_write_prints

    _write_run(repo, {"own_diff_paths": ["pkg/mod.py"]}, [])
    (record_dir(repo, RUN) / run_write_prints.PRINTS_FILE).write_text("{not json", encoding="utf-8")
    reply = rs._sample_handler({"run_id": RUN}, repo)
    assert reply["refused"] == "reverify-sample" and "unreadable" in reply["error"]
    assert "sample" not in reply


def test_written_is_not_returned_when_paths_are_given(repo: Path) -> None:
    _write_run(repo, {"review_declared_paths": []}, [])
    _record_print(repo, "pkg/stray.py")
    assert rs._sample_handler({"run_id": RUN, "paths": ["pkg/mod.py"]}, repo).keys() == {"sample"}
