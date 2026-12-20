"""dispatch.ask_stage answers parked, staging nothing, for a run carrying a stop_after=plan marker."""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import ask_stage
from coordinator_core.ops.dispatch_emit.ask_contract import PARK_SOURCE_REPLY_KEY, PARKED_REPLY_KEY, STOP_AFTER_FILE, record_dir
from coordinator_core.ops.dispatch_emit.ask_stage import _handler
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import PLAN, PLAN_REL, read_stage_reply
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from pathlib import Path
import pytest

_RUN = "parkrun"


def _seed(root) -> None:
    (root / ".git").mkdir(exist_ok=True)
    write_run_scripts(root, _RUN)
    (root / PLAN_REL).parent.mkdir(parents=True, exist_ok=True)
    (root / PLAN_REL).write_text(PLAN, encoding="utf-8", newline="\n")


def _marker(root, text: str) -> Path:
    path = record_dir(root, _RUN) / STOP_AFTER_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _params() -> dict:
    return {"run_id": _RUN, "plan_path": PLAN_REL, "writes": []}


def test_marker_parks_without_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(tmp_path)
    _marker(tmp_path, json.dumps({"stop_after": "plan", "at": "2026-10-21T00:00:00Z", "from": None}))
    monkeypatch.setattr(ask_stage, "stage", lambda *a, **k: (_ for _ in ()).throw(AssertionError("staged")))

    reply = _handler(_params(), repo_root=tmp_path)

    assert reply == {
        PARKED_REPLY_KEY: "plan", "plan_path": PLAN_REL,
        PARK_SOURCE_REPLY_KEY: {"run_id": _RUN, "from": "", "inherited": False},
    }
    assert not (record_dir(tmp_path, _RUN) / "manifest.json").exists()


