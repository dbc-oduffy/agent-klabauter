"""resume_paused re-reads the run-stage identity after recompose and refuses, leaving the record dir untouched, on any change."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, halt_pauses, halt_resume_build, halt_resume_record as hrr, halted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
BASE = "a" * 40
FIRE_A, FIRE_B = "a" * 32, "b" * 32
WORKER_A, WORKER_B = "7f8efcbc-1111-4222-8333-444455556666", "7f8efcbc-1111-4222-8333-777788889999"
REFUSAL = "indeterminate: run-stage changed between reads"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-16", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return tmp_path


def _halt(repo: Path) -> Path:
    rd = record_dir(repo, RUN)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=REL, run_base_sha=BASE)
    return rd


def _write_stage(rd: Path, fire: str = FIRE_A, worker: str = WORKER_A, stage: str = "halted") -> None:
    (rd / "run-stage.json").write_text(
        json.dumps({"fire_id": fire, "session_id": worker, "stage": stage}), encoding="utf-8"
    )


def _tree(rd: Path) -> dict:
    return {p.relative_to(rd).as_posix(): p.read_bytes() for p in sorted(rd.rglob("*")) if p.is_file()}


def _stub_compose(monkeypatch: pytest.MonkeyPatch, rd: Path, mutate) -> None:
    def compose(root, run_id):
        (rd / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        mutate()
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)


def _assert_refused(reply: dict, rd: Path, before: dict, repo: Path, *fields: str) -> None:
    assert reply["exit_code"] == 1, reply
    assert REFUSAL in reply["error"]
    for field in fields:
        assert field in reply["error"]
    assert not {"script_path", "fire_args", "native", "native_call"} & set(reply)
    after = _tree(rd)
    stage_name = "run-stage.json"
    assert {k: v for k, v in after.items() if k != stage_name} == {k: v for k, v in before.items() if k != stage_name}
    assert run_token.escrowed(repo, RUN) is None


@pytest.mark.parametrize("named", [False, True])
def test_a_different_fire_id_written_mid_recompose_is_refused(repo, monkeypatch, named) -> None:
    rd = _halt(repo)
    _write_stage(rd)
    before = _tree(rd)
    _stub_compose(monkeypatch, rd, lambda: _write_stage(rd, fire=FIRE_B))
    params = {"run_id": RUN, **({"fire_id": FIRE_A, "worker": WORKER_A} if named else {})}
    reply = halt_pauses.resume_paused(params, repo)
    _assert_refused(reply, rd, before, repo, "fire_id", "run_stage_sha256")


def test_a_different_worker_written_mid_recompose_is_refused(repo, monkeypatch) -> None:
    rd = _halt(repo)
    _write_stage(rd)
    before = _tree(rd)
    _stub_compose(monkeypatch, rd, lambda: _write_stage(rd, worker=WORKER_B))
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    _assert_refused(reply, rd, before, repo, "worker")


def test_only_the_stage_value_going_from_halted_to_running_is_refused(repo, monkeypatch) -> None:
    rd = _halt(repo)
    _write_stage(rd)
    before = _tree(rd)
    _stub_compose(monkeypatch, rd, lambda: _write_stage(rd, stage="running"))
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    _assert_refused(reply, rd, before, repo, "stage")
    assert "fire_id" not in reply["error"] and "worker" not in reply["error"]


@pytest.mark.parametrize("post", ["missing", "malformed", "not-an-object"])
def test_an_unavailable_post_read_is_refused_as_indeterminate(repo, monkeypatch, post) -> None:
    rd = _halt(repo)
    _write_stage(rd)
    before = _tree(rd)

    def mutate() -> None:
        stage = rd / "run-stage.json"
        if post == "missing":
            stage.unlink()
        else:
            stage.write_text("{not json" if post == "malformed" else "[1]", encoding="utf-8")

    _stub_compose(monkeypatch, rd, mutate)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    _assert_refused(reply, rd, before, repo)
    assert "unavailable" in reply["error"] or "run_stage_sha256" in reply["error"]


def test_an_unchanged_stage_resumes_and_the_reply_is_built_from_the_post_recompose_read(repo, monkeypatch) -> None:
    rd = _halt(repo)
    _write_stage(rd)
    _stub_compose(monkeypatch, rd, lambda: None)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda *a: {"native": False})
    reads = []
    real = halt_pauses._stage_identity

    def spy(base, run_id, *rest):
        reads.append(real(base, run_id, *rest))
        return reads[-1]

    monkeypatch.setattr(halt_pauses, "_stage_identity", spy)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    assert len(reads) == 2 and reads[0] == reads[1]
    assert (reply["fire_id"], reply["worker"]) == (reads[1]["fire_id"], reads[1]["worker"]) == (FIRE_A, WORKER_A)
    assert Path(reply["script_path"]) == rd / halt_resume_build.COMPOSED_SCRIPT_FILE
    assert reply["fire_args"]["runToken"] == run_token.escrowed(repo, RUN)


def _rewriting_compose(monkeypatch: pytest.MonkeyPatch, rd: Path, **stage) -> None:
    real = ask_compose.compose_ask_script

    def compose(*args, **kwargs):
        _write_stage(rd, **stage)
        return real(*args, **kwargs)

    monkeypatch.setattr(ask_compose, "compose_ask_script", compose)


def test_a_cold_recompose_with_the_identity_rewritten_mid_build_leaves_the_record_dir_untouched(repo, monkeypatch) -> None:
    rd = _halt(repo)
    _write_stage(rd)
    for name in (halt_resume_build.COMPOSED_SCRIPT_FILE, hrr.RESUME_FILE):
        assert not (rd / name).exists()
    before = _tree(rd)
    _rewriting_compose(monkeypatch, rd, fire=FIRE_B)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    _assert_refused(reply, rd, before, repo, "fire_id")
    assert not (rd / halt_resume_build.COMPOSED_SCRIPT_FILE).exists()
    assert not (rd / "prompts").exists() or not any((rd / "prompts").iterdir())


def test_a_stale_script_recompose_with_the_identity_rewritten_mid_build_keeps_the_prior_bytes(repo, monkeypatch) -> None:
    rd = _halt(repo)
    _write_stage(rd)
    record = halt_resume_build.build(repo, RUN)
    assert record and record["composed_script_rel"]
    stale = json.loads((rd / "resume.json").read_text(encoding="utf-8"))
    stale["fingerprint"]["engine_sha"] = "stale-engine"
    (rd / "resume.json").write_text(json.dumps(stale), encoding="utf-8")
    (rd / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// kept stale script\n", encoding="utf-8")
    before = _tree(rd)
    _rewriting_compose(monkeypatch, rd, worker=WORKER_B)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    _assert_refused(reply, rd, before, repo, "worker")
    assert (rd / halt_resume_build.COMPOSED_SCRIPT_FILE).read_text(encoding="utf-8") == "// kept stale script\n"
    assert (rd / "resume.json").read_bytes() == before["resume.json"]


CALLER, OTHER = "c" * 8 + "-1111-4222-8333-444455556666", "d" * 8 + "-1111-4222-8333-444455556666"


def _resumable(monkeypatch: pytest.MonkeyPatch, rd: Path, mutate) -> None:
    _stub_compose(monkeypatch, rd, mutate)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda *a: {"native": False})


def test_the_calling_sessions_own_driver_write_mid_recompose_resumes(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_driver_session_at

    rd = _halt(repo)
    _write_stage(rd)
    _resumable(monkeypatch, rd, lambda: record_driver_session_at(rd, CALLER))
    reply = halt_pauses.resume_paused({"run_id": RUN, "session_id": CALLER}, repo)
    assert reply["exit_code"] == 0, reply
    assert reply["fire_args"]["runToken"] == run_token.escrowed(repo, RUN)


def test_another_sessions_driver_write_mid_recompose_is_still_refused(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_driver_session_at

    rd = _halt(repo)
    _write_stage(rd)
    before = _tree(rd)
    _resumable(monkeypatch, rd, lambda: record_driver_session_at(rd, OTHER))
    reply = halt_pauses.resume_paused({"run_id": RUN, "session_id": CALLER}, repo)
    _assert_refused(reply, rd, before, repo, "run_stage_sha256")


def test_the_calling_sessions_own_adopt_recomposes_once_and_resumes(repo, monkeypatch) -> None:
    rd = _halt(repo)
    _write_stage(rd)
    composes = []

    def compose(root, run_id):
        composes.append(1)
        (rd / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        if len(composes) == 1:
            _write_stage(rd, worker=CALLER)
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda *a: {"native": False})
    reply = halt_pauses.resume_paused({"run_id": RUN, "session_id": CALLER}, repo)
    assert reply["exit_code"] == 0, reply
    assert len(composes) == 2 and reply["worker"] == CALLER


def test_an_adopt_to_another_session_or_a_second_change_after_it_is_refused(repo, monkeypatch) -> None:
    rd = _halt(repo)
    _write_stage(rd)
    before = _tree(rd)
    _resumable(monkeypatch, rd, lambda: _write_stage(rd, worker=OTHER))
    _assert_refused(halt_pauses.resume_paused({"run_id": RUN, "session_id": CALLER}, repo), rd, before, repo, "worker")

    composes = []

    def compose(root, run_id):
        composes.append(1)
        (rd / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        _write_stage(rd, worker=CALLER) if len(composes) == 1 else _write_stage(rd, fire=FIRE_B, worker=CALLER)
        return "// script\n", ""

    _write_stage(rd)
    before = _tree(rd)
    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    _assert_refused(halt_pauses.resume_paused({"run_id": RUN, "session_id": CALLER}, repo), rd, before, repo, "fire_id")
    assert len(composes) == 2


def _dead_resumer(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    rd = _halt(repo)
    (rd / "run-stage.json").write_text(
        json.dumps({"fire_id": FIRE_A, "session_id": WORKER_A, "stage": "executing"}), encoding="utf-8"
    )
    assert halted_run.mark_resumed(rd)
    assert halted_run.read_strict(rd)["status"] == halted_run.STATUS_RESUMED
    _resumable(monkeypatch, rd, lambda: None)
    return rd


def test_a_resumed_marker_whose_fire_and_owner_are_dead_is_rehalted_and_resumes(repo, monkeypatch) -> None:
    from coordinator_core.warm import live_runs

    rd = _dead_resumer(repo, monkeypatch)
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: False)
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda *a, **k: False)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    assert halted_run.read_strict(rd)["halted"] in ("fire_ended", "criterion_not_met")


@pytest.mark.parametrize("live", ["fire", "owner"])
def test_a_resumed_marker_with_a_live_fire_or_owner_keeps_the_refusal(repo, monkeypatch, live) -> None:
    from coordinator_core.warm import live_runs

    rd = _dead_resumer(repo, monkeypatch)
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: live == "fire")
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda *a, **k: live == "owner")
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and "no halted marker" in reply["error"], reply
    assert halted_run.read_strict(rd)["status"] == halted_run.STATUS_RESUMED
