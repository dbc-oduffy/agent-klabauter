"""Registration and resume ordering for the fenced restore operation."""
import re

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

    assert "refused" not in out
    assert out["paths"]["t.py"] == {"status": "skipped", "reason": "restore-drift"}
    assert (repo / "t.py").read_bytes() == sibling


def _op_world(tmp_path, *, declare=("t.py",), own_deltas=True):
    import json

    from coordinator_core.ops.dispatch_emit.tests.test_halt_tree_evict import RUN, _declare, _evicted_world

    repo, rec, _ = _evicted_world(tmp_path)
    _declare(repo, RUN, list(declare))
    state_rec = repo / "state" / "warp" / RUN
    (state_rec / "withheld-blobs").mkdir(parents=True, exist_ok=True)
    (state_rec / "evicted.json").write_text((rec / "evicted.json").read_text(), encoding="utf-8")
    if own_deltas:
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_objects import write_object
        from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

        common = resolve_git_common_dir(repo)
        paths = {rel: {"blob": write_object(common, b"blob", b"x = 9\n")} for rel in declare}
        (state_rec / WITHHELD_OWN_DELTA_FILE).write_text(json.dumps({"paths": paths}), encoding="utf-8")
    return repo, state_rec, json.loads((rec / "evicted.json").read_text())


def test_a_path_holding_the_runs_own_journaled_edit_is_superseded_and_the_op_does_not_refuse(tmp_path):
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.tests.test_halt_tree_evict import RUN

    repo, state_rec, _ = _op_world(tmp_path, declare=("t.py", "u.py"))
    own_edit_journal.append(state_rec, "t.py", "edit", "a = 1", "a = 7")
    own_edit_journal.append(state_rec, "u.py", "edit", "u = 1", "u = 7")
    (repo / "t.py").write_bytes(b"a = 7\n")
    (repo / "u.py").write_bytes(b"u = 7\n")

    out = _handler({"run_id": RUN}, repo)

    assert "refused" not in out
    assert {p: v["status"] for p, v in out["paths"].items()} == {
        "t.py": "own-edit-superseded", "u.py": "own-edit-superseded"}
    assert (repo / "t.py").read_bytes() == b"a = 7\n"


def test_a_foreign_write_beside_a_journaled_own_edit_is_left_untouched_and_does_not_refuse(tmp_path):
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.tests.test_halt_tree_evict import RUN

    repo, state_rec, _ = _op_world(tmp_path, declare=("t.py", "u.py"))
    own_edit_journal.append(state_rec, "t.py", "edit", "a = 1", "a = 7")
    (repo / "t.py").write_bytes(b"a = 7\n")
    (repo / "u.py").write_bytes(b"u = 1\nforeign = 1\n")

    out = _handler({"run_id": RUN}, repo)

    assert "refused" not in out
    assert out["paths"]["u.py"] == {"status": "skipped", "reason": "restore-drift"}
    assert (repo / "u.py").read_bytes() == b"u = 1\nforeign = 1\n"


def test_a_refusal_is_a_string_naming_the_path_and_both_blobs(tmp_path):
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
    from coordinator_core.ops.dispatch_emit.restore_evicted_op import RESTORE_NOTHING_REFUSAL
    from coordinator_core.ops.dispatch_emit.tests.test_halt_tree_evict import RUN

    repo, _state_rec, index = _op_world(tmp_path, declare=("t.py", "u.py"), own_deltas=False)

    out = _handler({"run_id": RUN}, repo)

    refused = out["refused"]
    assert isinstance(refused, str) and refused.startswith(RESTORE_NOTHING_REFUSAL)
    assert "t.py" in refused and index["t.py"]["blob"] in refused and blob_sha(b"a = 1\n") in refused
    assert "null" not in refused.lower()


def _null_normalizer(script):
    """The emitted loop that nulls a string 'null'/'' error or refused, as one JS function over a reply."""
    import re

    match = re.search(r"for\(const (_\w+) of\['error','refused'\]\)\{.*?\}\n(?=if\(!)", script, re.S)
    assert match, "the relay normalization is not in the composed resume preamble"
    var = re.search(r"const _v=(_\w+)&&", match.group(0)).group(1)
    return var, match.group(0)


