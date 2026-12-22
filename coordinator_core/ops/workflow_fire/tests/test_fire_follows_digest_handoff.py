"""A fire whose script digest hands off a run (`chain`: a build child or a research sizing) follows it on its own on-exit path:
the status read stamps the hand-off due, the finalizer runs `dispatch.emit` in-process and fires the chained run once."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
from coordinator_core.ops.workflow_fire import completion, fire, headless
from coordinator_core.ops.workflow_fire.tests.test_fire import (  # noqa: F401
    _CLEAN_ENVELOPE, _chained_child, _exited_record, _stage_run, repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete]

CHILD = "warp-2026-12-13-research-20261213T040000-aaaaaa"
OWNER = "11111111-1111-4111-8111-111111111111"
BUILD_HANDOFF = {
    "from_sizing": "state/sizings/2026-12/x.yaml", "session_id": "sess-1", "target_root": "TARGET",
    "chain_parent": "run-top",
}
WITNESS = {"chain": BUILD_HANDOFF, "sizing": "state/sizings/2026-12/x.yaml", "run_id": "run-top"}


def _envelope(result) -> str:
    return json.dumps({"type": "result", "subtype": "success", "is_error": False,
                       "result": result if isinstance(result, str) else json.dumps(result)}) + "\n"


def _record(repo, run_id, digest):
    stage_dir = Path(repo) / "state" / "warp" / run_id
    stage_dir.mkdir(parents=True, exist_ok=True)
    (stage_dir / "run-stage.json").write_text(json.dumps({"stage": "sizing"}), encoding="utf-8")
    ledger.bind_verified_route(repo, run_id, {"version": 1, "session_id": OWNER, "provider": "claude"})
    return _exited_record(repo, log_text=_envelope(digest), run_id=run_id, repo_root=str(repo))


def _persist(repo, record):
    path = fire._record_path(fire._registry_dir(str(repo)), record["fire_id"])
    fire._write_record(path, record)
    return path


class _Emit:
    def __init__(self, repo, reply=None):
        self.repo, self.reply, self.calls = repo, reply, []

    def __call__(self, params, repo_root=None, **_kw):
        from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
        from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX

        self.calls.append((dict(params), repo_root))
        if self.reply is not None:
            return self.reply
        _chained_child(self.repo, params["chain_parent"], child=CHILD)
        return {"path": f"{RUN_DIR_ROOT}/{CHILD}{RUN_SCRIPT_SUFFIX}", "run_id": CHILD, "fire_args": {}}


def _wire(repo, monkeypatch, emit=None):
    emit = emit or _Emit(repo)
    fired = []

    def _launcher(script_path, **kwargs):
        fired.append((script_path, kwargs))
        return {"fire_id": "c" * 32}

    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.op._dispatch_emit", emit)
    monkeypatch.setattr(headless, "start", _launcher)
    monkeypatch.setattr("coordinator_core.warm.live_runs.run_owner_holds", lambda root, name: False)
    return emit, fired


def test_a_status_read_stamps_the_digest_handoff_due_and_emits_and_fires_nothing(repo, monkeypatch):
    emit, fired = _wire(repo, monkeypatch)
    refreshed = fire._refresh_record_state(_record(repo, "run-top", WITNESS))
    assert refreshed["outcome"] == "chained"
    assert refreshed["chained"]["due"] is True and refreshed["chained"]["started"] is False
    assert refreshed["chained"]["digest_handoff"] == BUILD_HANDOFF
    assert emit.calls == [] and fired == []


def test_the_finalizer_emits_in_process_fires_the_chained_run_once_and_fire_status_names_its_fire_id(repo, monkeypatch):
    emit, fired = _wire(repo, monkeypatch)
    record = fire._refresh_record_state(_record(repo, "run-top", WITNESS))
    path = _persist(repo, record)

    done = completion.start_if_due(path, record)
    completion.start_if_due(path, done)

    assert len(emit.calls) == 1 and len(fired) == 1
    params, _root = emit.calls[0]
    assert params["from_sizing"] == BUILD_HANDOFF["from_sizing"] and params["session_id"] == "sess-1"
    assert params["chain_parent"] == "run-top" and params["target_root"] == "TARGET"
    assert fired[0][1]["run_id"] == CHILD and fired[0][1]["cwd"] == str(repo)
    status = fire.fire_status(record["fire_id"], cwd=str(repo))
    assert status["chained"]["fire_id"] == "c" * 32 and status["chained"]["child_run_id"] == CHILD
    assert status["chained"]["started"] is True and "start_error" not in status["chained"]


def test_a_build_child_block_follows_with_its_reply_keys_and_launcher_flag_dropped(repo, monkeypatch):
    emit, fired = _wire(repo, monkeypatch)
    build = {"ask": True, "sizing_path": "state/sizings/2026-12/b.yaml", "session_id": "s", "launcher_child": True,
             "emit_error": "x", "target_root": "T"}
    record = fire._refresh_record_state(_record(repo, "run-top", {"chain": build, "run_id": "run-top"}))
    completion.start_if_due(_persist(repo, record), record)
    params, _root = emit.calls[0]
    assert params == {"ask": True, "sizing_path": "state/sizings/2026-12/b.yaml", "session_id": "s",
                      "target_root": "T", "chain_parent": "run-top"}
    assert len(fired) == 1


def test_a_digest_without_a_handoff_finalises_as_before(repo, monkeypatch):
    emit, fired = _wire(repo, monkeypatch)
    digests = ({"sizing": "s", "run_id": "run-top"}, {"chain": {"note": "no sizing"}}, "plain text", _CLEAN_ENVELOPE)
    for n, digest in enumerate(digests):
        record = fire._refresh_record_state(_record(repo, f"run-top-{n}", digest))
        assert record["outcome"] == "not_landed" and "chained" not in record
        assert completion.start_if_due(Path(repo) / "none.json", record) is record
    assert emit.calls == [] and fired == []


def test_an_emit_refusal_is_stamped_once_and_the_outcome_keeps_the_handoff(repo, monkeypatch):
    emit, fired = _wire(repo, monkeypatch, _Emit(repo, reply={"error": "sizing is stale"}))
    record = fire._refresh_record_state(_record(repo, "run-top", WITNESS))
    path = _persist(repo, record)
    done = completion.start_if_due(path, record)
    chained = done["chained"]
    assert chained["started"] is False and chained["start_error"] == "EmitRefused" and "sizing is stale" in chained["emit_error"]
    assert chained["digest_handoff"] == BUILD_HANDOFF and "fire_id" not in chained
    completion.start_if_due(path, done)
    assert len(emit.calls) == 1 and fired == []


def test_a_fire_failure_after_the_emit_is_stamped_with_the_script_kept_for_a_hand_start(repo, monkeypatch):
    emit, _fired = _wire(repo, monkeypatch)

    def _boom(*_a, **_k):
        raise fire.ChildSpawnFailedError("no claude")

    monkeypatch.setattr(headless, "start", _boom)
    record = fire._refresh_record_state(_record(repo, "run-top", WITNESS))
    chained = completion.start_if_due(_persist(repo, record), record)["chained"]
    assert chained["started"] is False and chained["start_error"] == "ChildSpawnFailedError"
    assert chained["child_run_id"] == CHILD and chained["start_handoff"]["run_id"] == CHILD


def _lineage(repo, *runs):
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    for run, parent in zip(runs, runs[1:]):
        rd = Path(repo) / RECORD_DIR_ROOT / run
        rd.mkdir(parents=True, exist_ok=True)
        (rd / "run.json").write_text(json.dumps({"chain_parent": parent}), encoding="utf-8")


def test_the_second_hop_is_followed_and_a_third_is_a_named_failure_never_a_loop(repo, monkeypatch):
    emit, fired = _wire(repo, monkeypatch)
    _lineage(repo, "run-hop2", "run-hop1", "run-root")
    second = fire._refresh_record_state(_record(repo, "run-hop1", WITNESS))
    assert second["outcome"] == "chained" and second["chained"]["due"] is True

    third = fire._refresh_record_state(_record(repo, "run-hop2", WITNESS))
    assert third["outcome"] == "not_landed" and "MAX_CHAIN_HOPS" in third["outcome_basis"]
    assert third["chained"]["start_error"] == "ChainHopsExceeded" and third["chained"]["due"] is False
    assert third["chained"]["digest_handoff"] == BUILD_HANDOFF
    assert completion.start_if_due(Path(repo) / "none.json", third) is third
    assert emit.calls == [] and fired == []


def test_the_hop_cap_is_the_launcher_scripts_own():
    from coordinator_core.ops.dispatch_emit import fan_launcher

    source = Path(fan_launcher.__file__).read_text(encoding="utf-8")
    assert int(re.search(r"const MAX_CHAIN_HOPS = (\d+);", source).group(1)) == fire.MAX_CHAIN_HOPS
