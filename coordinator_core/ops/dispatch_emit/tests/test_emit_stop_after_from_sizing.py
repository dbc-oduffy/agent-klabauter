"""dispatch.emit honours a sizing's em_analysis.stop_after on the ask route.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_emit_stop_after_from_sizing.py -q
"""

from __future__ import annotations

import pytest
import yaml

from coordinator_core.ops import sizing_intake_contract as contract
from coordinator_core.ops.dispatch_emit import ask_compose, cli
from coordinator_core.ops.dispatch_emit.ask_contract import OP_ASK_STAGE, RUN_DIR_ROOT, STOP_AFTER_KEY
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

REL = "state/sizings/2026-10-21-slice.yaml"
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
STAGE_TEXT = OP_ASK_STAGE


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    return tmp_path


def _put(repo, stop=None) -> None:
    doc = contract.intake_record(name="slice", turn={"text": "plan it", "turn": 4}, today="2026-10-21")
    if stop is not None:
        doc["em_analysis"][STOP_AFTER_KEY] = stop
    (repo / REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


def _emit(repo, *extra):
    code = cli.main(["--ask", "--sizing", REL, "--repo-root", str(repo), *extra])
    scripts = sorted((repo / RUN_DIR_ROOT).glob("*.workflow.mjs"))
    return code, (scripts[-1].read_text(encoding="utf-8") if scripts else "")


def test_sizing_without_stop_after_composes_stage(repo) -> None:
    _put(repo)
    code, script = _emit(repo)
    assert code == 0
    assert STAGE_TEXT in script


def test_sizing_stop_after_plan_composes_no_stage(repo) -> None:
    _put(repo, stop="plan")
    code, script = _emit(repo)
    assert code == 0
    assert script and STAGE_TEXT not in script


def test_non_plan_sizing_stop_after_refuses(repo, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, stop="execute")
    code, script = _emit(repo)
    assert code != 0
    assert not script
    assert "stop_after" in capsys.readouterr().err


def _marked_parent(repo, run_id: str = "ask-20261104T170113-26e46c") -> str:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_stop_after_marker

    d = record_dir(repo, run_id)
    d.mkdir(parents=True)
    write_stop_after_marker(d, "plan", "test")
    return run_id


def _chained(repo, **extra):
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    return _dispatch_emit({"ask": True, "sizing_path": REL, "target_root": str(repo), **extra})


def _latest_script(repo):
    scripts = sorted((repo / RUN_DIR_ROOT).glob("*.workflow.mjs"))
    return scripts[-1].read_text(encoding="utf-8") if scripts else ""


def test_chained_emit_inherits_parent_stop_after_and_persists_marker(repo) -> None:
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_FILE, record_dir

    _put(repo)
    parent = _marked_parent(repo)
    reply = _chained(repo, chain_parent=parent)
    assert "error" not in reply
    assert STAGE_TEXT not in _latest_script(repo)
    run_dir = record_dir(repo, reply["run_id"])
    assert json.loads((run_dir / STOP_AFTER_FILE).read_text())[STOP_AFTER_KEY] == "plan"
    assert json.loads((run_dir / "run.json").read_text())["chain_parent"] == parent


def test_chained_emit_without_marked_parent_still_stages(repo) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_FILE, record_dir

    _put(repo)
    record_dir(repo, "ask-20261104T170113-26e46c").mkdir(parents=True)
    reply = _chained(repo, chain_parent="ask-20261104T170113-26e46c")
    assert STAGE_TEXT in _latest_script(repo)
    assert not (record_dir(repo, reply["run_id"]) / STOP_AFTER_FILE).exists()


def test_chain_parent_without_record_dir_refuses(repo) -> None:
    _put(repo)
    with pytest.raises(ValueError, match="chain_parent"):
        _chained(repo, chain_parent="ask-20261104T170113-aaaaaa")


def test_staged_target_run_takes_no_inherited_stop_after_and_refuses_its_own(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    import types
    from datetime import datetime as real_datetime

    from coordinator_core.ops.dispatch_emit import op
    from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_FILE, record_dir

    class _FixedNow:
        @staticmethod
        def now() -> datetime:
            return real_datetime(2026, 11, 4, 17, 1, 59)

    monkeypatch.setattr(op, "datetime", _FixedNow)
    monkeypatch.setattr(op, "uuid", types.SimpleNamespace(uuid4=lambda: types.SimpleNamespace(hex="9a73a4ffff")))
    _put(repo)
    parent = _marked_parent(repo)
    d = record_dir(repo, "warp-2026-10-21-slice-20261104T170159-9a73a4")
    d.mkdir(parents=True)
    (d / "manifest.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="already staged"):
        _chained(repo, chain_parent=parent, stop_after="plan")
    _chained(repo, chain_parent=parent)
    assert not (d / STOP_AFTER_FILE).is_file()


def test_resuming_a_parked_chained_run_does_not_repark_but_a_fresh_successor_does(repo) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED, STOP_AFTER_PLAN, record_dir
    from coordinator_core.ops.dispatch_emit.op import _inherited_stop_after

    parked = _marked_parent(repo, "warp-2026-11-04-slice-20261104T170159-9a73a4")
    halted_run._write(record_dir(repo, parked), {"halted": HALT_PARKED})
    assert _inherited_stop_after(repo, "warp-2026-11-04-slice-20261104T171000-bbbbbb", None, parked) is None
    fresh = _marked_parent(repo, "ask-20261104T170113-26e46c")
    assert _inherited_stop_after(repo, "warp-2026-11-04-slice-20261104T171000-cccccc", fresh) == STOP_AFTER_PLAN
    assert _inherited_stop_after(repo, "warp-2026-11-04-slice-20261104T171000-dddddd", None, fresh) is None
    halted_run._write(record_dir(repo, fresh), {"halted": "dependents_unstarted", "status": halted_run.STATUS_HALTED})
    assert _inherited_stop_after(repo, "warp-2026-11-04-slice-20261104T171000-dddddd", None, fresh) == STOP_AFTER_PLAN


def test_non_ask_route_refuses_marked_chain_parent(repo) -> None:
    from coordinator_core.ops.dispatch_emit.op import _refuse_non_ask_chain_parent

    parent = _marked_parent(repo)
    with pytest.raises(ValueError, match="stop_after"):
        _refuse_non_ask_chain_parent({"chain_parent": parent, "target_root": str(repo)})
    _refuse_non_ask_chain_parent({"chain_parent": "ask-20261104T170113-bbbbbb", "target_root": str(repo)})


def test_a_staged_halted_run_inherits_no_park_so_its_resume_executes(repo) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_PLAN, record_dir
    from coordinator_core.ops.dispatch_emit.op import _inherited_stop_after

    staged = _marked_parent(repo, "warp-2026-11-04-slice-20261104T170159-9a73a4")
    rd = record_dir(repo, staged)
    halted_run._write(rd, {"halted": "dependents_unstarted"})
    assert hrr.inherited_stop_after(repo, rd) == STOP_AFTER_PLAN
    (rd / "manifest.json").write_text("{}", encoding="utf-8")
    assert hrr.inherited_stop_after(repo, rd) is None
    assert _inherited_stop_after(repo, "warp-2026-11-04-slice-20261104T171000-eeeeee", None, staged) is None


XS_REL = "state/sizings/2026-12-19-xs-slice.yaml"


def _put_xs(repo) -> None:
    doc = {
        "schema": "sizing-object", "name": "xs fixture", "intent": "exercise stop_after on XS",
        "estimate": {"tshirt": "XS", "provisional": True}, "route": "dispatch", "detents": [], "fork": None,
        "xl_exit": None, "status": "sized", "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "y", "on": "2026-12-19", "mode": "pm"}},
    }
    (repo / XS_REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


def test_explicit_plan_stop_on_a_recorded_xs_sizing_is_refused_before_any_run_dir(repo) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    _put_xs(repo)
    with pytest.raises(ValueError, match="recorded XS"):
        _dispatch_emit({"ask": True, "sizing_path": XS_REL, "target_root": str(repo), "writes": ["a.py"], "stop_after": "plan"})
    written = {p.name for p in (repo / RECORD_DIR_ROOT).glob("*/*")} if (repo / RECORD_DIR_ROOT).exists() else set()
    assert not written & {"stop-after.json", "run.json", "manifest.json", "ask.md"}


def test_plan_stop_on_a_non_xs_sizing_is_not_refused_by_the_xs_check(repo) -> None:
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    _put(repo)
    reply = _dispatch_emit({"ask": True, "sizing_path": REL, "target_root": str(repo), "stop_after": "plan"})
    assert "error" not in reply
    assert STAGE_TEXT not in _latest_script(repo)


def test_clear_beats_the_sizing_stop_and_a_chain_parent_marker_and_is_recorded(repo) -> None:
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_PARK_CUT_FILE, STOP_AFTER_FILE, record_dir
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    _put(repo, stop="plan")
    parent = _marked_parent(repo)
    reply = _dispatch_emit(
        {"ask": True, "sizing_path": REL, "target_root": str(repo), "chain_parent": parent, "stop_after": "none"}
    )
    assert "error" not in reply
    assert STAGE_TEXT in _latest_script(repo)
    run_dir = record_dir(repo, reply["run_id"])
    assert not (run_dir / STOP_AFTER_FILE).exists()
    assert json.loads((run_dir / RESUME_PARK_CUT_FILE).read_text(encoding="utf-8")) == {"cut": "clear"}


def test_a_sized_xs_halt_keeps_its_marker_through_a_plain_refire_but_a_plain_park_discharges_it(repo) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED, STOP_AFTER_PLAN, SIZED_XS_FIELD, record_dir
    from coordinator_core.ops.dispatch_emit.op import _inherited_stop_after

    own = "warp-2026-11-04-slice-20261104T170159-9a73a4"
    _marked_parent(repo, own)
    halted_run._write(record_dir(repo, own), {"halted": HALT_PARKED})
    assert _inherited_stop_after(repo, own, None) is None
    halted_run._write(record_dir(repo, own), {"halted": HALT_PARKED, SIZED_XS_FIELD: True})
    assert _inherited_stop_after(repo, own, None) == STOP_AFTER_PLAN
