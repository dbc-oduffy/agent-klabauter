"""A kept blob off HEAD refuses the halted landing unless the run's marker released that path."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run_landed as hrl
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.tests.test_halted_run_landed_foreign_withheld import _ten_withheld

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

OFF = "scripts/lib/install_shell_utils.py"


@pytest.fixture(autouse=True)
def _stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hrl, "_launch", lambda root, run_id: True)
    monkeypatch.setattr("coordinator_core.machine_resolver.registry_get", lambda key: None)


def _off_head(monkeypatch: pytest.MonkeyPatch, paths: list) -> None:
    monkeypatch.setattr(land_run, "chain_blobs_off_head", lambda root, run_id: list(paths))


def _release(root: Path, rid: str, path: str) -> None:
    marker = root / "state" / "warp" / rid / "halted.json"
    doc = json.loads(marker.read_text(encoding="utf-8"))
    doc["released_paths"] = {path: {"reason": "hand-fixed by the EM", "at": "2026-12-01T00:00:00Z"}}
    marker.write_text(json.dumps(doc), encoding="utf-8")


def test_an_unreleased_off_head_path_still_refuses(tmp_path, monkeypatch) -> None:
    rid, landed, _own, peer = _ten_withheld(tmp_path)
    _off_head(monkeypatch, [OFF])

    out = hrl._handler({"run_id": rid, "sha": landed, "dropped": peer}, tmp_path)

    assert out["ok"] is False
    assert f"kept or evicted blob differs from HEAD for {OFF}" in out["error"]


def test_a_path_the_run_released_no_longer_refuses(tmp_path, monkeypatch) -> None:
    rid, landed, _own, peer = _ten_withheld(tmp_path)
    _off_head(monkeypatch, [OFF])
    _release(tmp_path, rid, OFF)

    out = hrl._handler({"run_id": rid, "sha": landed, "dropped": peer}, tmp_path)

    assert out["ok"] is True and out["written"] is True, out


def test_releasing_one_path_leaves_another_off_head_path_refused(tmp_path, monkeypatch) -> None:
    rid, landed, _own, peer = _ten_withheld(tmp_path)
    _off_head(monkeypatch, [OFF, "other.py"])
    _release(tmp_path, rid, OFF)

    out = hrl._handler({"run_id": rid, "sha": landed, "dropped": peer}, tmp_path)

    assert out["ok"] is False
    assert "differs from HEAD for other.py;" in out["error"] and OFF not in out["error"]


def test_a_path_a_landed_sha_changed_but_nobody_released_still_refuses(tmp_path, monkeypatch) -> None:
    rid, landed, own, peer = _ten_withheld(tmp_path)
    _off_head(monkeypatch, [own[0]])

    out = hrl._handler({"run_id": rid, "sha": landed, "dropped": peer}, tmp_path)

    assert out["ok"] is False and f"differs from HEAD for {own[0]}" in out["error"]


def test_the_problem_helper_exempts_a_case_variant_of_the_released_path(tmp_path, monkeypatch) -> None:
    rid, _landed, _own, _peer = _ten_withheld(tmp_path)
    _release(tmp_path, rid, OFF)
    _off_head(monkeypatch, ["Scripts/Lib/install_shell_utils.py"])

    assert hrl._chain_off_head_problem(tmp_path, rid) is None