def test_a_relay_reply_carrying_string_null_fields_resumes_and_a_real_error_still_halts():
    import json
    import re
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    script = _compose(restore_evicted_run=True)
    var, loop = _null_normalizer(script)
    relay_try = script[script.index("try{let ", script.index("dispatch.restore_evicted") - 120):]
    check = re.search(r"if\(!" + re.escape(var) + r"\|\|typeof " + re.escape(var) + r"!==.object.\|\|" + re.escape(var)
                      + r"\.error\)", relay_try)
    assert check and relay_try.index(loop) < check.start(), "normalization must precede the error check"
    refused_throw = f"if({var}&&{var}.refused)throw"
    assert refused_throw in relay_try and relay_try.index(loop) < relay_try.index(refused_throw)
    program = (
        f"const run = (reply) => {{ let {var} = reply; {loop}\n"
        f"  if (!{var} || typeof {var} !== 'object' || {var}.error) return 'halt-error:' + {var}.error;\n"
        f"  return {var}.refused ? 'halt-refused:' + {var}.refused : 'resumed'; }};\n"
        "console.log(JSON.stringify(JSON.parse(process.argv[1]).map(run)));"
    )
    replies = [
        {"paths": {}, "refused": "null", "error": "null"},
        {"paths": {}, "refused": "", "error": " NULL "},
        {"paths": {}, "refused": None, "error": None},
        {"paths": {}, "refused": "restore-evicted-nothing-restored: t.py (x)", "error": "null"},
        {"paths": {}, "refused": "null", "error": "denied by guard"},
    ]
    proc = subprocess.run([node, "-e", program, json.dumps(replies)], capture_output=True, text=True, timeout=60,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == [
        "resumed", "resumed", "resumed",
        "halt-refused:restore-evicted-nothing-restored: t.py (x)", "halt-error:denied by guard",
    ]


def test_the_relay_schema_types_paths_as_an_object_and_refused_and_error_as_string_or_null():
    from coordinator_core.ops.dispatch_emit.ask_compose import _RESTORE_EVICTED_RELAY_SCHEMA as schema

    assert schema["properties"]["paths"] == {"type": "object"}
    assert schema["properties"]["refused"]["type"] == ["string", "null"]
    assert schema["properties"]["error"]["type"] == ["string", "null"]


def test_resume_restores_before_the_first_worktree_leg():
    script = _compose(restore_evicted_run=True)
    assert script.index("await engineOp('dispatch.restore_evicted'") < re.search(r"label:\s*'size'", script).start()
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


def test_an_outside_own_evicted_set_whose_blobs_all_equal_settles_already_restored_not_the_refusal(tmp_path):
    from coordinator_core.ops.dispatch_emit.halt_tree_evict import restore_own_delta
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
    from coordinator_core.ops.dispatch_emit.tests.test_halt_tree_evict import RUN

    repo, state_rec, index = _op_world(tmp_path, declare=(), own_deltas=False)
    withheld = b"a = 1\nfrom x import undefined_name\n"
    for rel in ("t.py", "u.py"):
        assert index[rel]["blob"] == blob_sha(withheld)
        (repo / rel).write_bytes(withheld)

    assert restore_own_delta(repo, state_rec, RUN) == {
        "t.py": {"status": "already-restored"}, "u.py": {"status": "already-restored"}}
    out = _handler({"run_id": RUN}, repo)

    assert "refused" not in out
    assert {p: v["status"] for p, v in out["paths"].items()} == {"t.py": "already-restored", "u.py": "already-restored"}


def test_an_outside_own_evicted_path_not_holding_its_evicted_blob_still_refuses(tmp_path):
    from coordinator_core.ops.dispatch_emit.tests.test_halt_tree_evict import RUN

    repo, _state_rec, _index = _op_world(tmp_path, declare=(), own_deltas=False)

    out = _handler({"run_id": RUN}, repo)

    assert out["refused"].startswith("restore-evicted-nothing-restored")


@pytest.mark.parametrize("kept", [False, True])
def test_a_recorded_superseded_release_stops_the_old_run_refusing_the_restore(tmp_path, kept) -> None:
    import json

    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import write_object
    from coordinator_core.ops.dispatch_emit import (
        halted_run, halted_withheld_index, kept_work, own_edit_journal, release_halted_path,
    )
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.tests.test_halt_tree_evict import RUN

    old = "ask-20261112T000000-bbbbbb"
    repo, state_rec, index = _op_world(tmp_path, declare=("t.py",), own_deltas=False)
    (state_rec / "evicted.json").write_text(json.dumps({"t.py": index["t.py"]}), encoding="utf-8")
    old_rec = record_dir(repo, old)
    old_rec.mkdir(parents=True)
    halted_run._write(old_rec, {
        "status": "halted", "sizing_rel": "state/sizings/x.yaml",
        "run_artifacts": {"withheld": {"t.py": "peer-held"}},
    })
    halted_withheld_index.record_declared(repo, old, ["t.py"])
    if kept:
        kept_work.write(old_rec, {"C1": {"paths": {"t.py": "0" * 40}}}, None)
    assert halted_run.mark_superseded_by_refire(old_rec, prior_engine=None, engine=None, at="2026-11-13T00:00:00Z")
    # The run staged over dirt, so its image is its worktree hunks over that baseline, minus what a peer claims.
    common = resolve_git_common_dir(repo)
    manifest = json.loads((state_rec / "manifest.json").read_text(encoding="utf-8"))
    manifest["write_baseline"] = {"t.py": write_object(common, b"blob", b"a = 1\nz = 0\n")}
    (state_rec / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (repo / "t.py").write_bytes(b"a = 7\nz = 0\n")
    (state_rec / "write_prints.json").write_text(
        json.dumps({"t.py": write_object(common, b"blob", b"a = 7\nz = 0\n")}), encoding="utf-8")
    own_edit_journal.append(old_rec, "t.py", "edit", "gone = 1\n", "")

    before = _handler({"run_id": RUN}, repo)
    assert "refire-own-delta-refused" in before["refused"] and old in before["refused"]

    released = release_halted_path._handler({"run_id": old, "path": "t.py", "reason": "superseded"}, repo / ".git")
    assert released["reason"] == "recorded-superseded"
    after = _handler({"run_id": RUN}, repo)

    assert "refused" not in after
