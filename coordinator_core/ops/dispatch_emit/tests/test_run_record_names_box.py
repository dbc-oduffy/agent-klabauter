"""run.json names the box that created it, once, and never afterwards."""

import json
from pathlib import Path

import pytest

from coordinator_core.group_em import box_registry
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

RUN = "run-1"


@pytest.fixture(autouse=True)
def _identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-1")
    _as_box(monkeypatch, "box-aaaaaaaa")


def _as_box(monkeypatch: pytest.MonkeyPatch, box: str) -> None:
    monkeypatch.setattr(box_registry, "ensure_identity", lambda home=None: box)


def _record(root: Path, run_id: str = RUN) -> dict:
    return json.loads((ledger.run_dir(root, run_id) / ledger.RUN_FILE).read_text(encoding="utf-8"))


def test_new_run_is_named(tmp_path: Path) -> None:
    ledger.start(tmp_path, RUN)
    assert _record(tmp_path)[ledger.BOX_FIELD] == "box-aaaaaaaa"


def test_later_writes_from_another_box_keep_the_first_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ledger.start(tmp_path, RUN)
    _as_box(monkeypatch, "box-bbbbbbbb")
    ledger.start(tmp_path, RUN)
    assert _record(tmp_path)[ledger.BOX_FIELD] == "box-aaaaaaaa"
    ledger._write_run(ledger.run_dir(tmp_path, RUN), {"sizing_rel": None, ledger.BOX_FIELD: "box-bbbbbbbb"})
    assert _record(tmp_path)[ledger.BOX_FIELD] == "box-aaaaaaaa"


@pytest.mark.parametrize("on_disk", ['{"sizing_rel": null}', "not json"])
def test_existing_unnamed_record_stays_unnamed(tmp_path: Path, on_disk: str) -> None:
    directory = ledger.run_dir(tmp_path, RUN)
    directory.mkdir(parents=True)
    (directory / ledger.RUN_FILE).write_text(on_disk, encoding="utf-8")
    ledger._write_run(directory, {"sizing_rel": None, ledger.BOX_FIELD: "box-aaaaaaaa"})
    assert ledger.BOX_FIELD not in _record(tmp_path)


@pytest.mark.parametrize("name", [halted_run.HALTED_FILE, "manifest.json"])
def test_folder_that_already_existed_stays_unnamed(tmp_path: Path, name: str) -> None:
    directory = ledger.run_dir(tmp_path, RUN)
    directory.mkdir(parents=True)
    (directory / name).write_text("{}", encoding="utf-8")
    ledger.start(tmp_path, RUN)
    assert ledger.BOX_FIELD not in _record(tmp_path)


def test_resumed_run_under_a_fresh_id_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ledger.start(tmp_path, RUN)
    _as_box(monkeypatch, "box-bbbbbbbb")
    ledger.start(tmp_path, "run-2", resumed_from=RUN)
    assert _record(tmp_path, "run-2")[ledger.BOX_FIELD] == "box-bbbbbbbb"


def test_identity_failure_writes_the_record_without_a_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _fail(home=None) -> str:
        raise OSError("settings home unwritable")

    monkeypatch.setattr(box_registry, "ensure_identity", _fail)
    with caplog.at_level("WARNING", logger=ledger.__name__):
        ledger.start(tmp_path, RUN)
    assert ledger.BOX_FIELD not in _record(tmp_path)
    assert ledger.BOX_FIELD in caplog.text
