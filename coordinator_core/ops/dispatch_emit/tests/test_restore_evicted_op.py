"""Registration and resume ordering for the fenced restore operation."""
import pytest

from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_REFUSAL, STOP_AFTER_PLAN
from coordinator_core.ops.dispatch_emit.restore_evicted_op import _handler
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose


def test_restore_refuses_invalid_run_id(tmp_path):
    with pytest.raises(CallerFacingValidationError):
        _handler({"run_id": "../peer"}, tmp_path)


def test_restore_op_leaves_a_live_sibling_hunk_in_the_shared_file_and_reports_it_skipped(tmp_path):
    import json

    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import write_object
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
    from coordinator_core.ops.dispatch_emit.restore_evicted_op import RESTORE_NOTHING_REFUSAL
    from coordinator_core.ops.dispatch_emit.tests.test_halt_tree_evict import RUN, _declare, _evicted_world

    repo, rec, _ = _evicted_world(tmp_path)
    _declare(repo, RUN, ["t.py"])
    state_rec = repo / "state" / "warp" / RUN
    (state_rec / "withheld-blobs").mkdir(parents=True, exist_ok=True)
    (state_rec / "evicted.json").write_text((rec / "evicted.json").read_text(), encoding="utf-8")
    oid = write_object(resolve_git_common_dir(repo), b"blob", b"a = 2\n")
    (state_rec / WITHHELD_OWN_DELTA_FILE).write_text(json.dumps({"paths": {"t.py": {"blob": oid}}}), encoding="utf-8")
    sibling = b"a = 1\nsibling = 1\n"
    (repo / "t.py").write_bytes(sibling)

    out = _handler({"run_id": RUN}, repo)

    assert out["refused"] == RESTORE_NOTHING_REFUSAL
    assert out["paths"]["t.py"] == {"status": "skipped", "reason": "restore-drift"}
    assert (repo / "t.py").read_bytes() == sibling


def test_resume_restores_before_the_first_worktree_leg():
    script = _compose(restore_evicted_run=True)
    assert script.index("await engineOp('dispatch.restore_evicted'") < script.index("label: 'size'")
    assert "label: 'restore-evicted'" not in script
    assert "dispatch.restore_evicted" not in _compose()


@pytest.mark.parametrize("shape", [
    {"prompt": None, "sizing_rel": "state/sizings/x.yaml"},
    {"prompt": None, "sizing_rel": "state/sizings/x.yaml", "stop_after": STOP_AFTER_PLAN},
    {"stop_after": STOP_AFTER_PLAN},
])
def test_resume_shapes_restore_before_first_phase_and_halt_on_refusal(shape):
    script = _compose(restore_evicted_run=True, **shape)
    restore = script.index("await engineOp('dispatch.restore_evicted'")
    assert restore < script.index("phase('")
    assert "label: 'restore-evicted'" not in script
    halt = script.index(f"return {{ halted: '{HALT_REFUSAL}', kind: '{HALT_REFUSAL}', reason: 'restore-evicted: '")
    assert restore < script.index("_restore.refused") < halt < script.index("phase('")
