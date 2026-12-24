"""run_write_prints.resolve_run: a subagent write resolves to its own live run when several hold the session."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import kept_work, run_token, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

A, B = "runA", "runB"


def _live(monkeypatch, *run_ids, session: str = "S1") -> None:
    records = [{"run_id": r, "session_id": session} for r in run_ids]
    monkeypatch.setattr(run_token, "live_records", lambda root: iter(records))


def _member(root, agent: str, *run_ids: str) -> None:
    """Evidence that `agent` belongs to one of `run_ids`; with several, the path tiers choose."""
    for run_id in run_ids:
        run_write_prints.bind_leg(root, run_id, agent)


def _manifest(root, run_id, *writes) -> None:
    d = record_dir(root, run_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({"rows": [{"writes": list(writes)}]}), encoding="utf-8")


def _agents(root, run_id):
    return json.loads((record_dir(root, run_id) / "agent_runs.json").read_text(encoding="utf-8"))


def _two_runs(tmp_path, monkeypatch) -> None:
    _live(monkeypatch, A, B)
    _manifest(tmp_path, A, "a.txt")
    _manifest(tmp_path, B, "b.txt")
    for name in ("a.txt", "b.txt", "free.txt"):
        (tmp_path / name).write_bytes(name.encode() + b"\n")


def test_each_edit_prints_under_its_own_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _two_runs(tmp_path, monkeypatch)
    _member(tmp_path, "agentA", A, B)
    _member(tmp_path, "agentB", A, B)

    assert run_write_prints.record_write(tmp_path, "S1", "agentA", "a.txt") == A
    assert run_write_prints.record_write(tmp_path, "S1", "agentB", "b.txt") == B

    assert run_write_prints.read(tmp_path, A) == {"a.txt": kept_work.blob_sha(b"a.txt\n")}
    assert run_write_prints.read(tmp_path, B) == {"b.txt": kept_work.blob_sha(b"b.txt\n")}


def test_binding_carries_an_undeclared_path_to_the_same_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _two_runs(tmp_path, monkeypatch)
    _member(tmp_path, "agentA", A)
    run_write_prints.record_write(tmp_path, "S1", "agentA", "a.txt")

    assert run_write_prints.record_write(tmp_path, "S1", "agentA", "free.txt") == A

    assert set(run_write_prints.read(tmp_path, A)) == {"a.txt", "free.txt"}
    assert run_write_prints.read(tmp_path, B) is None
    assert "agentA" in _agents(tmp_path, A)
    assert not (record_dir(tmp_path, B) / "agent_runs.json").exists()


def test_undeclared_path_without_binding_is_ambiguous(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _two_runs(tmp_path, monkeypatch)

    assert run_write_prints.record_write(tmp_path, "S1", "agentC", "free.txt") is None

    assert run_write_prints.read(tmp_path, A) is None
    assert run_write_prints.read(tmp_path, B) is None
    assert not (record_dir(tmp_path, A) / "agent_runs.json").exists()


def test_path_in_both_footprints_without_binding_records_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, A, B)
    _manifest(tmp_path, A, "a.txt")
    _manifest(tmp_path, B, "a.txt")
    (tmp_path / "a.txt").write_bytes(b"x\n")

    assert run_write_prints.record_write(tmp_path, "S1", "agentA", "a.txt") is None
    assert run_write_prints.read(tmp_path, A) is None
    assert run_write_prints.read(tmp_path, B) is None


def test_binding_beats_a_shared_footprint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, A, B)
    _manifest(tmp_path, A, "a.txt")
    _manifest(tmp_path, B, "a.txt", "b.txt")
    (tmp_path / "a.txt").write_bytes(b"x\n")
    (tmp_path / "b.txt").write_bytes(b"y\n")
    _member(tmp_path, "agentB", B)
    run_write_prints.record_write(tmp_path, "S1", "agentB", "b.txt")

    assert run_write_prints.record_write(tmp_path, "S1", "agentB", "a.txt") == B
    assert "a.txt" in run_write_prints.read(tmp_path, B)
    assert run_write_prints.read(tmp_path, A) is None


def test_a_single_live_run_is_bound_and_still_prints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, A)
    (tmp_path / "x.txt").write_bytes(b"x\n")
    _member(tmp_path, "agentA", A)

    assert run_write_prints.record_write(tmp_path, "S1", "agentA", "x.txt") == A
    assert _agents(tmp_path, A) == {"agentA": True}


def test_another_sessions_run_is_never_chosen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, A, session="S2")
    (tmp_path / "x.txt").write_bytes(b"x\n")

    assert run_write_prints.resolve_run(tmp_path, "S1", "agentA", "x.txt") is None


def _stage(root, run_id, **fields) -> None:
    d = record_dir(root, run_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "run-stage.json").write_text(json.dumps({"session_id": "S1", **fields}), encoding="utf-8")


@pytest.mark.parametrize("field", ["driver_session_ids", "adopted_from"])
def test_refire_driver_session_resolves_a_run_minted_under_the_prior_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    _live(monkeypatch, A, session="S1")
    _stage(tmp_path, A, **{field: ["S2"]})
    (tmp_path / "x.txt").write_bytes(b"x\n")
    _member(tmp_path, "agentR", A)

    assert run_write_prints.record_write(tmp_path, "S2", "agentR", "x.txt") == A
    assert set(run_write_prints.read(tmp_path, A)) == {"x.txt"}


def test_refire_stale_binding_to_a_prior_agent_does_not_block_the_new_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live(monkeypatch, A, session="S1")
    _stage(tmp_path, A, driver_session_ids=["S2"])
    run_write_prints._bind(tmp_path, A, "agentPrior")
    (tmp_path / "x.txt").write_bytes(b"x\n")
    _member(tmp_path, "agentR", A)

    assert run_write_prints.record_write(tmp_path, "S2", "agentR", "x.txt") == A
    assert set(_agents(tmp_path, A)) == {"agentPrior", "agentR"}


def test_session_named_by_no_run_stage_still_resolves_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, A, session="S1")
    _stage(tmp_path, A, driver_session_ids=["S2"])
    (tmp_path / "x.txt").write_bytes(b"x\n")

    assert run_write_prints.record_write(tmp_path, "S3", "agentR", "x.txt") is None
    assert run_write_prints.read(tmp_path, A) is None


def test_unreadable_binding_or_manifest_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, A, B)
    for run in (A, B):
        d = record_dir(tmp_path, run)
        d.mkdir(parents=True, exist_ok=True)
        (d / "manifest.json").write_text("{nope", encoding="utf-8")
        (d / "agent_runs.json").write_text("[1", encoding="utf-8")

    assert run_write_prints.resolve_run(tmp_path, "S1", "agentA", "a.txt") is None


def test_resolution_and_print_spawn_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _two_runs(tmp_path, monkeypatch)
    spawned = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a) or (_ for _ in ()).throw(OSError()))

    run_write_prints.record_write(tmp_path, "S1", "agentA", "a.txt")
    run_write_prints.record_write(tmp_path, "S1", "agentA", "free.txt")

    assert spawned == []


def test_an_unbound_fix_leg_editing_what_the_executor_wrote_resolves_to_that_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_runs(tmp_path, monkeypatch)
    _member(tmp_path, "executor", A)
    _member(tmp_path, "fixleg", A, B)
    assert run_write_prints.record_write(tmp_path, "S1", "executor", "a.txt") == A

    assert run_write_prints.resolve_run(tmp_path, "S1", "fixleg", "a.txt") == A
    assert "fixleg" in _agents(tmp_path, A)


def test_a_path_two_runs_hold_is_not_credited_to_an_unbound_fix_leg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_runs(tmp_path, monkeypatch)
    run_write_prints.record(tmp_path, A, ["free.txt"])
    run_write_prints.record(tmp_path, B, ["free.txt"])

    assert run_write_prints.resolve_run(tmp_path, "S1", "fixleg", "free.txt") is None


def test_a_leg_of_a_session_that_neither_minted_nor_drives_the_run_is_credited_with_the_run_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_runs(tmp_path, monkeypatch)

    assert run_write_prints.resolve_run(tmp_path, "S2", "fixleg", "a.txt") is None
    assert run_write_prints.record_write(tmp_path, "S2", "fixleg", "a.txt", None, run_link=A) == A

    assert run_write_prints.read(tmp_path, A) == {"a.txt": kept_work.blob_sha(b"a.txt\n")}
    assert "fixleg" in _agents(tmp_path, A)
    assert run_write_prints.read(tmp_path, B) is None


def test_a_run_link_to_a_run_whose_token_is_not_live_credits_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_runs(tmp_path, monkeypatch)

    assert run_write_prints.resolve_run(tmp_path, "S2", "fixleg", "a.txt", run_link="runGone") is None
    assert run_write_prints.resolve_run(tmp_path, "S2", "fixleg", "a.txt", run_link="../escape") is None
    assert run_write_prints.read(tmp_path, A) is None


def test_the_run_link_in_a_hook_payload_journals_the_write_to_that_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.write_guards import _repo_root, record_run_own_edit

    _two_runs(tmp_path, monkeypatch)
    monkeypatch.setattr(_repo_root, "resolve_repo_root", lambda cwd=None: str(tmp_path))
    edit = {"file_path": str(tmp_path / "a.txt"), "old_string": "a.txt", "new_string": "FIXED"}
    payload = {"tool_name": "Edit", "tool_input": edit, "session_id": "S2", "agent_id": "fixleg", "cwd": str(tmp_path)}

    record_run_own_edit.check(payload)
    assert own_edit_journal.entries(record_dir(tmp_path, A)) == {}

    record_run_own_edit.check({**payload, "run_id": A})
    entries = own_edit_journal.entries(record_dir(tmp_path, A))["a.txt"]
    assert [(e["run_id"], e["agent_id"], e["new"]) for e in entries] == [(A, "fixleg", "FIXED")]


def test_concurrent_binds_keep_every_agent(tmp_path: Path) -> None:
    import threading

    record_dir(tmp_path, A).mkdir(parents=True, exist_ok=True)
    agents = [f"agent{i}" for i in range(12)]
    threads = [threading.Thread(target=run_write_prints._bind, args=(tmp_path, A, a)) for a in agents]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(_agents(tmp_path, A)) == sorted(agents)


@pytest.mark.parametrize("error, taken", [(PermissionError, True), (FileNotFoundError, False)])
def test_take_lock_waits_out_a_delete_pending_lock_only(tmp_path: Path, monkeypatch, error, taken) -> None:
    real, raised = os.open, []

    def once(path, *args, **kwargs):
        if not raised:
            raised.append(path)
            raise error()
        return real(path, *args, **kwargs)

    monkeypatch.setattr(run_write_prints.os, "open", once)
    assert run_write_prints._take_lock(tmp_path / "x.lock") is taken


def _rows(root, run_id, row_id, path, *, returned: bool) -> None:
    d = record_dir(root, run_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({"rows": [{"id": row_id, "writes": [path]}]}), encoding="utf-8")
    (d / "returns.json").write_text(json.dumps({row_id: {"text": "DONE"}} if returned else {}), encoding="utf-8")


def test_a_footprint_tie_resolves_to_the_one_run_whose_row_is_still_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live(monkeypatch, A, B)
    _rows(tmp_path, A, "C1", "live.py", returned=False)
    _rows(tmp_path, B, "C7", "live.py", returned=True)
    (tmp_path / "live.py").write_bytes(b"x\n")
    _member(tmp_path, "agentA", A, B)

    assert run_write_prints.resolve_run(tmp_path, "S1", "agentA", "live.py") == A
    assert "agentA" in _agents(tmp_path, A)


def test_a_footprint_tie_between_two_in_flight_rows_stays_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live(monkeypatch, A, B)
    _rows(tmp_path, A, "C1", "live.py", returned=False)
    _rows(tmp_path, B, "C7", "live.py", returned=False)

    assert run_write_prints.resolve_run(tmp_path, "S1", "agentA", "live.py") is None
    assert not (record_dir(tmp_path, A) / "agent_runs.json").exists()


def test_bind_leg_resolves_a_first_write_that_is_a_tie(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, A, B)
    _rows(tmp_path, A, "C1", "live.py", returned=False)
    _rows(tmp_path, B, "C7", "live.py", returned=False)

    assert run_write_prints.bind_leg(tmp_path, B, "agentB") is True

    assert run_write_prints.resolve_run(tmp_path, "S1", "agentB", "live.py") == B
    assert run_write_prints.bind_leg(tmp_path, "../escape", "agentB") is False
    assert run_write_prints.bind_leg(tmp_path, B, "") is False


def test_a_stale_run_that_printed_the_path_does_not_outrank_the_run_with_a_leg_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live(monkeypatch, A, B)
    _rows(tmp_path, A, "C7", "live.py", returned=False)
    _manifest(tmp_path, B, "other.py")
    (tmp_path / "live.py").write_bytes(b"x\n")
    run_write_prints.record(tmp_path, B, ["live.py"])  # B printed live.py earlier and is idle
    _member(tmp_path, "agentFresh", A, B)

    assert run_write_prints.resolve_run(tmp_path, "S1", "agentFresh", "live.py") == A


@pytest.mark.parametrize("kin", [True, False])
def test_the_newest_attempt_of_one_lineage_wins_over_its_predecessor_still_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kin: bool
) -> None:
    from coordinator_core.ops.dispatch_emit import run_hunk_claims

    old, new = "warp-x-20261217T052903-a4eff4", "warp-x-20261217T181846-aacb72"
    _live(monkeypatch, old, new, B)
    for run in (old, new):
        _rows(tmp_path, run, "C7", "live.py", returned=False)
    _manifest(tmp_path, B, "other.py")
    (tmp_path / "live.py").write_bytes(b"x\n")
    run_write_prints.record(tmp_path, B, ["live.py"])
    monkeypatch.setattr(run_hunk_claims, "own_lineage", lambda root, run, holders: {old} if kin else set())
    _member(tmp_path, "agentFresh", old, new, B)

    assert run_write_prints.resolve_run(tmp_path, "S1", "agentFresh", "live.py") == (new if kin else B)


def _workflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str, *agents: tuple) -> None:
    """One harness transcript folder: `(agent_id, prompt)` pairs, oldest first."""
    home = tmp_path / "workflows"
    monkeypatch.setattr(run_write_prints, "_session_workflows_dir", lambda root, sid: home)
    (home / folder).mkdir(parents=True, exist_ok=True)
    for agent, prompt in agents:
        line = json.dumps({"type": "user", "message": {"role": "user", "content": prompt}})
        (home / folder / f"agent-{agent}.jsonl").write_text(line + "\n", encoding="utf-8")


def test_an_agent_resolves_to_the_run_its_workflow_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, A, B)
    _manifest(tmp_path, A, "a.txt")
    _manifest(tmp_path, B, "a.txt")
    (tmp_path / "a.txt").write_bytes(b"x\n")
    _workflow(tmp_path, monkeypatch, "wf_1", ("a1", f"stage run {A}"), ("a2", "edit the file"))
    _workflow(tmp_path, monkeypatch, "wf_2", ("b1", f"stage run {B}"), ("b2", "edit the file"))

    assert run_write_prints.record_write(tmp_path, "S1", "b2", "a.txt") == B
    assert run_write_prints.read(tmp_path, A) is None
    assert "b2" in _agents(tmp_path, B)


def test_the_workflow_outranks_another_runs_footprint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _two_runs(tmp_path, monkeypatch)
    _workflow(tmp_path, monkeypatch, "wf_2", ("b1", f"stage run {B}"), ("b2", "edit the file"))

    assert run_write_prints.resolve_run(tmp_path, "S1", "b2", "a.txt") == B


def test_a_prompt_naming_two_live_runs_settles_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _two_runs(tmp_path, monkeypatch)
    _workflow(tmp_path, monkeypatch, "wf_1", ("a1", f"run {A}, beside {B}"))

    assert run_write_prints.resolve_run(tmp_path, "S1", "a1", "free.txt") is None


def test_a_workflow_of_an_ended_run_is_not_given_to_a_live_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _two_runs(tmp_path, monkeypatch)
    ended = "ask-20261217T173757-d1b94a"
    _stage(tmp_path, ended)
    (record_dir(tmp_path, ended) / "halted.json").write_text(json.dumps({"status": "landed"}), encoding="utf-8")
    _workflow(tmp_path, monkeypatch, "wf_3", ("c1", f"stage run {ended}"), ("c2", "edit the file"))

    assert run_write_prints.attribute(tmp_path, "S1", "c2", "free.txt") == (None, [(ended, "terminal")])


def test_an_owned_run_that_is_not_live_is_accepted_on_the_workflows_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_runs(tmp_path, monkeypatch)
    idle = "ask-20261217T173757-d1b94a"
    _stage(tmp_path, idle)
    _workflow(tmp_path, monkeypatch, "wf_3", ("c1", f"stage run {idle}"), ("c2", "edit the file"))

    assert run_write_prints.resolve_run(tmp_path, "S1", "c2", "free.txt") == idle


@pytest.mark.parametrize("folder_prompt", ["edit things", f"runs {A} and {B}"])
def test_the_agents_own_prompt_decides_when_the_folder_names_no_single_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder_prompt: str
) -> None:
    _two_runs(tmp_path, monkeypatch)
    _workflow(tmp_path, monkeypatch, "wf_1", ("c1", folder_prompt), ("c2", f"execute a row of {B}"))

    assert run_write_prints.resolve_run(tmp_path, "S1", "c2", "free.txt") == B


def test_an_agent_of_a_shared_launcher_belongs_to_the_sibling_its_own_prompt_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One launcher workflow hosts every run of a multi-ask submission, so all their agents share one folder."""
    _two_runs(tmp_path, monkeypatch)
    parent = json.dumps({"runs": [{"run_id": A}, {"run_id": B}]})
    for run in (A, B):
        (record_dir(tmp_path, run) / "parent.json").write_text(parent, encoding="utf-8")
    _workflow(
        tmp_path, monkeypatch, "wf_1",
        ("a1", f"stage run {A}"), ("b1", f"stage run {B}"), ("b2", f"execute a row of {B}"), ("x", "edit the file"),
    )

    assert run_write_prints.resolve_run(tmp_path, "S1", "b2", "free.txt") == B
    assert run_write_prints.resolve_run(tmp_path, "S1", "a1", "free.txt") == A
    assert run_write_prints.workflow_owner(tmp_path, "S1", "x", [A, B]) is None  # no sibling named: no guess


