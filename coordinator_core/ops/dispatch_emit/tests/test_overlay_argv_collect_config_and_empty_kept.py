"""Overlay argv honours the target repo's collection config; an empty successor kept set names declared code writes."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import ask_contract, clean_overlay_verify as cov, kept_work, landing_integrity


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "eval").mkdir()
    (tmp_path / "tests" / "conftest.py").write_text('collect_ignore_glob = ["deferred/*"]\n', encoding="utf-8")
    return tmp_path


def test_a_seed_outside_testpaths_or_ignored_by_conftest_never_reaches_argv(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    seeds = ["tests/test_a.py", "eval/deferred/test_judge.py", "tests/deferred/test_b.py", "tests/test_c.py::test_x"]
    kept, excluded = cov.config_excluded_seeds(root, seeds)
    assert kept == ["tests/test_a.py", "tests/test_c.py::test_x"]
    assert excluded == ["eval/deferred/test_judge.py", "tests/deferred/test_b.py"]


def test_a_seed_under_a_nested_pytest_root_is_kept_despite_root_testpaths(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    nested = root / "tools" / "proto"
    (nested / "tests").mkdir(parents=True)
    (nested / "pyproject.toml").write_text('[tool.pytest.ini_options]\npythonpath = ["."]\n', encoding="utf-8")
    (root / "tools" / "plain" / "tests").mkdir(parents=True)
    seeds = ["tools/proto/tests/test_a.py", "tools/proto/tests/test_a.py::test_x", "tools/plain/tests/test_b.py"]
    kept, excluded = cov.config_excluded_seeds(root, seeds)
    assert kept == seeds[:2]
    assert excluded == ["tools/plain/tests/test_b.py"]


def test_a_repo_without_collection_config_keeps_every_seed(tmp_path: Path) -> None:
    seeds = ["eval/test_x.py", "tests/test_y.py"]
    assert cov.config_excluded_seeds(tmp_path, seeds) == (seeds, [])


def test_collection_errors_outside_the_run_write_set_are_named_apart_from_the_run_paths() -> None:
    out = (
        "_______ ERROR collecting scripts/v3_validation/test_z.py _______\n"
        "_______ ERROR collecting tests/test_mine.py _______\n"
    )
    assert cov.collecting_paths(out) == ("scripts/v3_validation/test_z.py", "tests/test_mine.py")
    assert cov.outside_collection_paths(out, ["tests/test_mine.py"]) == ("scripts/v3_validation/test_z.py",)
    assert cov.outside_collection_paths(out, ["scripts/v3_validation/test_z.py", "tests/test_mine.py"]) == ()


def _declare(root: Path, run_id: str, row: str, writes: list) -> Path:
    record = ask_contract.record_dir(root, run_id)
    record.mkdir(parents=True, exist_ok=True)
    (record / "manifest.json").write_text(json.dumps({"rows": [{"id": row, "writes": writes}]}), encoding="utf-8")
    return record


def test_an_empty_kept_set_with_declared_code_writes_names_the_missing_paths(tmp_path: Path) -> None:
    record = _declare(tmp_path, "succ", "C1", ["pkg/defaults.py", "pkg/tests/test_defaults.py", "docs/delivery/C1.md"])
    chunks = {"C1": {"paths": {}, "return": "abc"}}
    assert kept_work.empty_kept_declared_writes(record, tmp_path, chunks) == {
        "C1": ["pkg/defaults.py", "pkg/tests/test_defaults.py"]
    }


def test_an_attributed_chunk_or_a_docs_only_row_is_not_flagged(tmp_path: Path) -> None:
    record = _declare(tmp_path, "succ", "C1", ["pkg/defaults.py"])
    assert kept_work.empty_kept_declared_writes(record, tmp_path, {"C1": {"paths": {"pkg/defaults.py": "x"}}}) == {}
    docs = _declare(tmp_path, "succ2", "C2", ["docs/delivery/C2.md"])
    assert kept_work.empty_kept_declared_writes(docs, tmp_path, {"C2": {"paths": {}}}) == {}


def test_a_successor_inherits_the_predecessor_attribution_while_the_bytes_still_match(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "defaults.py").write_bytes(b"x = 1\n")
    (tmp_path / "pkg" / "gone.py").write_bytes(b"y = 1\n")
    pred = ask_contract.record_dir(tmp_path, "pred")
    pred.mkdir(parents=True)
    fp = kept_work.fingerprint(tmp_path, "pkg/defaults.py")
    kept_work.write(pred, {"C1": {"paths": {"pkg/defaults.py": fp, "pkg/gone.py": "0" * 40}}}, None)
    monkeypatch.setattr(landing_integrity, "_resumed_chain", lambda root, rid: ["pred"] if rid == "succ" else [])
    out = kept_work.inherit_predecessor_chunks(tmp_path, "succ", {"C1": {"paths": {}, "return": "abc"}})
    assert out["C1"]["paths"] == {"pkg/defaults.py": fp}
    assert out["C1"]["return"] == "abc"


def test_a_chunk_the_successor_already_attributes_is_not_overwritten(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "a.py").write_bytes(b"a")
    pred = ask_contract.record_dir(tmp_path, "pred")
    pred.mkdir(parents=True)
    kept_work.write(pred, {"C1": {"paths": {"a.py": kept_work.fingerprint(tmp_path, "a.py")}}}, None)
    monkeypatch.setattr(landing_integrity, "_resumed_chain", lambda root, rid: ["pred"])
    own = {"C1": {"paths": {"b.py": "f" * 40}}}
    assert kept_work.inherit_predecessor_chunks(tmp_path, "succ", own) == own


def test_the_advisory_is_registered_and_never_denies() -> None:
    from coordinator_core.ops.dispatch_emit import land_refusal_registry as reg

    entry = reg.lookup(kept_work.KEPT_SET_EMPTY_DECLARED_WRITES) if hasattr(reg, "lookup") else None
    entry = entry or reg._CLASSES[kept_work.KEPT_SET_EMPTY_DECLARED_WRITES]
    assert entry.denies is False
