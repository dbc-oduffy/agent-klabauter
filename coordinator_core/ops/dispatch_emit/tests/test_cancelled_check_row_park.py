"""workflow.cancelled_check with a row_id replies `parked` for a row parked on the run chain."""

import json

import pytest

from coordinator_core import _settings_home
from coordinator_core.ops.dispatch_emit import run_cancel, run_park_rows
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

PRED = "warp-2026-11-15-aaaaaa-1-foo-20261115T000000-bbbbbb"
RUN = "warp-2026-11-15-aaaaaa-1-foo-20261115T010000-cccccc"


@pytest.fixture(autouse=True)
def _isolated_machine_local(tmp_path, monkeypatch):
    monkeypatch.setattr(_settings_home, "machine_local_dir", lambda: tmp_path / "ml-home")


def _root(tmp_path):
    (tmp_path / ".git").mkdir()
    return tmp_path


def _dir(root, run, **run_json):
    d = root / RECORD_DIR_ROOT / run
    d.mkdir(parents=True, exist_ok=True)
    if run_json:
        (d / "run.json").write_text(json.dumps(run_json), encoding="utf-8")
    return d


def _check(root, **params):
    return run_cancel._cancelled_check_handler({"run_id": RUN, **params}, repo_root=root)


def test_row_parked_on_predecessor_run_replies_parked(tmp_path):
    root = _root(tmp_path)
    pred = _dir(root, PRED)
    _dir(root, RUN, resumed_from=PRED)
    run_park_rows.record(pred, [{"row": "scope-2", "reason": "native paths withheld"}], "2026-12-18T01:01:52Z")
    assert _check(root, row_id="scope-2") == {
        "cancelled": False, "run_id": RUN, "parked": {"row": "scope-2", "reason": "native paths withheld"},
    }


def test_row_parked_on_own_run_replies_parked_and_other_row_does_not(tmp_path):
    root = _root(tmp_path)
    d = _dir(root, RUN)
    run_park_rows.record(d, [{"row": "scope-2", "reason": "late park"}], "2026-12-18T01:01:52Z")
    assert _check(root, row_id="scope-2")["parked"] == {"row": "scope-2", "reason": "late park"}
    assert _check(root, row_id="scope-1") == {"cancelled": False, "run_id": RUN}


def test_without_row_id_the_reply_carries_no_parked_key(tmp_path):
    root = _root(tmp_path)
    d = _dir(root, RUN)
    run_park_rows.record(d, [{"row": "scope-2", "reason": "late park"}], "2026-12-18T01:01:52Z")
    assert _check(root) == {"cancelled": False, "run_id": RUN}


def test_released_row_is_not_parked(tmp_path):
    root = _root(tmp_path)
    d = _dir(root, RUN)
    run_park_rows.record(d, [{"row": "scope-2", "reason": "late park"}], "2026-12-18T01:01:52Z")
    run_park_rows.record(d, [{"row": "scope-2", "reason": "released", "release": True}], "2026-12-18T01:02:00Z")
    assert "parked" not in _check(root, row_id="scope-2")


def test_cancel_wins_over_park(tmp_path):
    root = _root(tmp_path)
    d = _dir(root, RUN, sizing_rel="state/sizings/2026-11/2026-11-15-foo.yaml")
    run_park_rows.record(d, [{"row": "scope-2", "reason": "late park"}], "2026-12-18T01:01:52Z")
    run_cancel._handler({"run_id": RUN}, repo_root=root)
    reply = _check(root, row_id="scope-2")
    assert reply["cancelled"] is True and "parked" not in reply


def test_unsafe_row_id_type_is_refused(tmp_path):
    root = _root(tmp_path)
    assert "error" in _check(root, row_id="")
