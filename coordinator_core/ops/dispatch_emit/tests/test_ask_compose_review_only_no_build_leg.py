"""A review_only compose withholds every build leg: no manifest row reaches an executor agent."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

_EXECUTOR_BRANCH = "async () => r.kept_from ? _keptRun(r) :"
_WITHHELD_BRANCH = "async () => true ? _keptRun(r) :"
_COUNTED_LAUNCH = "&& !r.kept_from) _execLaunched++"


def _script(monkeypatch, **extra) -> str:
    monkeypatch.setattr(ask_compose, "load_sizing", lambda root, rel: {})
    return ask_compose.compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="sizing.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda text: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub", **REVIEW_KW, **extra,
    )


def test_a_review_only_compose_dispatches_no_executor_row(monkeypatch) -> None:
    script = _script(monkeypatch, review_only=True)

    assert _WITHHELD_BRANCH in script
    assert _EXECUTOR_BRANCH not in script
    assert _COUNTED_LAUNCH not in script
    assert "kept from the review-only scope" in script or "'the review-only scope'" in script


def test_a_build_compose_still_dispatches_its_executor_rows(monkeypatch) -> None:
    script = _script(monkeypatch)

    assert _EXECUTOR_BRANCH in script
    assert _WITHHELD_BRANCH not in script
    assert _COUNTED_LAUNCH in script
