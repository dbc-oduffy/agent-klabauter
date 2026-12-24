"""A halted run resumed through dispatch.resume_paused journals its resumed workers' Edits into own-edits.jsonl."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import (
    ask_compose,
    halt_pauses,
    halt_resume_build,
    halted_run,
    own_edit_journal,
    run_token,
    run_write_prints,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.write_guards import _repo_root, record_run_own_edit

pytestmark = pytest.mark.complete

REL = "state/sizings/2026-12-11-own-hunk-stage-measured-blob-unify.yaml"
RUN = "warp-2026-12-11-own-hunk-stage-measured-blob-unify-18c8b2-20261211T061951-e3e322"
PEER = "warp-2026-12-11-review-overlay-own-only-blob-9a622f-20261211T064401-075add"
BASE = "a" * 40
SESSION = "S-driver"
C7_FILES = (
    "coordinator_core/ops/dispatch_emit/measured_rev.py",
    "coordinator_core/ops/dispatch_emit/hunk_provenance.py",
    "coordinator_core/ops/dispatch_emit/unclaimed_dirt_stage.py",
)
ORIGINAL = b"def hook():\n    return None\n"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: "return { ready: [] };\n")
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    doc = {
        "schema": "sizing-object", "intent": "unify", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "unify"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-unify-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-12-11", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda script, args, run_id: {"native": False})
    monkeypatch.setattr(_repo_root, "resolve_repo_root", lambda cwd=None: str(tmp_path))
    for rel in C7_FILES:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(ORIGINAL)
    return tmp_path


def _manifest(root: Path, run_id: str, *writes: str) -> None:
    d = record_dir(root, run_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({"rows": [{"writes": list(writes)}]}), encoding="utf-8")


def _halt(repo: Path) -> None:
    halted_run.write_halt_marker(record_dir(repo, RUN), halted="criterion_not_met", sizing_rel=REL, run_base_sha=BASE)


def _resume(repo: Path) -> dict:
    reply = halt_pauses._resume_paused_handler({"run_id": RUN, "session_id": SESSION}, repo)
    assert reply["exit_code"] == 0, reply
    return reply


def _edit(repo: Path, rel: str, agent: str, session: str = SESSION) -> None:
    payload = {
        "tool_name": "Edit",
        "tool_input": {"file_path": str(repo / rel), "old_string": "return None", "new_string": "return hooked()"},
        "session_id": session,
        "agent_id": agent,
        "cwd": str(repo),
    }
    assert record_run_own_edit.check(payload) is None


def _misses(repo: Path, run_id: str) -> list:
    path = record_dir(repo, run_id) / record_run_own_edit.MISS_FILE
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_halted_run_resumed_journals_a_resumed_workers_edit(repo: Path) -> None:
    _halt(repo)
    reply = _resume(repo)
    run_write_prints.bind_leg(repo, RUN, "worker-c7")

    _edit(repo, C7_FILES[0], "worker-c7")

    entries = own_edit_journal.entries(record_dir(repo, RUN))[C7_FILES[0]]
    assert [(e["run_id"], e["agent_id"]) for e in entries] == [(RUN, "worker-c7")]
    assert "worker-c7" in run_write_prints._bound_agents(repo, RUN)
    assert reply["fire_args"]["runToken"]
    assert run_token.live_record(repo, RUN) is not None
    assert json.loads((record_dir(repo, RUN) / run_write_prints.RESUMED_FILE).read_text(encoding="utf-8"))["sessions"] == [SESSION]


def test_18c8b2_c7_hookup_edits_after_halt_and_resume_journal_despite_a_peer_run_over_the_same_files(repo: Path) -> None:
    _manifest(repo, RUN, *C7_FILES)
    _manifest(repo, PEER, *C7_FILES)
    run_token.mint(repo, PEER, "state/warp/peer/script.workflow.mjs", session_id=SESSION)
    _halt(repo)
    _resume(repo)
    for run in (RUN, PEER):
        run_write_prints.bind_leg(repo, run, "worker-c7")

    for rel in C7_FILES:
        _edit(repo, rel, "worker-c7")

    journal = own_edit_journal.entries(record_dir(repo, RUN))
    assert sorted(journal) == sorted(C7_FILES)
    assert not own_edit_journal.journal_path(record_dir(repo, PEER)).exists()
    assert own_edit_journal.replay(ORIGINAL, journal[C7_FILES[1]]) == b"def hook():\n    return hooked()\n"
    assert _misses(repo, RUN) == []


def test_peer_run_over_the_same_files_without_a_resume_stays_unjournaled_and_is_logged(repo: Path) -> None:
    _manifest(repo, RUN, *C7_FILES)
    _manifest(repo, PEER, *C7_FILES)
    run_token.mint(repo, RUN, "state/warp/a/script.workflow.mjs", session_id=SESSION)
    run_token.mint(repo, PEER, "state/warp/peer/script.workflow.mjs", session_id=SESSION)

    _edit(repo, C7_FILES[0], "worker-c7")

    assert not own_edit_journal.journal_path(record_dir(repo, RUN)).exists()
    assert [m["path"] for m in _misses(repo, RUN)] == [C7_FILES[0]]
    assert [m["path"] for m in _misses(repo, PEER)] == [C7_FILES[0]]


def test_edit_by_a_bound_worker_of_a_halted_unresumed_run_is_not_journaled_but_logged(repo: Path) -> None:
    _halt(repo)
    run_write_prints._bind(repo, RUN, "worker-late")

    _edit(repo, C7_FILES[0], "worker-late")

    assert not own_edit_journal.journal_path(record_dir(repo, RUN)).exists()
    miss = _misses(repo, RUN)
    assert [(m["miss"], m["run_id"], m["path"], m["agent_id"]) for m in miss] == [
        ("own-edit-miss", RUN, C7_FILES[0], "worker-late")
    ]
    assert "not live" in miss[0]["reason"]


def test_resumed_marker_does_not_claim_a_write_no_footprint_holds(repo: Path) -> None:
    _manifest(repo, PEER, C7_FILES[1])
    run_token.mint(repo, PEER, "state/warp/peer/script.workflow.mjs", session_id=SESSION)
    _halt(repo)
    _resume(repo)

    _edit(repo, C7_FILES[0], "worker-other")

    assert not own_edit_journal.journal_path(record_dir(repo, RUN)).exists()
    assert not own_edit_journal.journal_path(record_dir(repo, PEER)).exists()


def test_two_resumed_runs_over_the_same_file_stay_unattributed(repo: Path) -> None:
    _manifest(repo, RUN, *C7_FILES)
    _manifest(repo, PEER, *C7_FILES)
    run_token.mint(repo, PEER, "state/warp/peer/script.workflow.mjs", session_id=SESSION)
    _halt(repo)
    _resume(repo)
    run_write_prints.register_resumed(repo, PEER, SESSION)

    assert run_write_prints.resolve_run(repo, SESSION, "worker-x", C7_FILES[0]) is None
