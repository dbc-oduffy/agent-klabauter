"""A resume of a stamped halted run keeps its run id verbatim: the stamp is never appended a second time.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_resume_run_id_verbatim.py -q
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import sizing_intake_contract as contract
from coordinator_core.ops.dispatch_emit import ask_compose, halted_run, op
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import refire_target_run_id

_SIZING = "state/sizings/2026-11-14-slice.yaml"
_STAMPED = "warp-2026-11-14-slice-20261114T120000-7ab0fc"
_ONE_STAMP = re.compile(r"-\d{8}T\d{6}-[0-9a-f]{6}$")
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    doc = contract.intake_record(name="slice", turn={"text": "plan the slice", "turn": 1}, today="2026-11-14")
    (tmp_path / _SIZING).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    return tmp_path


def _halt(repo: Path, run_id: str) -> None:
    record_dir(repo, run_id).mkdir(parents=True, exist_ok=True)
    halted_run.write_halt_marker(record_dir(repo, run_id), halted="criterion", sizing_rel=_SIZING)


def test_the_refire_target_of_a_stamped_halt_is_the_halt_itself() -> None:
    assert refire_target_run_id(_STAMPED) == _STAMPED
    assert refire_target_run_id(_STAMPED, None) == _STAMPED


def test_the_deliberate_minted_successor_still_wins() -> None:
    successor = "warp-2026-11-14-slice-20261114T130000-aaaaaa"
    assert refire_target_run_id(_STAMPED, successor) == successor


def test_a_stamped_sizing_stem_is_stripped_to_one_stamp() -> None:
    assert op._unstamped_stem(f"state/sizings/{_STAMPED}.yaml") == "2026-11-14-slice"
    assert op._unstamped_stem(f"state/sizings/{_STAMPED}-20261114T120000-7ab0fc.yaml") == "2026-11-14-slice"
    assert op._unstamped_stem(_SIZING) == "2026-11-14-slice"


def test_the_resume_launcher_hands_its_child_the_halted_run_id_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.hooks import submit_engine_ask as hook
    from coordinator_core.hooks.tests import test_submit_engine_ask as hook_tests

    root = hook_tests._repo(tmp_path)
    hook_tests._staged_run_whose_script_returned_a_halt(root, monkeypatch)
    monkeypatch.setattr(hook, "_spawn_recompose", lambda r, run_id: True)
    launches: list = []

    def launch(root_, parent_id, children, session_id):
        launches.append((parent_id, list(children)))
        return root_ / "launcher.mjs"

    hook.evaluate(
        hook_tests._payload(root, {"sizing": hook_tests._C4_SIZING}, session_id=hook_tests._C4_OWNER),
        emit=hook_tests._Emit(), launch=launch,
    )
    (parent_id, (child,)) = launches[0]
    assert child.run_id == hook_tests._C4_RUN
    assert len(_ONE_STAMP.findall(child.run_id)) == 1
    assert child.emit_params["launcher_id"] == parent_id and parent_id.startswith(f"resume-{hook_tests._C4_RUN}-")


def test_a_halt_closed_for_an_engine_swap_mints_one_stamp_never_a_second_on_the_old_id(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _halt(repo, _STAMPED)
    monkeypatch.setattr(op, "_closed_for_fresh_refire", lambda root, run_id, successor=None: run_id == _STAMPED)
    reply = op._dispatch_emit({"ask": True, "sizing_path": _SIZING, "target_root": str(repo)})
    assert "error" not in reply, reply
    head = "warp-2026-11-14-slice-"
    assert reply["run_id"] != _STAMPED and reply["run_id"].startswith(head)
    assert re.fullmatch(r"\d{8}T\d{6}-[0-9a-f]{6}", reply["run_id"][len(head):])


@pytest.mark.parametrize("named", [False, True], ids=["by-sizing", "by-reserved-run-id"])
def test_an_emit_resuming_a_stamped_halt_replies_with_that_run_id_unchanged(repo: Path, named: bool) -> None:
    _halt(repo, _STAMPED)
    params = {"ask": True, "sizing_path": _SIZING, "target_root": str(repo)}
    if named:
        params["reserved_run_id"] = _STAMPED
    reply = op._dispatch_emit(params)
    assert "error" not in reply, reply
    assert reply["run_id"] == _STAMPED
    assert len(_ONE_STAMP.findall(reply["run_id"])) == 1
    assert Path(reply["path"]).name == f"{_STAMPED}.workflow.mjs"