def test_a_resumed_sibling_alone_in_its_workflow_still_owns_an_agent_that_names_no_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_runs(tmp_path, monkeypatch)
    (record_dir(tmp_path, B) / "parent.json").write_text(
        json.dumps({"runs": [{"run_id": A}, {"run_id": B}]}), encoding="utf-8"
    )
    _workflow(tmp_path, monkeypatch, "wf_2", ("b1", f"stage run {B}"), ("b2", "edit the file"))

    assert run_write_prints.resolve_run(tmp_path, "S1", "b2", "free.txt") == B


def _own_edit_hook(root: Path, agent: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.write_guards import _repo_root, record_run_own_edit

    monkeypatch.setattr(_repo_root, "resolve_repo_root", lambda cwd=None: str(root))
    payload = {
        "tool_name": "Edit",
        "tool_input": {"file_path": str(root / "free.txt"), "old_string": "free", "new_string": "freed"},
        "session_id": "S1",
        "agent_id": agent,
        "cwd": str(root),
    }
    assert record_run_own_edit.check(payload) is None


def test_an_agent_of_a_workflow_bound_to_a_sibling_is_a_miss_to_both_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.write_guards import record_run_own_edit

    _two_runs(tmp_path, monkeypatch)
    _workflow(tmp_path, monkeypatch, "wf_1", ("a1", f"stage run {A}"), ("a2", "edit the file"))
    assert run_write_prints.bind_leg(tmp_path, B, "a2")

    _own_edit_hook(tmp_path, "a2", monkeypatch)

    for run_id in (A, B):
        assert own_edit_journal.entries(record_dir(tmp_path, run_id)) == {}
        lines = (record_dir(tmp_path, run_id) / record_run_own_edit.MISS_FILE).read_text(encoding="utf-8").splitlines()
        assert [(json.loads(x)["run_id"], json.loads(x)["agent_id"]) for x in lines] == [(run_id, "a2")]


def test_an_agent_of_a_workflow_bound_to_the_same_run_journals_to_it_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    _two_runs(tmp_path, monkeypatch)
    _workflow(tmp_path, monkeypatch, "wf_1", ("a1", f"stage run {A}"), ("a2", "edit the file"))
    assert run_write_prints.bind_leg(tmp_path, A, "a2")

    _own_edit_hook(tmp_path, "a2", monkeypatch)

    assert set(own_edit_journal.entries(record_dir(tmp_path, A))) == {"free.txt"}
    assert own_edit_journal.entries(record_dir(tmp_path, B)) == {}


def test_a_binding_with_no_workflow_still_resolves_among_siblings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _two_runs(tmp_path, monkeypatch)
    assert run_write_prints.bind_leg(tmp_path, B, "a2")

    assert run_write_prints.resolve_run(tmp_path, "S1", "a2", "free.txt") == B


def test_an_unresolved_tie_misses_to_every_candidate_run_and_journals_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.write_guards import record_run_own_edit

    _two_runs(tmp_path, monkeypatch)
    _manifest(tmp_path, A, "free.txt")
    _manifest(tmp_path, B, "free.txt")

    _own_edit_hook(tmp_path, "stranger", monkeypatch)

    for run_id in (A, B):
        assert own_edit_journal.entries(record_dir(tmp_path, run_id)) == {}
        lines = (record_dir(tmp_path, run_id) / record_run_own_edit.MISS_FILE).read_text(encoding="utf-8").splitlines()
        misses = [json.loads(line) for line in lines]
        assert [(m["run_id"], m["path"], m["agent_id"]) for m in misses] == [(run_id, "free.txt", "stranger")]


def _seal(root: Path, run_id: str, how: str) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run, run_hold

    d = record_dir(root, run_id)
    d.mkdir(parents=True, exist_ok=True)
    if how == "held":
        run_hold.write_hold(d, run_hold.HeldRun("S1", "turn", "the PM says so"))
    elif how == "unreadable hold":
        (d / run_hold.HELD_FILE).write_text("{", encoding="utf-8")
    else:
        (d / halted_run.HALTED_FILE).write_text(json.dumps({"run_id": run_id, "status": how}), encoding="utf-8")


def _tree(root: Path, run_id: str) -> dict:
    return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in record_dir(root, run_id).iterdir() if p.is_file()}


