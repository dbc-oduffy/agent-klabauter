"""fire_status keeps wrapper success, terminal halt commit and product landing distinct; only a landing is clean."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import fire

RUN = "run-three"
HALT_COMMIT = "8cc63dd7b0000000000000000000000000000000"


def _envelope(subtype: str = "success", **extra) -> str:
    return json.dumps({"type": "result", "subtype": subtype, "is_error": subtype != "success", **extra}) + "\n"


def _record(tmp_path: Path, log_text: str) -> dict:
    log = tmp_path / "fire.log"
    log.write_text(log_text, encoding="utf-8")
    return {
        "fire_id": "e" * 32, "pid": 999999, "state": "exited", "exit_code": 0, "log_path": str(log),
        "log_size_bytes": len(log_text), "started_at": 1_000_000.0, "status_checked_at": 1_000_060.0,
        "run_id": RUN, "repo_root": str(tmp_path),
    }


_REFUSAL = {"halted": "refusal", "kind": "refusal", "reason": "resume script refused at step 0: no runToken"}


@pytest.mark.parametrize("wrap", [lambda r: r, lambda r: "Workflow returned " + json.dumps(r)])
def test_step0_refusal_result_is_failed_not_clean(tmp_path, wrap) -> None:
    outcome, basis, _, subtype = fire._classify_outcome(_record(tmp_path, _envelope(result=wrap(_REFUSAL))))
    assert (outcome, subtype) == ("failed", "step0_refusal")
    assert "refused at step 0" in basis


def test_refused_flag_result_is_failed(tmp_path) -> None:
    outcome, _, _, subtype = fire._classify_outcome(_record(tmp_path, _envelope(result={"refused": "x"})))
    assert (outcome, subtype) == ("failed", "step0_refusal")


def test_ordinary_result_is_still_clean(tmp_path) -> None:
    record = _record(tmp_path, _envelope(result={"ok": True}))
    record.pop("run_id")
    outcome, _, _, subtype = fire._classify_outcome(record)
    assert (outcome, subtype) == ("clean", None)


def _stage(tmp_path: Path, stage: str, **extra) -> Path:
    run_dir = tmp_path / "state" / "warp" / RUN
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run-stage.json").write_text(json.dumps({"stage": stage, **extra}), encoding="utf-8")
    return run_dir


def test_wrapper_success_with_a_staged_run_is_not_landed(tmp_path) -> None:
    _stage(tmp_path, "staged")

    refreshed = fire._refresh_record_state(_record(tmp_path, _envelope()))

    assert refreshed["outcome"] == "not_landed"
    assert "'staged'" in refreshed["outcome_basis"]


@pytest.mark.parametrize(("backend", "terminal"), [
    ("claude", _envelope(is_error=True, result="You've hit your weekly limit")),
    ("claude", _envelope(apiErrorStatus=429, result="Usage limit reached")),
    ("codex", json.dumps({"type": "turn.failed", "error": {"code": "usage_limit_reached"}})),
])
def test_provider_usage_limit_overrides_success_subtype(tmp_path, backend, terminal):
    record = {**_record(tmp_path, terminal), "backend": backend}
    refreshed = fire._refresh_record_state(record)
    assert refreshed["outcome"] == "failed"
    assert refreshed["failure_subtype"] == "api_error"
    assert refreshed["outcome_basis"] == "api_error usage_limit_reached"


@pytest.mark.parametrize(("terminal", "subtype"), [
    (_envelope(apiErrorStatus=429), "api_error"),
    (_envelope(apiErrorStatus=429, result="Too many requests"), "api_error"),
    (_envelope(apiErrorStatus=429, quotaLimits={"status": "rejected", "fireId": "different"}), "api_error"),
    (_envelope(is_error=True, apiErrorStatus=503), "api_error"),
    (_envelope("error_max_turns"), "error_max_turns"),
    (_envelope(is_error=True, result="bad config"), "driver_error"),
])
def test_nonquota_driver_errors_keep_their_classification(tmp_path, terminal, subtype):
    refreshed = fire._refresh_record_state(_record(tmp_path, terminal))
    assert refreshed["outcome"] == "failed"
    assert refreshed["failure_subtype"] == subtype
    assert "usage_limit_reached" not in refreshed["outcome_basis"]


def test_successful_workflow_text_is_not_quota_evidence(tmp_path):
    _stage(tmp_path, "landed")
    refreshed = fire._refresh_record_state(_record(tmp_path, _envelope(result="Usage limit reached")))
    assert refreshed["outcome"] == "clean"
    assert "failure_subtype" not in refreshed


def test_a_terminal_halt_commit_is_not_landed_and_not_clean(tmp_path) -> None:
    run_dir = _stage(tmp_path, "halted")
    (run_dir / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "empty_agents", "sha": HALT_COMMIT}), encoding="utf-8")

    refreshed = fire._refresh_record_state(_record(tmp_path, _envelope()))

    assert refreshed["outcome"] == "not_landed"
    assert refreshed["outcome"] != "clean"
    assert "'halted'" in refreshed["outcome_basis"]


def test_only_a_product_landing_is_clean(tmp_path) -> None:
    _stage(tmp_path, "landed")

    refreshed = fire._refresh_record_state(_record(tmp_path, _envelope()))

    assert refreshed["outcome"] == "clean"


def test_the_three_outcomes_are_pairwise_distinct(tmp_path) -> None:
    seen = {}
    for name, stage in (("wrapper", "staged"), ("halt", "halted"), ("landing", "landed")):
        root = tmp_path / name
        root.mkdir()
        _stage(root, stage)
        refreshed = fire._refresh_record_state(_record(root, _envelope()))
        seen[name] = (refreshed["outcome"], refreshed["outcome_basis"])

    assert seen["landing"][0] == "clean"
    assert seen["wrapper"][0] == seen["halt"][0] == "not_landed"
    assert seen["wrapper"][1] != seen["halt"][1]


def test_backend_halt_is_stamped_from_a_typed_exhaustion_and_not_from_a_plain_failure() -> None:
    from coordinator_core.ops.workflow_fire import headless
    from coordinator_core.ops.workflow_fire.headless_agents import AgentBackendExhausted, AgentFailed

    stamped: dict = {}
    headless._stamp_backend_halt(stamped, AgentBackendExhausted("codex", "credit_exhausted", "out of credits"))
    assert stamped == {"halt_reason": "credit_exhausted", "halt_backend": "codex"}

    wrapped: dict = {}
    try:
        try:
            raise AgentBackendExhausted("codex", "auth_failed", "401")
        except AgentBackendExhausted as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        headless._stamp_backend_halt(wrapped, outer)
    assert wrapped["halt_reason"] == "auth_failed"

    plain: dict = {}
    headless._stamp_backend_halt(plain, AgentFailed("boom"))
    assert plain == {}


def test_fire_status_backend_family_defaults(tmp_path, monkeypatch) -> None:
    for record, expected in (({}, "claude"), ({"backend": "codex"}, "codex"),
                             ({"backend": "codex", "backend_family": "gemini"}, "gemini")):
        base = _record(tmp_path, _envelope())
        base.update(record)
        monkeypatch.setattr(fire, "_registry_dir", lambda cwd, d=tmp_path: d)
        monkeypatch.setattr(fire, "_record_path", lambda d, fid: d / "r.json")
        monkeypatch.setattr(fire, "_read_record", lambda p, b=base: dict(b))
        monkeypatch.setattr("coordinator_core.ops.workflow_fire.notify.refresh_record", lambda p, r, observe_live=False: r)
        monkeypatch.setattr(fire, "_observe_run", lambda *a, **k: None)
        monkeypatch.setattr(fire, "_refresh_codex_title", lambda *a, **k: None)
        assert fire.fire_status("e" * 32)["backend_family"] == expected


@pytest.mark.parametrize("stage", ["staged", "halted"])
def test_a_nonlanded_stage_never_reads_landed_even_with_a_landing_free_record(tmp_path, stage) -> None:
    _stage(tmp_path, stage)

    outcome, basis, _, _ = fire._classify_outcome(_record(tmp_path, _envelope()))

    assert outcome in ("not_landed", "halted") and outcome != "clean" and basis


_CLOSE_HALT = {"leg": "research-close", "halted": "close_refused", "exit_code": 1, "committed": False,
               "reply": "ruling checker refused C-assessment.md"}


@pytest.mark.parametrize("wrap", [lambda r: r, lambda r: "Workflow returned " + json.dumps(r)])
def test_a_refused_research_close_is_failed_with_the_refusal_named(tmp_path, wrap) -> None:
    result = {"halted_by": _CLOSE_HALT, "next_action": {"op": "research.close"}}
    outcome, basis, _, subtype = fire._classify_outcome(_record(tmp_path, _envelope(result=wrap(result))))
    assert (outcome, subtype) == ("failed", "research_close_refused")
    assert "ruling checker refused C-assessment.md" in basis and "exit_code=1" in basis


def test_a_nonzero_closed_record_without_halted_by_is_failed(tmp_path) -> None:
    result = {"closed": {"committed": True, "exit_code": 1, "reply": "boom"}}
    outcome, basis, _, subtype = fire._classify_outcome(_record(tmp_path, _envelope(result=result)))
    assert (outcome, subtype) == ("failed", "research_close_refused") and "boom" in basis


def test_an_uncommitted_closed_record_is_not_clean(tmp_path) -> None:
    outcome, _, _, subtype = fire._classify_outcome(
        _record(tmp_path, _envelope(result={"closed": {"committed": False, "exit_code": 0}})))
    assert (outcome, subtype) == ("failed", "research_close_refused")


def test_a_committed_zero_exit_close_stays_clean(tmp_path) -> None:
    record = _record(tmp_path, _envelope(result={"closed": {"committed": True, "exit_code": 0}}))
    record.pop("run_id")
    assert fire._classify_outcome(record)[0] == "clean"
