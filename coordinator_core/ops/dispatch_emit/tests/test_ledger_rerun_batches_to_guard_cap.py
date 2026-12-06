"""The ledger verdict agent's own test re-run is told the guard's file cap, and a 23-file target list split per
that clause yields only commands the suite guard's scope leg admits."""
from __future__ import annotations

import pytest

from coordinator_core.bash_guards import _test_run_admission as admission
from coordinator_core.bash_guards._heavy_command_class import _SCOPED_PYTEST_MAX_FILES as CAP
from coordinator_core.ops.dispatch_emit import ask_compose, interpreter_pin
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


def _script(monkeypatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
        **REVIEW_KW,
    ).replace("\\'", "'")


def _batches(files: list[str]) -> list[list[str]]:
    return [files[i : i + CAP] for i in range(0, len(files), CAP)]


def test_the_ledger_prompt_carries_the_cap_sentence_and_published_check(monkeypatch):
    script = _script(monkeypatch)
    assert f"A test command names at most {CAP} test files" in script
    assert f"successive commands of at most {CAP} each" in script
    assert "tests_run and tests_failed over every command" in script
    assert "is named published_check in remaining and is never a reason for not_met" in script


def test_the_shared_test_runner_clause_names_the_cap():
    clause = interpreter_pin.interpreter_clause(None)
    assert f"at most {CAP} test files" in clause
    assert "sums tests_run and tests_failed" in clause
    assert interpreter_pin.LITERAL_PATHS_CLAUSE == interpreter_pin.literal_paths_clause()


@pytest.mark.parametrize("count", [CAP, CAP + 1, 23, 2 * CAP + 1])
def test_every_batch_of_a_split_target_list_is_admitted(count, tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    files = [f"tests/test_file_{i}.py" for i in range(count)]
    monkeypatch.setattr(admission, "_read_touched", lambda payload, root: (frozenset(files), False))
    payload = {"agent_type": "coordinator:test-runner", "session_id": "s"}
    batches = _batches(files)
    assert sum(len(b) for b in batches) == count and all(len(b) <= CAP for b in batches)
    for batch in batches:
        verdict = admission._scope_verdict(payload, ["-m", "pytest", *batch], str(tmp_path))
        assert verdict.allowed, verdict


def test_the_unbatched_target_list_is_still_refused(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    files = [f"tests/test_file_{i}.py" for i in range(23)]
    monkeypatch.setattr(admission, "_read_touched", lambda payload, root: (frozenset(files), False))
    verdict = admission._scope_verdict({"agent_type": "coordinator:test-runner", "session_id": "s"}, ["-m", "pytest", *files], str(tmp_path))
    assert not verdict.allowed
