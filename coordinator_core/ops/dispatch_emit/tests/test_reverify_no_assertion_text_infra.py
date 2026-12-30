"""A re-verify red with no assertion text that stays red alone is test_infra_failure with its output tail, never review_blocked; a red with assertion text still blocks."""
from __future__ import annotations

import pytest

from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops import review_test_blocker, test_leg_run
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.tests.test_review_reverify import _revert, world  # noqa: F401 -- `world` is the shared fixture


@pytest.fixture(autouse=True)
def _readable_script(monkeypatch):
    """These tests read the composed script by its source spelling, so the identifier rename and the minify stay off."""
    from coordinator_core.ops.dispatch_emit import script_minify, script_rename

    monkeypatch.setattr(script_rename, "shorten_identifiers", lambda script, _reserved: script)
    monkeypatch.setattr(script_minify, "minify_code", lambda script, _protected: script)

PLAIN = "tests/test_plain.py::test_p"
MOD = "tests/test_mod.py::test_v"
PLACEHOLDER = "exit 1; no assertion text captured"
ENV_TAIL = ["ERROR: usage: pytest [options]", "pytest: environment broken: cannot open basetemp"]


@pytest.fixture
def pytest_calls(monkeypatch: pytest.MonkeyPatch) -> list:
    """Every isolated rerun the engine makes; each exits 1 from an environment error, naming no test."""
    calls: list = []

    def fake(targets, cwd, remaining):
        calls.append(list(targets))
        return 1, [*(f"ERROR {t}" for t in targets), *ENV_TAIL]

    monkeypatch.setattr(test_leg_run, "_pytest", fake)
    return calls


def _blockers(out: dict, failing: list) -> list:
    return [b.node_id for b in review_test_blocker.from_reverify({"failing": failing, **out})]


def _compose() -> str:
    return compose_ask_script(
        repo_root="REPO", prompt="add a thing", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=lambda text: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub", **REVIEW_KW,
    )


def test_a_red_with_no_assertion_text_is_rerun_once_alone_and_recorded_as_test_infra_failure(world, pytest_calls) -> None:
    root, _orig, _declared = world
    out = _revert(root, [PLAIN, MOD], failing_output={PLAIN: PLACEHOLDER, MOD: PLACEHOLDER})

    assert out["error"] is None
    assert pytest_calls == [[PLAIN, MOD]]
    assert sorted(out["test_infra_failure"]) == sorted([PLAIN, MOD])
    record = out["test_infra_failure"][PLAIN]
    assert record["detail"] == PLACEHOLDER
    assert record["rerun_alone"] is True
    assert record["pytest_exit_code"] == 1
    assert record["output_tail"][-len(ENV_TAIL):] == ENV_TAIL
    assert PLAIN in out["foreign_red"] and PLAIN not in out["unattributed"]
    assert _blockers(out, [PLAIN, MOD]) == []


def test_the_test_infra_failure_with_its_tail_is_kept_in_the_run_record(world, pytest_calls) -> None:
    import json

    root, _orig, _declared = world
    out = _revert(root, [PLAIN], failing_output={PLAIN: PLACEHOLDER})

    saved = json.loads((root / out["record"]).read_text(encoding="utf-8"))
    assert saved["test_infra_failure"][PLAIN]["output_tail"][-len(ENV_TAIL):] == ENV_TAIL


def test_a_red_with_assertion_text_still_blocks(world, pytest_calls) -> None:
    root, _orig, _declared = world
    out = _revert(root, [PLAIN, MOD], failing_output={PLAIN: "assert 1 == 2", MOD: PLACEHOLDER})

    assert list(out["test_infra_failure"]) == [MOD]
    assert PLAIN not in out["foreign_red"]
    assert _blockers(out, [PLAIN, MOD]) == [PLAIN]


def test_a_red_that_passes_alone_is_not_a_blocker_and_not_an_infra_record(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _declared = world
    monkeypatch.setattr(test_leg_run, "_pytest", lambda targets, cwd, remaining: (0, ["1 passed"]))
    out = _revert(root, [PLAIN], failing_output={PLAIN: PLACEHOLDER})

    assert out["test_infra_failure"] == {}
    assert PLAIN in out["flaky"]


def test_the_composed_ask_review_halt_excludes_test_infra_failure_nodes_from_its_blockers() -> None:
    script = _compose()
    assert "Object.keys(_rvSrc?.test_infra_failure ?? {})" in script
    assert "Object.keys(_rvSrc?.test_infra_failure ?? {})" in ask_compose._test_blockers_js("_r", "_rv")
