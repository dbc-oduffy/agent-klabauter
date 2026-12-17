"""A ledger item is held only when a staged manifest row serves it, not when `ledger_item_ids` lists it."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import LATE_ROWS_FIELD, record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_late_rows import RUN, _ids, _repo, _revise


def _write_manifest(root: Path, **fields) -> None:
    (record_dir(root, RUN) / "manifest.json").write_text(json.dumps(fields), encoding="utf-8")


def _incident(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str, list[str]]:
    _revise(root, monkeypatch, "second")
    _revise(root, monkeypatch, "third")
    ids = _ids(root)
    return ids[-2], ids[-1], ids


def test_a_listed_but_unserved_id_reads_late_on_the_default_path_and_the_op(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    served, orphan, ids = _incident(root, monkeypatch)
    _write_manifest(root, ledger_item_ids=ids, rows=[{"id": "C1", "register_rows": [i for i in ids if i != orphan]}])
    assert rl.late_rows(root, RUN) == [orphan]
    assert rl._late_rows_handler({"run_id": RUN}, repo_root=root)[LATE_ROWS_FIELD] == [orphan]
    assert rl._staged_ledger_lacks(record_dir(root, RUN), orphan)
    assert not rl._staged_ledger_lacks(record_dir(root, RUN), served)


def test_an_engine_row_serves_an_id_and_a_served_id_is_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    served, engine, ids = _incident(root, monkeypatch)
    rest = [i for i in ids if i != engine]
    _write_manifest(root, ledger_item_ids=ids, rows=[{"id": "C1", "register_rows": rest}], engine_rows=[{"id": "C5", "register_rows": [engine]}])
    assert rl.late_rows(root, RUN) == []
    assert not rl._staged_ledger_lacks(record_dir(root, RUN), engine)


def test_a_manifest_whose_rows_name_no_register_id_falls_back_to_ledger_item_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _, orphan, ids = _incident(root, monkeypatch)
    _write_manifest(root, ledger_item_ids=ids, rows=[{"id": "C1"}])
    assert rl.late_rows(root, RUN) == []
    assert not rl._staged_ledger_lacks(record_dir(root, RUN), orphan)
    _write_manifest(root, ledger_item_ids=[i for i in ids if i != orphan], rows=[{"id": "C1"}])
    assert rl.late_rows(root, RUN) == [orphan]
    assert rl._staged_ledger_lacks(record_dir(root, RUN), orphan)


def test_no_manifest_row_and_no_ledger_list_reads_nothing_lacking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _, orphan, _ = _incident(root, monkeypatch)
    assert not rl._staged_ledger_lacks(record_dir(root, RUN), orphan)
    _write_manifest(root, rows=[])
    assert not rl._staged_ledger_lacks(record_dir(root, RUN), orphan)