def test_park_stamps_the_run_stage_halted(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, write_run_stage

    _seed(tmp_path)
    write_run_stage(tmp_path, _RUN, "minted")
    _marker(tmp_path, json.dumps({"stop_after": "plan"}))

    assert _handler(_params(), repo_root=tmp_path)[PARKED_REPLY_KEY] == "plan"
    assert read_run_stage(tmp_path, _RUN)["stage"] == "halted"


def test_unparked_stage_call_never_stamps_halted(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, write_run_stage

    _seed(tmp_path)
    write_run_stage(tmp_path, _RUN, "minted")
    _handler(_params(), repo_root=tmp_path)
    assert read_run_stage(tmp_path, _RUN)["stage"] != "halted"


def test_parked_reply_plan_path_none_when_absent(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    _marker(tmp_path, json.dumps({"stop_after": "plan"}))

    reply = _handler({"run_id": _RUN, "sizing_path": "x.yaml"}, repo_root=tmp_path)

    assert reply[PARKED_REPLY_KEY] == "plan" and reply["plan_path"] is None
    assert reply[PARK_SOURCE_REPLY_KEY] == {"run_id": _RUN, "from": "", "inherited": False}


def test_absent_marker_stages_as_today(tmp_path: Path) -> None:
    _seed(tmp_path)

    reply = _handler(_params(), repo_root=tmp_path)

    assert PARKED_REPLY_KEY not in reply and "error" not in reply
    assert read_stage_reply(tmp_path, reply)["rows"]


def test_malformed_marker_stages_as_today(tmp_path: Path) -> None:
    _seed(tmp_path)
    marker = _marker(tmp_path, "{not json")

    reply = _handler(_params(), repo_root=tmp_path)

    assert PARKED_REPLY_KEY not in reply and "error" not in reply
    assert marker.exists()


def test_other_stop_value_stages_as_today(tmp_path: Path) -> None:
    _seed(tmp_path)
    _marker(tmp_path, json.dumps({"stop_after": "review"}))

    reply = _handler(_params(), repo_root=tmp_path)

    assert PARKED_REPLY_KEY not in reply


def test_marker_holds_until_the_park_is_recorded(tmp_path: Path) -> None:
    _seed(tmp_path)
    marker = _marker(tmp_path, json.dumps({"stop_after": "plan"}))

    first = _handler(_params(), repo_root=tmp_path)
    assert first[PARKED_REPLY_KEY] == "plan" and marker.exists()

    # The parked reply was lost: nothing recorded the park, so the run parks again.
    again = _handler(_params(), repo_root=tmp_path)
    assert again[PARKED_REPLY_KEY] == "plan" and marker.exists()

    (record_dir(tmp_path, _RUN) / "halted.json").write_text(json.dumps({"halted": "parked"}), encoding="utf-8")
    resumed = _handler(_params(), repo_root=tmp_path)
    assert PARKED_REPLY_KEY not in resumed and "error" not in resumed and not marker.exists()
    assert (record_dir(tmp_path, _RUN) / "manifest.json").is_file()


_ANCESTOR = "ancestorrun"


def _ancestor_marker(root, parked: bool = False) -> Path:
    adir = record_dir(root, _ANCESTOR)
    adir.mkdir(parents=True, exist_ok=True)
    (adir / STOP_AFTER_FILE).write_text(json.dumps({"stop_after": "plan"}), encoding="utf-8")
    if parked:
        (adir / "halted.json").write_text(json.dumps({"halted": "parked"}), encoding="utf-8")
    rdir = record_dir(root, _RUN)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "run.json").write_text(json.dumps({"chain_parent": _ANCESTOR}), encoding="utf-8")
    return rdir


def test_ancestor_marker_parks_a_markerless_successor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(tmp_path)
    rdir = _ancestor_marker(tmp_path)
    monkeypatch.setattr(ask_stage, "stage", lambda *a, **k: (_ for _ in ()).throw(AssertionError("staged")))

    reply = _handler(_params(), repo_root=tmp_path)

    assert reply == {
        PARKED_REPLY_KEY: "plan", "plan_path": PLAN_REL,
        PARK_SOURCE_REPLY_KEY: {"run_id": _ANCESTOR, "from": "", "inherited": True},
    }
    assert not (rdir / "manifest.json").exists()
    assert (record_dir(tmp_path, _ANCESTOR) / STOP_AFTER_FILE).exists()


def test_successor_that_recorded_its_park_stages(tmp_path: Path) -> None:
    _seed(tmp_path)
    rdir = _ancestor_marker(tmp_path)
    (rdir / "halted.json").write_text(json.dumps({"halted": "parked"}), encoding="utf-8")

    reply = _handler(_params(), repo_root=tmp_path)

    assert PARKED_REPLY_KEY not in reply and "error" not in reply
    assert (record_dir(tmp_path, _RUN) / "manifest.json").is_file()
    assert (record_dir(tmp_path, _ANCESTOR) / STOP_AFTER_FILE).exists()


def _xs_run_sizing(root, tshirt: str) -> None:
    import yaml

    rel = "state/sizings/2026-12-19-xs.yaml"
    doc = {
        "schema": "sizing-object", "name": "xs", "intent": "x", "estimate": {"tshirt": tshirt, "provisional": True},
        "route": {"XS": "dispatch", "M": "plan"}[tshirt], "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"}, "interaction_mode": "pm",
    }
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    (record_dir(root, _RUN) / "run.json").write_text(json.dumps({"sizing_rel": rel}), encoding="utf-8")


def test_an_xs_run_with_no_plan_parks_with_sized_xs_in_the_park_source(tmp_path: Path) -> None:
    _seed(tmp_path)
    _marker(tmp_path, json.dumps({"stop_after": "plan"}))
    _xs_run_sizing(tmp_path, "XS")

    reply = _handler({"run_id": _RUN, "writes": []}, repo_root=tmp_path)

    assert reply[PARKED_REPLY_KEY] == "plan" and reply["plan_path"] is None
    assert reply[PARK_SOURCE_REPLY_KEY]["sized_xs"] is True
    assert not (record_dir(tmp_path, _RUN) / "manifest.json").exists()


def test_an_m_run_with_no_plan_and_an_xs_run_with_a_plan_carry_no_sized_xs(tmp_path: Path) -> None:
    _seed(tmp_path)
    _marker(tmp_path, json.dumps({"stop_after": "plan"}))
    _xs_run_sizing(tmp_path, "M")
    assert "sized_xs" not in _handler({"run_id": _RUN, "writes": []}, repo_root=tmp_path)[PARK_SOURCE_REPLY_KEY]
    _xs_run_sizing(tmp_path, "XS")
    assert "sized_xs" not in _handler(_params(), repo_root=tmp_path)[PARK_SOURCE_REPLY_KEY]


def test_a_sized_xs_halt_does_not_discharge_its_marker_so_a_plain_refire_parks_again(tmp_path: Path) -> None:
    _seed(tmp_path)
    marker = _marker(tmp_path, json.dumps({"stop_after": "plan"}))
    (record_dir(tmp_path, _RUN) / "halted.json").write_text(json.dumps({"halted": "parked", "sized_xs": True}), encoding="utf-8")

    reply = _handler(_params(), repo_root=tmp_path)

    assert reply[PARKED_REPLY_KEY] == "plan"
    assert marker.exists()


def test_unrelated_ancestor_marker_does_not_park(tmp_path: Path) -> None:
    _seed(tmp_path)
    adir = record_dir(tmp_path, _ANCESTOR)
    adir.mkdir(parents=True, exist_ok=True)
    (adir / STOP_AFTER_FILE).write_text(json.dumps({"stop_after": "plan"}), encoding="utf-8")

    reply = _handler(_params(), repo_root=tmp_path)

    assert PARKED_REPLY_KEY not in reply