@pytest.mark.parametrize("how", ["closed", "landed", "superseded", "held", "unreadable hold"])
@pytest.mark.parametrize("token", ["live", "expired"])
def test_the_sessions_own_edit_leaves_an_ended_or_held_run_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, token: str
) -> None:
    """The run keeps a fresh token and an earlier binding of the session; neither may bring the edit in."""
    _two_runs(tmp_path, monkeypatch)
    _live(monkeypatch, A)
    _own_edit_hook(tmp_path, "em", monkeypatch)
    before = _tree(tmp_path, A)
    assert "own-edits.jsonl" in before and _agents(tmp_path, A) == {"em": True}
    _seal(tmp_path, A, how)
    if token == "expired":
        _live(monkeypatch)
    sealed = _tree(tmp_path, A)

    _own_edit_hook(tmp_path, "em", monkeypatch)

    assert _tree(tmp_path, A) == sealed


def test_the_sessions_own_edit_goes_to_its_open_run_beside_a_closed_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_runs(tmp_path, monkeypatch)
    _seal(tmp_path, A, "closed")

    assert run_write_prints.attribute(tmp_path, "S1", "em", "a.txt") == (B, [])


def test_a_worker_still_writing_for_a_held_run_stays_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _two_runs(tmp_path, monkeypatch)
    _member(tmp_path, "agentA", A)
    _seal(tmp_path, A, "held")

    assert run_write_prints.attribute(tmp_path, "S1", "agentA", "a.txt") == (A, [])
