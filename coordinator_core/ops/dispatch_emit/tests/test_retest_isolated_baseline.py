"""``_failed_node_ids`` keeps parametrised ids whole, and ``_collect_ids`` maps a pytest collect log onto
repo-relative node ids. A stub runner stands in for pytest."""
from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit import retest_targeted
import pytest

PARAM = "test_a.py::test_x[## status: done]"
TEST_FILE = "coordinator_core/ops/dispatch_emit/tests/test_terminal_commit.py"


def test_parametrised_id_with_spaces_is_captured_whole(tmp_path: Path) -> None:
    log = tmp_path / "x.log"
    log.write_text(
        f"FAILED {PARAM} - assert 1 == 2\nERROR test_b.py::test_y[a b] \nFAILED test_c.py::test_z\n",
        encoding="utf-8",
    )
    assert retest_targeted._failed_node_ids(log, tmp_path) == [PARAM, "test_b.py::test_y[a b]", "test_c.py::test_z"]


def _export_with(tmp_path: Path, files: tuple[str, ...]) -> Path:
    export = tmp_path / "export"
    for f in files:
        (export / f).parent.mkdir(parents=True, exist_ok=True)
        (export / f).write_text("", encoding="utf-8")
    return export


def _collect(tmp_path, monkeypatch, export, lines):
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "pytest -q")
    seen: list[list[str]] = []

    def _run(argv, cwd, *, log=None, timeout=None, append: bool = False) -> int:
        seen.append(argv)
        Path(log).write_text("".join(f"{x}\n" for x in lines), encoding="utf-8")
        return 0

    out = retest_targeted._collect_ids(
        _run, export, [TEST_FILE], tmp_path / "c.log", retest_targeted.time.monotonic() + 60,
    )
    return out, seen


def test_rootdir_relative_collect_log_maps_onto_repo_relative_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    export = _export_with(tmp_path, (TEST_FILE,))
    rootdir = export / "coordinator_core"
    ids = ["ops/dispatch_emit/tests/test_terminal_commit.py::test_x", "ops/dispatch_emit/tests/test_terminal_commit.py::test_y"]
    out, seen = _collect(tmp_path, monkeypatch, export, [f"rootdir: {rootdir}", *ids])
    assert out[0] == {f"{TEST_FILE}::test_x", f"{TEST_FILE}::test_y"}
    assert f"--rootdir={export}" in seen[0]


def test_pinned_rootdir_collect_log_without_header_is_repo_relative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    export = _export_with(tmp_path, (TEST_FILE,))
    out, _ = _collect(tmp_path, monkeypatch, export, [f"{TEST_FILE}::test_x"])
    assert out[0] == {f"{TEST_FILE}::test_x"}


def test_real_pytest_header_line_with_configfile_is_parsed_to_the_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    export = _export_with(tmp_path, (TEST_FILE,))
    header = f"rootdir: {export / 'coordinator_core'}, configfile: pytest.ini, testpaths: tests"
    out, _ = _collect(
        tmp_path, monkeypatch, export, [header, "ops/dispatch_emit/tests/test_terminal_commit.py::test_x"],
    )
    assert out[0] == {f"{TEST_FILE}::test_x"}


def test_collect_rootdir_outside_the_export_is_a_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    export = _export_with(tmp_path, (TEST_FILE,))
    out, _ = _collect(tmp_path, monkeypatch, export, [f"rootdir: {tmp_path / 'elsewhere'}", f"{TEST_FILE}::test_x"])
    assert isinstance(out, str) and "outside" in out


def test_collect_ids_that_resolve_to_no_file_are_a_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    export = _export_with(tmp_path, (TEST_FILE,))
    out, _ = _collect(tmp_path, monkeypatch, export, ["ops/dispatch_emit/tests/test_terminal_commit.py::test_x"])
    assert isinstance(out, str) and "does not resolve" in out


def test_collected_and_failed_ids_share_one_normalised_form(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    export = _export_with(tmp_path, (TEST_FILE,))
    rootdir = export / "coordinator_core"
    rel = "ops/dispatch_emit/tests/test_terminal_commit.py::test_x"
    collected = retest_targeted._normalise_node_id(rel, rootdir, export)
    log = tmp_path / "f.log"
    log.write_text(f"FAILED {TEST_FILE}::test_x - boom\n", encoding="utf-8")
    assert retest_targeted._failed_node_ids(log, export) == [collected] == [f"{TEST_FILE}::test_x"]
    assert retest_targeted._normalise_node_id("../../x.py::t", export, export) is None
